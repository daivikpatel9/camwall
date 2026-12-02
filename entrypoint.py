#!/usr/bin/env python3
"""camwall container entrypoint: a tiny supervisor.

Starts, in this order:
  1. gst-webrtc-signalling-server   (port [server] signalling_port)
  2. python web/server.py           (port [server] web_port)
  3. python streamer/streamer.py

If any of them exits, the others are stopped and the container exits, so
Docker's restart policy brings everything back together. SIGTERM (docker
stop) is passed on to all three.

config.toml only holds the admin login (and optional ports). Everything else
is in /data: settings.json (cameras, MQTT, Ring, encoder; written by the web
service, read and live-reloaded by the streamer; kept 0600), the Ring token
(ring_token.json, 0600), discovered cameras, snapshots, camera sizes.

The streamer exits with code 75 when the admin panel asks for a restart
(encoder settings); like any other exit, that stops the container and Docker
starts it again (restart: unless-stopped).

Runs as root only long enough to make /data writable and to find the group
that owns the GPU device nodes; the three services run as user 'camwall'
with that group added, so no host-specific group id has to be configured.
"""

import glob
import os
import signal
import socket
import subprocess
import sys
import time
import tomllib

APP = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.environ.get("CAMWALL_CONFIG", "/config/config.toml")
DATA = os.environ.get("CAMWALL_DATA", "/data")
USER = "camwall"
RESTART_CODE = 75   # streamer.py EXIT_RESTART: POST /restart (encoder settings changed)


def say(msg):
    print(f"{time.strftime('%H:%M:%S')} entrypoint {msg}", flush=True)


def read_config(path):
    with open(path, "rb") as f:
        # utf-8-sig: Windows editors may save the file with a byte-order mark
        return tomllib.loads(f.read().decode("utf-8-sig"))


def main():
    try:
        cfg = read_config(CONFIG)
    except FileNotFoundError:
        say(f"ERROR: no config at {CONFIG}. Mount your config folder at /config "
            "(docker-compose.yml: ./config:/config:ro) and copy the example config.toml into it.")
        return 2
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        say(f"ERROR: {CONFIG} is not valid TOML: {e}")
        return 2
    srv = cfg.get("server", {})
    sig_port = int(srv.get("signalling_port", 8443))
    web_port = int(srv.get("web_port", 8080))

    os.makedirs(DATA, exist_ok=True)
    popen_kw = {}
    if os.geteuid() == 0:
        import pwd          # Unix only; imported here so read_config() is testable anywhere
        pw = pwd.getpwnam(USER)
        for root, dirs, files in os.walk(DATA):
            for n in [root] + [os.path.join(root, x) for x in dirs + files]:
                try:
                    st = os.lstat(n)
                    if st.st_uid != pw.pw_uid:
                        os.lchown(n, pw.pw_uid, pw.pw_gid)
                except OSError as e:
                    say(f"warning: cannot chown {n}: {e}")
        # settings.json holds camera/MQTT/Ring passwords; the Ring refresh token
        # grants full access to the Ring account: both owner-only.
        for secret in ("settings.json", "ring_token.json"):
            path = os.path.join(DATA, secret)
            if os.path.exists(path):
                try:
                    os.chmod(path, 0o600)
                except OSError as e:
                    say(f"warning: cannot restrict {path}: {e}")
        gpu_gids = sorted({os.stat(n).st_gid for n in glob.glob("/dev/dri/*") if not os.path.isdir(n)})
        if gpu_gids:
            say(f"GPU device nodes found (group ids {gpu_gids}); services get access to them")
        else:
            say("no /dev/dri devices in the container (fine for encoder mode \"software\")")
        popen_kw = dict(user=pw.pw_uid, group=pw.pw_gid, extra_groups=gpu_gids)
        home = pw.pw_dir
    else:
        home = os.environ.get("HOME", "/tmp")

    env = dict(os.environ)
    env.update({
        "HOME": home,
        "CAMWALL_CONFIG": CONFIG,
        "CAMWALL_DATA": DATA,
        "CAMWALL_WEB_PORT": str(web_port),
        "PYTHONUNBUFFERED": "1",
    })
    env.setdefault("XDG_CACHE_HOME", "/tmp/cache")
    env.setdefault("WEBRTCSINK_SIGNALLING_SERVER_LOG", "warn")

    procs = {}
    stopping = False

    def stop_all(code):
        nonlocal stopping
        if stopping:
            return
        stopping = True
        for name, p in procs.items():
            if p.poll() is None:
                p.send_signal(signal.SIGTERM)
        deadline = time.monotonic() + 10
        for name, p in procs.items():
            try:
                p.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                say(f"{name} did not stop, killing it")
                p.kill()
        sys.exit(code)

    signal.signal(signal.SIGTERM, lambda *_: stop_all(0))
    signal.signal(signal.SIGINT, lambda *_: stop_all(0))

    def start(name, argv):
        say(f"starting {name}")
        procs[name] = subprocess.Popen(argv, env=env, **popen_kw)

    start("signalling", ["gst-webrtc-signalling-server", "--host", "0.0.0.0", "--port", str(sig_port)])
    # Give it a moment so the cameras register on the first try (they retry anyway).
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", sig_port), timeout=0.2).close()
            break
        except OSError:
            if procs["signalling"].poll() is not None:
                break
            time.sleep(0.1)
    start("web", [sys.executable, os.path.join(APP, "web", "server.py")])
    start("streamer", [sys.executable, os.path.join(APP, "streamer", "streamer.py"), "--config", CONFIG])

    while True:
        for name, p in procs.items():
            rc = p.poll()
            if rc is not None and not stopping:
                if name == "streamer" and rc == RESTART_CODE:
                    say("restart requested from the admin panel (new video settings); restarting camwall")
                else:
                    say(f"{name} exited with code {rc}; stopping the others so Docker restarts the container")
                stop_all(rc if rc else 1)
        time.sleep(0.5)


if __name__ == "__main__":
    sys.exit(main())
