#!/usr/bin/env python3
"""camwall container entrypoint: a tiny supervisor.

Starts, in this order:
  1. gst-webrtc-signalling-server   (port [server] signalling_port)
  2. python web/server.py           (port [server] web_port)
  3. python streamer/streamer.py

If any of them exits, the others are stopped and the container exits, so
Docker's restart policy brings everything back together. SIGTERM (docker
stop) is passed on to all three.

config.toml only holds the admin login (and optional ports), and is
optional: the CAMWALL_ADMIN_USER / CAMWALL_ADMIN_PASSWORD / CAMWALL_*_PORT
environment variables do the same and win when set (camwall_config.py, which
all three services use too). Everything else
is in /data: settings.json (cameras, MQTT, Ring, encoder; written by the web
service, read and live-reloaded by the streamer; kept 0600), the Ring token
(ring_token.json, 0600), discovered cameras, snapshots, camera sizes.

The streamer exits with code 75 when the admin panel asks for a restart
(encoder settings); like any other exit, that stops the container and Docker
starts it again (restart: unless-stopped).

Runs as root only long enough to make /data writable and to find the group
that owns the GPU device nodes; the three services run as user 'camwall'
(uid 1000) with that group added, so no host-specific group id has to be
configured. PUID / PGID (optional, e.g. 99 / 100 on Unraid, the owner of
/mnt/user/appdata) make the services run as that user and group instead, so
the files in /data keep the owner the host expects.
"""

import glob
import os
import signal
import socket
import subprocess
import sys
import time

APP = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, APP)
import camwall_config  # noqa: E402  (shared with web/server.py and streamer/streamer.py)

CONFIG = os.environ.get("CAMWALL_CONFIG", "/config/config.toml")
DATA = os.environ.get("CAMWALL_DATA", "/data")
USER = "camwall"
RESTART_CODE = 75   # streamer.py EXIT_RESTART: POST /restart (encoder settings changed)


def say(msg):
    print(f"{time.strftime('%H:%M:%S')} entrypoint {msg}", flush=True)


def read_config(path):
    """The config file with the CAMWALL_* environment variables applied.
    A missing file is {} plus the environment; invalid TOML raises ConfigError."""
    return camwall_config.load(path)[0]


def run_as(pw, environ=None):
    """(uid, gid, home) for the services: PUID/PGID if set, else user camwall."""
    environ = os.environ if environ is None else environ
    uid, gid = pw.pw_uid, pw.pw_gid
    for name in ("PUID", "PGID"):
        v = camwall_config.env_value(name, environ)
        if v is None:
            continue
        try:
            n = int(v.strip())
            if n < 0:
                raise ValueError
        except ValueError:
            raise camwall_config.ConfigError(f"{name} must be a number (a user or group id), not {v!r}")
        if name == "PUID":
            uid = n
        else:
            gid = n
    return uid, gid, pw.pw_dir


def main():
    try:
        cfg, exists = camwall_config.load(CONFIG)
        srv = camwall_config.validated_server(cfg)
    except camwall_config.ConfigError as e:
        say(f"ERROR: {e}")
        return 2
    if not exists:
        say(f"no config file at {CONFIG}; using environment variables (CAMWALL_ADMIN_PASSWORD, ...) and defaults")
    sig_port, web_port, hint_port = srv["signalling_port"], srv["web_port"], srv["hint_port"]

    os.makedirs(DATA, exist_ok=True)
    popen_kw = {}
    if os.geteuid() == 0:
        import pwd          # Unix only; imported here so read_config() is testable anywhere
        pw = pwd.getpwnam(USER)
        try:
            uid, gid, home = run_as(pw)
        except camwall_config.ConfigError as e:
            say(f"ERROR: {e}")
            return 2
        if (uid, gid) != (pw.pw_uid, pw.pw_gid):
            say(f"running the services as uid {uid}, gid {gid} (PUID/PGID)")
            if uid == 0:
                say("warning: PUID=0 runs the services as root")
            try:   # the home folder must be writable for that user too
                os.chown(home, uid, gid)
            except OSError as e:
                say(f"warning: cannot chown {home}: {e}")
        for root, dirs, files in os.walk(DATA):
            for n in [root] + [os.path.join(root, x) for x in dirs + files]:
                try:
                    st = os.lstat(n)
                    if st.st_uid != uid or st.st_gid != gid:
                        os.lchown(n, uid, gid)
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
        popen_kw = dict(user=uid, group=gid, extra_groups=gpu_gids)
    else:
        home = os.environ.get("HOME", "/tmp")

    env = dict(os.environ)
    env.update({
        "HOME": home,
        "CAMWALL_CONFIG": CONFIG,
        "CAMWALL_DATA": DATA,
        # The effective ports (environment > config file > default), so every
        # service uses exactly what the entrypoint used. The admin login is not
        # exported: the web service reads it itself (to know where it is set).
        "CAMWALL_WEB_PORT": str(web_port),
        "CAMWALL_SIGNALLING_PORT": str(sig_port),
        "CAMWALL_HINT_PORT": str(hint_port),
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
