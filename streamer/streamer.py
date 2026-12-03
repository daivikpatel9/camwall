#!/usr/bin/env python3
"""camwall streamer: one GStreamer pipeline per camera.

    rtspsrc (TCP) -> depay -> parse -> VA decoder -> queue -> webrtcsink
    webrtcbin (Ring live view, recvonly) -> depay -> parse -> VA decoder -> queue -> webrtcsink

Camera sources ("kinds", see catalog.py): rtsp ([[camera]] in the config),
ring-mqtt (discovered from ring-mqtt, RTSP from its go2rtc server) and ring
(camwall's own Ring sign-in, WebRTC straight from Ring). On-demand cameras
(all Ring cameras; [[camera]] entries with on_demand = true) only run while a
wall page shows them (demand.py).

Each camera's full-resolution stream is pulled and decoded once. webrtcsink
builds one encoder per viewer; this file steers each of those encoders:

* define-encoder-bitrates: caps a viewer's bitrate to what its tile can show
  (size hints POSTed by the web service to 127.0.0.1:<hint_port>/hint);
* configure-mitigation-caps: smooth bitrate -> resolution/framerate curve
  (policy.py) instead of webrtcsink's 720p/360p default.

GStreamer is imported lazily so that config loading and the hint listener can
be exercised without it:  python streamer.py --hints-only
"""

from __future__ import annotations

import argparse
import glob
import json
import logging
import os
import re
import signal
import sys
import threading
import time
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import policy  # noqa: E402
import demand  # noqa: E402
from api import Api  # noqa: E402
from catalog import redact  # noqa: E402,F401  (re-exported; used below)
import diag  # noqa: E402
import logbuffer  # noqa: E402
from manager import Manager  # noqa: E402
import probe as probe_mod  # noqa: E402
import settings as settings_mod  # noqa: E402
import stills  # noqa: E402
# camwall_config.py sits next to entrypoint.py (/app in the image), shared by all three processes.
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import camwall_config  # noqa: E402

EXIT_RESTART = 75       # "please restart me" (settings that need a new process)

log = logging.getLogger("camwall")

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HINT_LIVE = 330.0       # wall pages re-post their size hints every 5 minutes
SESSION_MIN = 60.0      # an on-demand stream that ran this long and then ends was a session limit
RING_SESSION = 600.0    # Ring ends a live view after about 10 minutes; camwall reconnects at once
TEST_SECONDS = 75       # a live-view test gives up after this long
WAKE_HOLD = 60          # "Wake now" keeps an on-demand camera running this long without a viewer
BOOT_WALL = time.time()
RING_TEST_STAGES = ("Ring account", "Live view requested", "Answer from Ring", "ICE connected",
                    "First video frame", "Stream details")
RTSP_TEST_STAGES = ("Connect", "First video frame", "Stream details")
RING_PICTURE_GRACE = 3  # Ring: packets still arrive but no picture -> wait up to this x stall_seconds


def ring_ice_failure_reason(connected_before: bool) -> str:
    """Raw reason for a failed ICE check with Ring (diag.humanize words it).
    Only suggest blocked UDP while no Ring live view has connected since start."""
    if connected_before:
        return "WebRTC connection to Ring failed (ICE) this time; Ring live view has worked since start"
    return "WebRTC connection to Ring failed (ICE). Outgoing UDP blocked? See README, Ring cameras"


def split_credentials(url: str):
    """rtsp://user:pass@host/path -> ("rtsp://host/path", user, password),
    user and password percent-decoded exactly once. rtspsrc then gets them as
    user-id / user-pw, so special characters never depend on its URL parser."""
    from urllib.parse import unquote, urlsplit, urlunsplit
    try:
        u = urlsplit(url)
    except ValueError:
        return url, None, None
    if "@" not in (u.netloc or ""):
        return url, None, None
    userinfo, hostport = u.netloc.rsplit("@", 1)
    user, _, pw = userinfo.partition(":")
    clean = urlunsplit((u.scheme, hostport, u.path, u.query, u.fragment))
    return clean, unquote(user) or None, unquote(pw) if pw else None

DEFAULT_ENCODER = {"va": "vah264lpenc", "software": "x264enc"}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

ConfigError = camwall_config.ConfigError


def load_config(path: str, environ=None) -> dict:
    """The config file (optional: missing = environment + defaults) with the
    CAMWALL_* environment variables applied (camwall_config.py, shared with
    the web service and the entrypoint)."""
    raw, _exists = camwall_config.load(path, environ)
    server = camwall_config.validated_server(raw)
    # Cameras, MQTT, Ring and encoder live in <data>/settings.json (admin UI).
    # Until that file exists, the old tables of this file are the fallback,
    # with the same validation; their problems are reported, not fatal.
    parts, errors = settings_mod.normalize(settings_mod.from_toml(raw))
    cfg = {"server": server}
    cfg.update(parts)
    cfg["config_errors"] = [dict(e, path=f"config.toml: {e['path']}") for e in errors]
    return cfg


def with_parts(cfg: dict, parts: dict) -> dict:
    """cfg with new settings parts (cameras, mqtt, ring, encoder ...)."""
    out = {"server": cfg["server"]}
    out.update(parts)
    return out


# --------------------------------------------------------------------------
# Size hints (no GStreamer needed)
# --------------------------------------------------------------------------

class HintStore:
    """Per-peer tile sizes. Full replacement on every POST.

    Expire `ttl` seconds after the last update, or `grace` seconds after the
    peer's last consumer (on any camera) went away.
    """

    def __init__(self, ttl: float = 900, grace: float = 60):
        self.ttl, self.grace = ttl, grace
        self._lock = threading.Lock()
        self._hints: dict[str, dict] = {}       # peer -> {"tiles":..., "t":...}
        self._consumers: dict[str, int] = {}    # peer -> live consumer count
        self._gone_since: dict[str, float] = {}

    def set(self, peer: str, tiles: dict) -> None:
        with self._lock:
            self._hints[peer] = {"tiles": tiles, "t": time.monotonic()}
            # A fresh hint proves the page is still open, even if it has no
            # viewer session right now (e.g. waiting for an on-demand camera).
            self._gone_since.pop(peer, None)

    def peer_views(self) -> list:
        """Demand input for on-demand cameras (demand.PeerView per peer)."""
        with self._lock:
            return [demand.PeerView(peer=p, cams=frozenset(h["tiles"]), t=h["t"],
                                    consumers=self._consumers.get(p, 0), gone=p in self._gone_since)
                    for p, h in self._hints.items()]

    def get(self, peer: str, camera: str) -> dict | None:
        with self._lock:
            h = self._hints.get(peer)
            return h["tiles"].get(camera) if h else None

    def consumer_added(self, peer: str) -> None:
        with self._lock:
            self._consumers[peer] = self._consumers.get(peer, 0) + 1
            self._gone_since.pop(peer, None)

    def consumer_removed(self, peer: str, ours: bool = False) -> None:
        """ours=True: camwall ended the session itself (camera restart), which
        says nothing about whether the page is still open."""
        with self._lock:
            n = self._consumers.get(peer, 0) - 1
            if n <= 0:
                self._consumers.pop(peer, None)
                if not ours:
                    self._gone_since[peer] = time.monotonic()
            else:
                self._consumers[peer] = n

    def expire(self) -> list[str]:
        now = time.monotonic()
        dropped = []
        with self._lock:
            for peer, h in list(self._hints.items()):
                gone = self._gone_since.get(peer)
                # An empty hint ("this page shows nothing": idle view, page
                # closing) wants no camera; keep it only briefly for /status.
                ttl = self.ttl if h["tiles"] else self.grace
                if now - h["t"] > ttl or (gone is not None and now - gone > self.grace):
                    del self._hints[peer]
                    dropped.append(peer)
            for peer, t in list(self._gone_since.items()):
                if now - t > self.grace:
                    del self._gone_since[peer]
        return dropped

    def snapshot(self) -> dict:
        with self._lock:
            return {p: {"tiles": h["tiles"], "age_s": round(time.monotonic() - h["t"])}
                    for p, h in self._hints.items()}


def parse_hint(body: bytes) -> tuple[str, dict]:
    data = json.loads(body)
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    peer = data.get("peer")
    if not isinstance(peer, str) or not (0 < len(peer) <= 128):
        raise ValueError("peer must be a non-empty string")
    tiles_in = data.get("tiles", {})
    if not isinstance(tiles_in, dict) or len(tiles_in) > 64:
        raise ValueError("tiles must be an object (at most 64 entries)")
    tiles = {}
    for cam, t in tiles_in.items():
        if not isinstance(cam, str) or not ID_RE.match(cam) or not isinstance(t, dict):
            raise ValueError(f"bad tile entry {cam!r}")
        w, h = t.get("w"), t.get("h")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (w, h)):
            raise ValueError(f"tile {cam}: w and h must be numbers")
        if not (w > 0 and h > 0):
            # A tile that is (momentarily) 0 px wide: the page rounds its size.
            # Skip just this tile; rejecting the whole POST would drop every
            # other tile's hint (and the page's on-demand demand) with it.
            continue
        fit = t.get("fit", "letterbox")
        if fit not in policy.FITS:
            fit = "letterbox"
        tiles[cam] = {"w": float(min(w, 16384)), "h": float(min(h, 16384)), "fit": fit}
    return peer, tiles


class HintServer:
    """POST /hint (from web/server.py), GET /status, and the internal camera /
    Ring API (api.py). Bound to 127.0.0.1 only."""

    def __init__(self, port: int, hints: HintStore, on_update=None, status=None, api: Api | None = None):
        store, cb, status_fn, api_ = hints, on_update, status, api

        class Handler(BaseHTTPRequestHandler):
            server_version = "camwall-streamer"

            def log_message(self, fmt, *args):
                log.debug("hint http: " + fmt, *args)

            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _api(self, method, body=b""):
                if api_ is None:
                    return False
                try:
                    res = api_.handle(method, self.path, self.headers, body)
                except Exception:
                    log.exception("internal API %s %s", method, self.path.split("?")[0])
                    res = (500, [("Content-Type", "application/json")], b'{"error": "internal error"}')
                if res is None:
                    return False
                code, headers, out = res
                self.send_response(code)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                if out:
                    self.wfile.write(out)
                return True

            def do_POST(self):
                if self.path.split("?")[0] != "/hint":
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 65536:
                        return self._json(413, {"error": "body too large"})
                    body = self.rfile.read(n) if n > 0 else b""
                    if not self._api("POST", body):
                        self._json(404, {"ok": False, "error": "not found"})
                    return
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 65536:
                        raise ValueError("body too large")
                    peer, tiles = parse_hint(self.rfile.read(n))
                except (ValueError, json.JSONDecodeError) as e:
                    return self._json(400, {"ok": False, "error": str(e)})
                store.set(peer, tiles)
                if cb:
                    try:
                        cb(peer)
                    except Exception:
                        log.exception("hint callback failed")
                self._json(200, {"ok": True, "peer": peer, "tiles": len(tiles)})

            def do_GET(self):
                if self.path.split("?")[0] == "/status":
                    return self._json(200, {"hints": store.snapshot(),
                                            "cameras": status_fn() if status_fn else {}})
                if not self._api("GET"):
                    self._json(404, {"ok": False, "error": "not found"})

        self.httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="hints", daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# --------------------------------------------------------------------------
# GStreamer part
# --------------------------------------------------------------------------

Gst = GLib = GstVideo = GstWebRTC = GstSdp = None  # set by import_gst()


def import_gst(encoder: str, webrtc: bool = True):
    global Gst, GLib, GstVideo, GstWebRTC, GstSdp
    # Belt and braces with force_encoder(): rank the chosen encoder up before
    # the registry is even loaded (PRIMARY + 1000).
    ranks = [r for r in os.environ.get("GST_PLUGIN_FEATURE_RANK", "").split(",") if r]
    os.environ["GST_PLUGIN_FEATURE_RANK"] = ",".join(ranks + [f"{encoder}:1256"])
    import gi
    gi.require_version("Gst", "1.0")
    gi.require_version("GstVideo", "1.0")
    from gi.repository import GLib as _GLib, Gst as _Gst, GstVideo as _GstVideo
    Gst, GLib, GstVideo = _Gst, _GLib, _GstVideo
    Gst.init(None)
    if webrtc:
        # Ring live view (direct): webrtcbin's API types. The typelibs ship with
        # gst-plugins-bad (GstWebRTC) and gst-plugins-base (GstSdp). Not fatal:
        # direct Ring can be switched on later in the settings.
        try:
            gi.require_version("GstWebRTC", "1.0")
            gi.require_version("GstSdp", "1.0")
            from gi.repository import GstSdp as _GstSdp, GstWebRTC as _GstWebRTC
            GstWebRTC, GstSdp = _GstWebRTC, _GstSdp
        except (ImportError, ValueError) as e:
            log.warning("GstWebRTC/GstSdp bindings unavailable (%s): Ring live view (direct) will not work", e)


def check_environment(cfg: dict) -> list[str]:
    """Return a list of actionable problems (empty = fine)."""
    problems = []
    e = cfg["encoder"]

    def need(name, why):
        if Gst.ElementFactory.find(name) is None:
            problems.append(f"GStreamer element '{name}' is missing: {why}")

    need("webrtcsink", "install the gst-plugins-rs webrtc plugin (Alpine: gst-plugins-rs-rswebrtc)")
    need("rtpgccbwe", "without it there is NO bandwidth adaptation; install gst-plugins-rs rtp "
                      "(Alpine: gst-plugins-rs-rsrtp)")
    need("webrtcbin", "webrtcsink needs it. It is in gst-plugins-bad, but only when that was built against "
                      "libnice >= 0.1.23 (GStreamer 1.28); Alpine 3.24's package lacks it, use the Dockerfile's "
                      "Alpine 3.23 base")
    need("nicesrc", "install the libnice GStreamer plugin (Alpine: libnice-gstreamer)")
    need("rtspsrc", "install gst-plugins-good")
    for el in ("rtph264depay", "rtph265depay", "rtph264pay"):
        need(el, "install gst-plugins-good")
    for el in ("h264parse", "h265parse"):
        need(el, "install gst-plugins-bad")
    if cfg.get("ring", {}).get("direct"):
        for el in ("dtlssrtpdec", "srtpdec"):
            need(el, "needed for Ring live view (direct); install gst-plugins-bad")

    if e["mode"] == "va":
        nodes = sorted(glob.glob("/dev/dri/renderD*"))
        if not nodes:
            problems.append("encoder mode is \"va\" but there is no /dev/dri/renderD* inside the container. "
                            "Pass the GPU through (docker-compose: devices: - /dev/dri:/dev/dri) or set "
                            "[encoder] mode = \"software\".")
        else:
            usable = [n for n in nodes if os.access(n, os.R_OK | os.W_OK)]
            if not usable:
                st = os.stat(nodes[0])
                problems.append(
                    f"{nodes[0]} exists but this process (uid {os.getuid()}, groups {os.getgroups()}) cannot "
                    f"open it; the device belongs to gid {st.st_gid}. The entrypoint normally adds that group "
                    f"automatically - are you running streamer.py by hand?")
        if not problems:
            for el in ("vah264dec", "vapostproc"):
                need(el, "the VA plugin found no usable GPU. Check `vainfo` inside the container and that "
                         "intel-media-driver is installed (LIBVA_DRIVER_NAME=iHD for Intel)")
            if Gst.ElementFactory.find("vah265dec") is None:
                log.warning("vah265dec is missing: H.265 cameras will not work in va mode")
    else:
        need("avdec_h264", "install gst-libav")
        if Gst.ElementFactory.find("avdec_h265") is None:
            log.warning("avdec_h265 is missing: H.265 cameras will not work in software mode")

    enc = e["element"]
    if Gst.ElementFactory.find(enc) is None:
        hint = ""
        if e["mode"] == "va":
            alt = "vah264enc" if enc == "vah264lpenc" else "vah264lpenc"
            have = [n for n in ("vah264lpenc", "vah264enc") if Gst.ElementFactory.find(n)]
            hint = (f" Encoders this GPU offers: {have or 'none'}. "
                    f"Try [encoder] element = \"{alt}\", or run `gst-inspect-1.0 va` in the container.")
        problems.append(f"configured encoder '{enc}' is not available.{hint}")
    return problems


def force_encoder(name: str) -> None:
    """webrtcsink picks the highest-ranked H.264 encoder (>= MARGINAL), once per
    process. VA encoders are registered at rank NONE, so promote ours. Must run
    before the first webrtcsink is created."""
    f = Gst.ElementFactory.find(name)
    f.set_rank(int(Gst.Rank.PRIMARY) + 1000)
    log.info("forcing H.264 encoder '%s' (rank %d)", name, f.get_rank())


class Consumer:
    def __init__(self, peer):
        self.peer = peer
        self.sessions = 0
        self.governor = None      # policy.StepGovernor
        self.cap = None
        self.level = None
        self.gccs = []            # [(pipeline_name, rtpgccbwe element)]
        self.gcc_applied = None
        self.gcc_pending = False


def entry_cfg(e) -> dict:
    """catalog.Entry -> the per-camera dict Camera uses."""
    return {"id": e.id, "name": e.name, "kind": e.kind, "on_demand": e.on_demand, "url": e.url,
            "codec": e.codec, "max_bitrate": e.max_bitrate, "fps": e.fps, "idle_stop": e.idle_stop,
            "device_id": e.device_id, "battery": e.battery}


class Camera:
    def __init__(self, app: "App", cfg: dict):
        self.app, self.cfg = app, cfg
        self.id = cfg["id"]
        self.kind = cfg.get("kind", "rtsp")
        self.on_demand = bool(cfg.get("on_demand"))
        self.ctl = demand.OnDemand(grace=cfg.get("idle_stop", 20.0)) if self.on_demand else None
        self.lock = threading.Lock()
        self.pipeline = None
        self.state = "idle"
        self.failures = 0
        self.started_at = 0.0
        self.last_buffer = 0.0
        self.healthy_since = None
        self.restart_timer = None
        self.src = None           # (w, h, Fraction fps or None)
        self.consumers: dict[str, Consumer] = {}
        self.logged_encoder = False
        self.gen = 0              # pipeline generation; late callbacks of older ones are ignored
        self.rtc = None           # Ring direct: webrtcbin
        self.rtc_sid = None       # Ring direct: live-view session id
        self.rtc_pending = []     # local ICE candidates gathered before the session id
        self.rtc_depay = None
        self.rtc_fb_failed = False  # Ring feedback broke offer creation once: off for this camera
        self._rtc_fb_logged = False
        self.rtc_fb_active = False  # this session's offer carries the feedback additions
        self.rtp_in = 0          # Ring direct: video RTP packets received (pad probe), this session
        self._rtp_seen = 0
        self.last_rtp = 0.0       # monotonic time the RTP count last moved (watchdog resolution)
        self._kf_asked = 0.0      # watchdog: last key-frame request during a picture stall
        # diagnostics
        self.error = None         # last failure reason (humanized, redacted); None once live
        self.last_error_at = None
        self.retry_at = None      # monotonic time of the next automatic retry
        self.restarts = 0
        self.blocked_until = None  # battery protection: no wake before this (monotonic)
        self.stage = None
        self.stats = diag.FrameStats()
        self.codec = None
        self.wake_s = None
        self.ice = None           # {"local", "remote", "state"} (Ring direct)
        self.rtp = None           # {"lost", "jitter_ms", "late"}
        self.encoders = {}        # peer -> {"name", "frames", "fps", "mark"}
        self.test = None          # live-view test state (see test_begin)
        self.decode_errors = 0
        self.limiter = diag.WakeLimiter() if self.kind == "ring" and cfg.get("battery") else None
        self.still_valve = None   # live-frame sampler (valve -> jpegenc -> appsink), see _still_branch
        self.still_caps = None
        self.still_next = 0.0

    # ---- logging
    def log(self, level, msg, *args):
        log.log(level, f"[cam:{self.id}] " + msg, *args)

    @property
    def battery(self) -> bool:
        return bool(self.cfg.get("battery"))

    def api_state(self) -> str:
        if self.pipeline is None:
            if self.restart_timer or (self.blocked_until and self.blocked_until > time.monotonic()):
                return "error"
            return "idle"
        if self.last_buffer:
            return "live"
        return "waking" if self.kind == "ring" and self.battery else "starting"

    def detail(self) -> dict:
        """error / failures / last_error_at / retry_in / stage for GET /cameras."""
        now = time.monotonic()
        st = self.api_state()
        retry = None
        if st == "error":
            at = self.retry_at if self.restart_timer else self.blocked_until
            retry = max(0, int(round(at - now))) if at else None
        stage = self.stage if st in ("starting", "waking") else ("live" if st == "live" else None)
        return {"error": self.error, "failures": self.failures, "last_error_at": self.last_error_at,
                "retry_in": retry, "stage": stage, "state": st}

    def set_error(self, reason: str) -> str:
        msg = diag.humanize(reason, self.kind, self.battery)
        self.error, self.last_error_at = msg, time.time()
        return msg

    # ---- live-view test (admin "Test live view")
    def test_begin(self):
        names = RING_TEST_STAGES if self.kind == "ring" else RTSP_TEST_STAGES
        self.test = {"running": True, "started_at": time.time(), "t0": time.monotonic(),
                     "stages": [{"name": n, "ok": None, "ms": None, "detail": ""} for n in names], "result": None}
        if self.last_buffer and self.pipeline is not None:
            for s in self.test["stages"]:
                s.update(ok=True, ms=0, detail="already live")
            self._test_finish(True)
            return
        if self.kind == "ring":
            d = self.app.manager.direct
            why = d.is_ready(self.id) if d else "direct Ring is off"
            if why:
                self.test_mark("Ring account", False, self.set_error(why))
                return
            self.test_mark("Ring account", True, "signed in, camera found")

    def test_mark(self, name, ok, detail=""):
        t = self.test
        if not t or not t["running"]:
            return
        ms = int((time.monotonic() - t["t0"]) * 1000)
        for s in t["stages"]:
            if s["name"] == name:
                if s["ok"] is None:
                    s.update(ok=ok, ms=ms, detail=redact(detail) if "://" in str(detail) else str(detail))
                break
            if ok and s["ok"] is None:      # a later stage passed: the earlier ones did too
                s.update(ok=True, ms=ms)
        if ok is False:
            self._test_finish(False, detail)
        elif name == t["stages"][-1]["name"]:
            self._test_finish(True)

    def test_fail(self, reason):
        t = self.test
        if not t or not t["running"]:
            return
        for s in t["stages"]:
            if s["ok"] is None:
                self.test_mark(s["name"], False, reason)
                return

    def _test_finish(self, ok, error=None):
        t = self.test
        t["running"] = False
        src = self.src or (None, None, None)
        t["result"] = {"ok": ok, "codec": self.codec, "width": src[0], "height": src[1],
                       "fps": float(src[2]) if src[2] else None, "error": None if ok else error}

    def test_timeout(self, t):
        if self.test is t and t["running"]:
            self.test_fail(f"no progress within {TEST_SECONDS} s")
        return False

    def test_view(self) -> dict:
        t = self.test
        if not t:
            return {"running": False, "started_at": None, "stages": [], "result": None}
        return {k: t[k] for k in ("running", "started_at", "stages", "result")}

    def consumer_count(self) -> int:
        with self.lock:
            return sum(max(0, c.sessions) for c in self.consumers.values())

    # ---- lifecycle
    def start(self):
        self.restart_timer = None
        enc = self.app.cfg["encoder"]
        if self.kind == "ring":
            why = self.app.manager.direct.is_ready(self.id) if self.app.manager.direct else "direct Ring is off"
            if not why and GstWebRTC is None:
                why = "GstWebRTC bindings are missing from the image"
            if why:
                raise RuntimeError(why)
        self.gen += 1
        gen = self.gen
        p = Gst.Pipeline.new(f"cam-{self.id}")

        self.stats.reset()
        self.codec, self.ice, self.rtp, self.encoders = None, None, None, {}
        self.rtp_in, self._rtp_seen, self.last_rtp, self._kf_asked = 0, 0, 0.0, 0.0
        if self.kind == "ring":
            self.log(logging.INFO, "starting: requesting a live view from Ring%s",
                     " (battery camera: waking it can take 5-15 s)" if self.battery else "")
            self.stage = "waking camera" if self.battery else "requesting live view"
            src = self._make_ring_webrtcbin(gen)
        else:
            what = "ring-mqtt RTSP" if self.kind == "ring-mqtt" else "url"
            self.log(logging.INFO, "starting, %s %s", what, redact(self.cfg["url"]))
            self.stage = "connecting"
            src = Gst.ElementFactory.make("rtspsrc", "src")
            location, user, pw = split_credentials(self.cfg["url"])
            src.set_property("location", location)
            if user is not None:
                src.set_property("user-id", user)
            if pw is not None:
                src.set_property("user-pw", pw)
            Gst.util_set_object_arg(src, "protocols", "tcp")
            src.set_property("latency", enc["rtsp_latency_ms"])
            src.set_property("tcp-timeout", 10_000_000)   # µs
            src.connect("select-stream", self._on_select_stream)
            src.connect("pad-added", self._on_pad_added)

        q = Gst.ElementFactory.make("queue", "in")
        q.set_property("max-size-buffers", 3)
        q.set_property("max-size-bytes", 0)
        q.set_property("max-size-time", 0)
        Gst.util_set_object_arg(q, "leaky", "downstream")

        sink = self._make_webrtcsink()
        for el in (src, q, sink):
            p.add(el)
        sinkpad = sink.request_pad_simple("video_%u")
        if q.get_static_pad("src").link(sinkpad) != Gst.PadLinkReturn.OK:
            raise RuntimeError("could not link queue to webrtcsink")
        q.get_static_pad("sink").add_probe(
            Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM, self._probe)
        q.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._probe_out)

        bus = p.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)

        self.pipeline = p
        self.state = "starting"
        self.started_at = time.monotonic()
        self.last_buffer = 0.0
        self.healthy_since = None
        if p.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            self.schedule_restart("could not start the pipeline")
            return
        if self.limiter is not None:
            self.limiter.started()
        if self.kind == "ring":
            # Like ring-client-api (used by ring-mqtt): ask Ring for a key frame
            # every 4 s; the first one is what lets decoding start.
            GLib.timeout_add_seconds(4, self._rtc_request_keyframe, gen)

    # ---- Ring live view (direct): webrtcbin as the receiving peer
    #
    # Offer: recvonly audio (Opus) + recvonly video (H.264), trickle ICE,
    # NO bundling (bundle-policy none), like ring-client-api (bundlePolicy
    # "disable"). With max-bundle, webrtcbin marks every m-line after the
    # first "a=bundle-only" with port 0 (RFC 8843); a peer that does not
    # implement bundle-only reads port 0 as "rejected", i.e. Ring would
    # drop the video m-line. Recvonly audio is what Home Assistant's browser
    # offers too (ring-client-api offers sendrecv only for two-way talk).
    # python-ring-doorbell sends the offer to Ring over its signalling
    # websocket and calls back with Ring's answer and ICE candidates
    # (ringdirect.py, Ring thread -> GLib.idle_add -> here). Audio is
    # received only because Ring expects an audio section; it is dropped.
    RING_VIDEO_CAPS = ("application/x-rtp, media=video, encoding-name=H264, payload=96, clock-rate=90000, "
                       "packetization-mode=(string)1, profile-level-id=(string)640029, "
                       "level-asymmetry-allowed=(string)1, rtcp-fb-nack=(boolean)true, "
                       "rtcp-fb-nack-pli=(boolean)true, rtcp-fb-ccm-fir=(boolean)true")
    RING_AUDIO_CAPS = ("application/x-rtp, media=audio, encoding-name=OPUS, payload=111, clock-rate=48000, "
                       "encoding-params=(string)2")
    # Receiver feedback (ring.webrtc_feedback, default on). go2rtc's Ring
    # client (pion: NACK responder + TWCC sender interceptors) offers the
    # transport-wide-cc header extension and sends TWCC feedback, and
    # ring-client-api (werift) sends NACKs. Without any of it Ring's sender
    # sees only receiver reports and lowers the picture on its own. webrtcbin:
    # do-nack on the transceiver makes the jitter buffer request
    # retransmissions (and adds RTX to the offer); an extmap-N field in the
    # codec caps puts the extension in the offer, and rtpsession then sends
    # TWCC feedback if Ring's answer keeps it (no answer extmap = no TWCC,
    # nothing else changes). REMB is not offered: webrtcbin cannot send it.
    TWCC_URI = "http://www.ietf.org/id/draft-holmer-rmcat-transport-wide-cc-extensions-01"
    RING_TWCC_EXT_ID = 3
    RING_FEEDBACK_CAPS = (', rtcp-fb-transport-cc=(boolean)true, extmap-%d=(string)"%s"'
                          % (RING_TWCC_EXT_ID, TWCC_URI))

    def _rtc_feedback_on(self) -> bool:
        return bool(self.app.cfg["ring"].get("webrtc_feedback", True)) and not self.rtc_fb_failed

    def _make_ring_webrtcbin(self, gen):
        wb = Gst.ElementFactory.make("webrtcbin", "ring")
        wb.set_property("bundle-policy", GstWebRTC.WebRTCBundlePolicy.NONE)
        stun = self.app.cfg["ring"].get("stun_server")
        if stun:
            wb.set_property("stun-server", stun)
        wb.set_property("latency", self.app.cfg["encoder"]["rtsp_latency_ms"])
        recv = GstWebRTC.WebRTCRTPTransceiverDirection.RECVONLY
        wb.emit("add-transceiver", recv, Gst.Caps.from_string(self.RING_AUDIO_CAPS))
        fb = self._rtc_feedback_on()
        caps, twcc = None, False
        if fb:
            try:
                caps = Gst.Caps.from_string(self.RING_VIDEO_CAPS + self.RING_FEEDBACK_CAPS)
                twcc = caps is not None
            except Exception:
                caps = None
        if caps is None:
            caps = Gst.Caps.from_string(self.RING_VIDEO_CAPS)
        vt = wb.emit("add-transceiver", recv, caps)
        nack = False
        if fb and vt is not None:
            try:
                vt.set_property("do-nack", True)
                nack = True
            except Exception as e:
                self.log(logging.DEBUG, "do-nack not available: %s", e)
        self.rtc_fb_active = fb and (nack or twcc)
        what = ("feedback to Ring: NACK retransmission requests %s, transport-wide congestion feedback %s"
                % ("on" if nack else "unavailable", "offered" if twcc else "unavailable")) if fb else \
            ("feedback to Ring is off (%s)" % ("it broke the offer earlier" if self.rtc_fb_failed
                                               else "ring.webrtc_feedback = false"))
        self.log(logging.DEBUG if self._rtc_fb_logged else logging.INFO, "%s", what)
        self._rtc_fb_logged = True
        wb.connect("on-negotiation-needed", self._rtc_negotiation_needed, gen)
        wb.connect("on-ice-candidate", self._rtc_local_candidate, gen)
        wb.connect("pad-added", self._rtc_pad_added)
        wb.connect("notify::ice-connection-state", self._rtc_ice_state, gen)
        self.rtc, self.rtc_sid, self.rtc_pending, self.rtc_depay = wb, None, [], None
        return wb

    def _rtc_negotiation_needed(self, wb, gen):
        # webrtcbin thread
        promise = Gst.Promise.new_with_change_func(self._rtc_offer_created, wb, gen)
        wb.emit("create-offer", None, promise)

    def _rtc_offer_created(self, promise, wb, gen):
        try:
            reply = promise.get_reply()
            offer = reply.get_value("offer") if reply is not None else None
            if offer is None:
                GLib.idle_add(self._rtc_offer_failed, gen, "webrtcbin could not create an offer")
                return
            wb.emit("set-local-description", offer, None)
            GLib.idle_add(self._rtc_send_offer, offer.sdp.as_text(), gen)
        except Exception as e:
            GLib.idle_add(self._rtc_offer_failed, gen, f"creating the offer failed: {e}")

    def _rtc_offer_failed(self, gen, reason):
        if gen == self.gen and self.pipeline is not None and self.rtc_fb_active and not self.rtc_fb_failed:
            # never let the optional feedback additions stop live view: retry without them
            self.rtc_fb_failed = True
            self.log(logging.WARNING, "%s with feedback to Ring on; turning it off for this camera", reason)
        return self._rtc_fail(gen, reason)

    def _rtc_send_offer(self, sdp, gen):
        if gen != self.gen or self.pipeline is None:
            return False
        direct = self.app.manager.direct
        try:
            self.rtc_sid = direct.webrtc_start(
                self.id, sdp, lambda kind, data: GLib.idle_add(self._rtc_from_ring, kind, data, gen))
        except Exception as e:
            self.schedule_restart(f"Ring live view not possible: {e}")
            return False
        self.log(logging.DEBUG, "offer sent to Ring (session %s...)", self.rtc_sid[:8])
        for mline, cand in self.rtc_pending:
            direct.webrtc_candidate(self.rtc_sid, cand, mline)
        self.rtc_pending = []
        return False

    def _rtc_local_candidate(self, wb, mline, cand, gen):
        GLib.idle_add(self._rtc_local_candidate_main, mline, cand, gen)

    def _rtc_local_candidate_main(self, mline, cand, gen):
        if gen != self.gen or self.pipeline is None:
            return False
        t = diag.candidate_type(cand)
        if t:
            self.ice = dict(self.ice or {}, local_seen=sorted(set((self.ice or {}).get("local_seen", [])) | {t}))
        if self.rtc_sid:
            self.app.manager.direct.webrtc_candidate(self.rtc_sid, cand, int(mline))
        else:
            self.rtc_pending.append((int(mline), cand))
        return False

    def _rtc_from_ring(self, kind, data, gen):
        if gen != self.gen or self.pipeline is None or self.rtc is None:
            return False
        if kind == "sent":
            self.stage = "waiting for Ring" + (" (waking camera)" if self.battery else "")
            self.test_mark("Live view requested", True, "ticket fetched, offer sent to Ring")
        elif kind == "answer":
            _res, msg = GstSdp.SDPMessage.new()
            GstSdp.sdp_message_parse_buffer(bytes(data.encode()), msg)
            desc = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.ANSWER, msg)
            self.rtc.emit("set-remote-description", desc, None)
            video = re.search(r"(?m)^m=video (\d+)", data)
            if video and video.group(1) == "0":
                self.log(logging.WARNING, "Ring's answer rejects the video section (port 0)")
            try:
                self.log(logging.INFO, "Ring's answer, %s", diag.sdp_media_summary(data, "video"))
            except Exception as e:
                self.log(logging.DEBUG, "answer summary: %s", e)
            self.log(logging.INFO, "Ring answered; connecting")
            self.stage = "connecting to Ring"
            self.test_mark("Answer from Ring", True,
                           "video " + ("rejected (port 0)" if video and video.group(1) == "0" else "accepted"))
        elif kind == "candidate":
            cand, mline = data
            if cand:
                self.rtc.emit("add-ice-candidate", int(mline), cand)
                t = diag.candidate_type(cand)
                if t:
                    self.ice = dict(self.ice or {}, remote_seen=sorted(set((self.ice or {}).get("remote_seen", [])) | {t}))
        elif kind == "closed":
            self.test_fail(str(data))
            self._session_over(str(data))
        else:
            self.schedule_restart(str(data))
        return False

    def _rtc_fail(self, gen, reason):
        if gen == self.gen and self.pipeline is not None:
            self.schedule_restart(reason)
        return False

    def _rtc_ice_state(self, wb, _pspec, gen):
        try:
            st = wb.get_property("ice-connection-state")
        except Exception:
            return
        if st == GstWebRTC.WebRTCICEConnectionState.FAILED:
            GLib.idle_add(self._rtc_ice_failed, gen)
        elif st in (GstWebRTC.WebRTCICEConnectionState.CONNECTED, GstWebRTC.WebRTCICEConnectionState.COMPLETED):
            GLib.idle_add(self._rtc_connected, gen)

    def _rtc_ice_failed(self, gen):
        # Blame the container's network only while no Ring live view has ever
        # connected since start; otherwise UDP demonstrably works and it was
        # Ring / the camera this time (busy, asleep, weak Wi-Fi).
        return self._rtc_fail(gen, ring_ice_failure_reason(getattr(self.app, "ring_connected_once", False)))

    def _rtc_connected(self, gen):
        if gen == self.gen and self.pipeline is not None:
            try:
                self.app.ring_connected_once = True
            except Exception:
                pass
            self.ice = dict(self.ice or {}, state="connected")
            self.stage = "waiting for video" + (" (camera waking)" if self.battery else "")
            self.test_mark("ICE connected", True, "media path to Ring is up")
        return False

    def _rtc_pad_added(self, wb, pad):
        if pad.get_direction() != Gst.PadDirection.SRC:
            return
        caps = pad.get_current_caps() or pad.query_caps(None)
        s = caps.get_structure(0)
        media = s.get_string("media")
        if media == "video":
            enc_name = (s.get_string("encoding-name") or "").upper()
            codec = {"H264": "h264", "H265": "h265"}.get(enc_name)
            if codec is None:
                self.log(logging.ERROR, "Ring sends %s video; only H.264 and H.265 are supported", enc_name)
                GLib.idle_add(lambda: self.schedule_restart("unsupported codec") and False)
                return
            try:   # RTP arriving at all? (watchdog: weak stream vs. dead session)
                pad.add_probe(Gst.PadProbeType.BUFFER | Gst.PadProbeType.BUFFER_LIST, self._probe_rtp)
            except Exception as e:
                self.log(logging.DEBUG, "RTP counter: %s", e)
            self._link_decoder(pad, codec, from_ring=True)
            return
        # audio (or anything else): drop it, but keep the pad linked
        p = self.pipeline
        if p is None:
            return
        fs = Gst.ElementFactory.make("fakesink", None)
        fs.set_property("sync", False)
        fs.set_property("async", False)
        p.add(fs)
        fs.sync_state_with_parent()
        pad.link(fs.get_static_pad("sink"))
        self.log(logging.DEBUG, "dropping Ring %s stream", media)

    def _rtc_request_keyframe(self, gen):
        if gen != self.gen or self.pipeline is None:
            return False
        d = self.rtc_depay
        if d is not None:
            ev = GstVideo.video_event_new_upstream_force_key_unit(Gst.CLOCK_TIME_NONE, True, 0)
            d.get_static_pad("src").send_event(ev)
        return True

    def _session_over(self, reason):
        """An on-demand stream ended. After a long healthy run that is a session
        limit (Ring: ~10 minutes): reconnect at once, without counting a failure."""
        ran = time.monotonic() - self.healthy_since if self.healthy_since else 0
        if self.last_buffer and ran >= SESSION_MIN:
            self.schedule_restart(f"{reason} after {int(ran)} s (session limit); reconnecting",
                                  delay=1, failure=False)
        else:
            self.schedule_restart(reason)

    def _make_webrtcsink(self):
        enc = self.app.cfg["encoder"]
        sink = Gst.ElementFactory.make("webrtcsink", "webrtc")
        sink.set_property("video-caps", Gst.Caps.from_string("video/x-h264"))
        sink.set_property("stun-server", None)
        Gst.util_set_object_arg(sink, "congestion-control", "gcc")
        sink.set_property("min-bitrate", enc["min_bitrate"])
        sink.set_property("start-bitrate", enc["start_bitrate"])
        sink.set_property("max-bitrate", enc["max_bitrate"])
        sink.set_property("meta", Gst.Structure.new_from_string(f'meta, camera=(string)"{self.id}"'))
        port = self.app.cfg["server"]["signalling_port"]
        sink.get_property("signaller").set_property("uri", f"ws://127.0.0.1:{port}")

        sink.connect("consumer-added", self._on_consumer_added)
        sink.connect("consumer-removed", self._on_consumer_removed)
        sink.connect("consumer-pipeline-created", self._on_consumer_pipeline)
        sink.connect("encoder-setup", self._on_encoder_setup)
        sink.connect("define-encoder-bitrates", self._on_define_bitrates)
        if enc["smooth_mitigation"]:
            sink.connect("configure-mitigation-caps", self._on_mitigation_caps)
        return sink

    def stop(self, idle: bool = False):
        if self.restart_timer:
            GLib.source_remove(self.restart_timer)
            self.restart_timer = None
        self.gen += 1             # orphan any callbacks still on their way
        sid, self.rtc_sid = self.rtc_sid, None
        self.rtc, self.rtc_depay, self.rtc_pending = None, None, []
        self.still_valve, self.still_caps, self.still_next = None, None, 0.0
        if sid and self.app.manager.direct is not None:
            try:
                self.app.manager.direct.webrtc_close(self.id, sid)
            except Exception:
                log.exception("closing the Ring live view")
        # Forget the viewers first: webrtcsink's own consumer-removed signals
        # during teardown then find nothing, so these count as ended by us
        # (the page may well still be open), not as pages that went away.
        with self.lock:
            for c in self.consumers.values():
                for _ in range(c.sessions):
                    self.app.hints.consumer_removed(c.peer, ours=True)
            self.consumers.clear()
        p, self.pipeline = self.pipeline, None
        if p is not None:
            bus = p.get_bus()
            bus.remove_signal_watch()
            p.set_state(Gst.State.NULL)
        self.last_buffer = 0.0
        self.healthy_since = None
        self.stage = None
        if self.limiter is not None:
            self.limiter.stopped()
        self.state = "idle" if idle else "stopped"

    def schedule_restart(self, reason: str, delay: float | None = None, failure: bool = True):
        if self.restart_timer or self.app.stopping:
            return
        reason = diag.redact_text(reason)
        if failure:
            self.failures += 1
            msg = self.set_error(reason)
            self.test_fail(msg)
        self.restarts += 1
        if delay is None:
            delay = min(60, 2 ** min(self.failures, 6))
            if self.on_demand:
                delay = min(delay, 30)
        delay = max(1, int(delay))
        if failure:
            self.log(logging.WARNING, "%s - restarting in %d s (attempt %d)", reason, delay, self.failures)
        else:
            self.log(logging.INFO, "%s", reason)
        if self.ctl is not None and self.consumer_count() > 0:
            # our own restart drops these viewers; keep the camera wanted while they reconnect
            self.ctl.hold(time.monotonic(), delay + 45)
        self.stop()
        self.state = f"waiting to restart ({reason})"
        self.retry_at = time.monotonic() + delay
        self.restart_timer = GLib.timeout_add_seconds(delay, self._restart_cb)
        if failure:
            self.app.on_camera_failure(self)

    def _restart_cb(self):
        self.restart_timer = None
        try:
            self.start()
        except Exception as e:
            self.log(logging.ERROR, "start failed: %s", diag.redact_text(e))
            self.schedule_restart(str(e) or "start failed")
        return False

    def retry_now(self):
        """Admin "Retry now": forget the backoff and start at once."""
        if self.restart_timer:
            GLib.source_remove(self.restart_timer)
            self.restart_timer = None
        self.failures = 0
        self.blocked_until = None
        if self.pipeline is not None:
            self.stop()
        if self.ctl is not None:
            self.ctl.hold(time.monotonic(), WAKE_HOLD)
            if not self.ctl.running:
                self.app.demand_soon()       # START goes through the battery limiter
                return
        self.app._start(self)

    def watchdog(self, now: float):
        if self.pipeline is None or self.restart_timer:
            return
        stall = self.app.cfg["encoder"]["stall_seconds"]
        rtp_flowing = self._rtp_flowing(now, stall) if self.kind == "ring" else False
        if self.last_buffer == 0.0:
            first = max(45.0 if self.kind != "rtsp" else 30.0, stall * 3)
            if now - self.started_at > first:
                if self.kind == "ring-mqtt":
                    why = ("ring-mqtt's RTSP server unreachable, wrong address/credentials, or Ring did "
                           "not start the stream")
                elif self.kind == "ring":
                    why = "Ring did not deliver video (see the Ring lines above); reached: " + (self.stage or "?")
                else:
                    why = "camera offline, wrong URL/credentials, or decoder problem; reached: " + (self.stage or "?")
                self.schedule_restart(f"no video within {int(now - self.started_at)} s ({why})")
            return
        if now - self.last_buffer > stall:
            gap = now - self.last_buffer
            if rtp_flowing and gap <= stall * RING_PICTURE_GRACE:
                # Weak Ring stream (packet loss, long key-frame interval): the
                # session is alive, a new session would only re-wake the camera.
                # Ask for a key frame and give it more time.
                if now - self._kf_asked >= stall:
                    self._kf_asked = now
                    self.log(logging.INFO, "no picture for %d s but video packets still arrive (weak stream); "
                             "asked Ring for a key frame, waiting up to %d s", int(gap),
                             int(stall * RING_PICTURE_GRACE))
                    try:
                        self._rtc_request_keyframe(self.gen)
                    except Exception as e:
                        self.log(logging.DEBUG, "key frame request: %s", e)
                return
            if self.kind == "ring" and rtp_flowing:
                why = f"stream stopped: no frames for {int(gap)} s although video packets kept arriving"
            else:
                why = f"stream stopped: no frames for {int(gap)} s"
            if self.on_demand:
                self._session_over(why)
            else:
                self.schedule_restart(f"stalled: no frames for {int(now - self.last_buffer)} s")
            return
        if self.healthy_since and now - self.healthy_since > 60 and self.failures:
            self.failures = 0

    def _rtp_flowing(self, now, stall) -> bool:
        """Ring: did video RTP arrive within the last stall seconds? Called on
        every watchdog tick so last_rtp follows the probe's counter."""
        n = self.rtp_in
        if n != self._rtp_seen:
            self._rtp_seen, self.last_rtp = n, now
        return bool(self.last_rtp) and now - self.last_rtp <= stall

    # ---- source side
    def _on_select_stream(self, src, num, caps):
        s = caps.get_structure(0)
        media = s.get_string("media")
        keep = media == "video"
        if not keep:
            self.log(logging.DEBUG, "ignoring %s stream %d", media, num)
        return keep

    def _on_pad_added(self, src, pad):
        caps = pad.get_current_caps() or pad.query_caps(None)
        s = caps.get_structure(0)
        if s.get_string("media") != "video":
            return
        enc_name = (s.get_string("encoding-name") or "").upper()
        codec = {"H264": "h264", "H265": "h265"}.get(enc_name)
        if codec is None:
            self.log(logging.ERROR, "camera sends %s video; only H.264 and H.265 are supported", enc_name)
            GLib.idle_add(lambda: self.schedule_restart("unsupported codec") and False)
            return
        if self.cfg["codec"] not in ("auto", codec):
            self.log(logging.WARNING, "config says %s but the camera sends %s; using %s",
                     self.cfg["codec"], codec, codec)
        GLib.idle_add(self._connected_main, codec, self.gen)
        self._link_decoder(pad, codec)

    def _connected_main(self, codec, gen):
        if gen == self.gen and self.pipeline is not None:
            self.stage = "waiting for video"
            self.test_mark("Connect", True, f"camera answered; it sends {codec.upper()}")
        return False

    def _link_decoder(self, pad, codec, from_ring=False):
        va = self.app.cfg["encoder"]["mode"] == "va"
        names = [f"rtp{codec}depay", f"{codec}parse", (f"va{codec}dec" if va else f"avdec_{codec}")]
        els = []
        for n in names:
            el = Gst.ElementFactory.make(n, None)
            if el is None:
                self.log(logging.ERROR, "element %s missing; cannot decode %s", n, codec)
                GLib.idle_add(lambda: self.schedule_restart("missing decoder") and False)
                return
            els.append(el)
        if va:
            # Keep frames on the GPU (webrtcsink then scales with vapostproc per
            # viewer). va_memory = false downloads them to system memory instead.
            cf = Gst.ElementFactory.make("capsfilter", None)
            use_va_mem = bool(self.app.cfg["encoder"]["va_memory"])
            if use_va_mem:
                # This webrtcsink build may not take VAMemory on its input: ask
                # before linking, and download to system memory if it does not
                # (otherwise the link fails and no camera ever shows video).
                try:
                    q_in = self.pipeline.get_by_name("in") if self.pipeline is not None else None
                    accepted = q_in.get_static_pad("sink").query_caps(None) if q_in is not None else None
                    if accepted is not None and not accepted.can_intersect(
                            Gst.Caps.from_string("video/x-raw(memory:VAMemory)")):
                        use_va_mem = False
                        if not getattr(self.app, "_va_mem_warned", False):
                            self.app._va_mem_warned = True
                            self.log(logging.WARNING, "GPU memory hand-over is not supported by this "
                                     "webrtcsink; using system memory instead")
                except Exception:
                    use_va_mem = False
            self.va_mem_effective = use_va_mem
            mem = "video/x-raw(memory:VAMemory)" if use_va_mem else "video/x-raw"
            cf.set_property("caps", Gst.Caps.from_string(mem))
            els.append(cf)
        p = self.pipeline
        if p is None:
            return
        self._size_lock = None
        if from_ring:
            # Ring changes the picture size while streaming (1080p -> 720p ->
            # 360p as it adapts). webrtcsink's per-viewer encoders keep the size
            # they started with, so a smaller frame is read with the old row
            # length: repeated, green pictures. Scale every frame to one fixed
            # size (the largest this camera has sent) before it goes on.
            gpu = va and getattr(self, "va_mem_effective", False)
            scaler = Gst.ElementFactory.make("vapostproc" if gpu else "videoscale", None)
            lock = Gst.ElementFactory.make("capsfilter", None)
            if scaler is not None and lock is not None:
                if scaler.find_property("add-borders") is not None:
                    scaler.set_property("add-borders", False)
                els += [scaler, lock]
                self._size_lock = (lock, "video/x-raw(memory:VAMemory)" if gpu else "video/x-raw")
                els[2].get_static_pad("src").add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, self._probe_size_lock)
        if from_ring:
            depay = els[0]
            for prop in ("request-keyframe", "wait-for-keyframe"):
                if depay.find_property(prop) is not None:
                    depay.set_property(prop, True)
            self.rtc_depay = depay
        for el in els:
            p.add(el)
        tee = self._still_branch(p)
        if tee is not None:
            els.append(tee)
        for a, b in zip(els, els[1:] + [p.get_by_name("in")]):
            if not a.link(b):
                # e.g. the VA decoder cannot output VAMemory: say so instead of
                # waiting for the no-video watchdog
                self.log(logging.ERROR, "cannot link %s to %s (try GPU memory hand-over off in "
                         "Settings > Video quality)", a.get_factory().get_name(), b.get_factory().get_name())
        self.codec = codec
        # encoded access units after the parser: incoming bitrate and key-frame interval
        els[1].get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._probe_encoded)
        for el in els:
            el.sync_state_with_parent()
        for el in self._still_els:
            el.sync_state_with_parent()
        res = pad.link(els[0].get_static_pad("sink"))
        self.log(logging.INFO, "%s stream is %s, decoding with %s (link %s)",
                 "Ring" if from_ring else "camera", codec.upper(), names[2], res.value_nick)

    def _probe_size_lock(self, pad, info):
        """Decoder output caps: fix the size webrtcsink sees (see _link_decoder)."""
        ev = info.get_event()
        if ev is None or ev.type != Gst.EventType.CAPS:
            return Gst.PadProbeReturn.OK
        try:
            st = ev.parse_caps().get_structure(0)
            ok_w, w = st.get_int("width")
            ok_h, h = st.get_int("height")
            if not (ok_w and ok_h and w > 0 and h > 0):
                return Gst.PadProbeReturn.OK
            best = getattr(self, "_max_src", None)
            if best is None or w * h > best[0] * best[1]:
                best = self._max_src = (w, h)       # remembered across sessions of this camera
            sl = self._size_lock
            if sl is not None and not getattr(sl[0], "_camwall_locked", False):
                lock, mem = sl
                lock._camwall_locked = True
                lock.set_property("caps", Gst.Caps.from_string(
                    f"{mem},width={best[0]},height={best[1]},pixel-aspect-ratio=1/1"))
                self.log(logging.INFO, "picture size fixed at %dx%d for the viewers (camera sends %dx%d now)",
                         best[0], best[1], w, h)
        except Exception:
            log.exception("size lock")
        return Gst.PadProbeReturn.OK

    # ---- stills: a JPEG from the already-decoded video every few seconds
    #
    # decoder -> tee -> queue "in" -> webrtcsink            (unchanged path)
    #               \-> queue (leaky, 1) -> valve (closed) -> [vapostproc] ->
    #                    videoconvert -> videoscale -> caps -> jpegenc -> appsink
    # The valve is opened for one frame every stills.live_sample_seconds
    # (App._tick), so the branch costs nothing between samples; the leaky
    # queue keeps JPEG encoding off the video path. Any missing element just
    # disables the stills (the video is unaffected).
    def _still_branch(self, p):
        self._still_els = []
        try:
            if not float(self.app.manager.stills_cfg.get("live_sample_seconds", 10) or 0):
                return None       # 0 = off: the video path is built exactly as without stills
        except Exception:
            pass
        enc = self.app.cfg["encoder"]
        va_mem = enc["mode"] == "va" and enc["va_memory"] and getattr(self, "va_mem_effective", True)
        names = ["tee", "queue", "valve"] + (["vapostproc"] if va_mem else []) + [
            "videoconvert", "videoscale", "capsfilter", "jpegenc", "appsink"]
        els = []
        for n in names:
            el = Gst.ElementFactory.make(n, None)
            if el is None:
                self.log(logging.INFO, "stills from live video are off (GStreamer element %s missing)", n)
                return None
            els.append(el)
        tee, q, valve = els[0], els[1], els[2]
        caps, jpeg, sink = els[-3], els[-2], els[-1]
        tee.set_property("allow-not-linked", True)
        q.set_property("max-size-buffers", 1)
        q.set_property("max-size-bytes", 0)
        q.set_property("max-size-time", 0)
        Gst.util_set_object_arg(q, "leaky", "downstream")
        valve.set_property("drop", True)
        caps.set_property("caps", Gst.Caps.from_string("video/x-raw"))
        jpeg.set_property("quality", 80)
        for k, v in (("emit-signals", True), ("max-buffers", 1), ("drop", True), ("sync", False), ("async", False)):
            sink.set_property(k, v)
        sink.connect("new-sample", self._on_still_sample, self.gen)
        for el in els[1:]:
            p.add(el)
        ok = True
        for a, b in zip(els[1:], els[2:]):
            ok = ok and a.link(b)
        if not ok:
            self.log(logging.INFO, "stills from live video are off (cannot link the sampling branch)")
            for el in els[1:]:
                el.set_state(Gst.State.NULL)
                p.remove(el)
            return None
        p.add(tee)
        tpad = tee.request_pad_simple("src_%u")
        if tpad.link(q.get_static_pad("sink")) != Gst.PadLinkReturn.OK:
            self.log(logging.INFO, "stills from live video are off (tee link failed)")
        self.still_valve, self.still_caps = valve, caps
        self._still_els = els[1:]
        return tee

    def still_sample(self):
        """Open the valve for the next decoded frame (main loop)."""
        v = self.still_valve
        if v is not None and self.pipeline is not None:
            v.set_property("drop", False)

    def _on_still_sample(self, sink, gen):
        sample = sink.emit("pull-sample")
        v = self.still_valve
        if v is not None:
            v.set_property("drop", True)
        if sample is None or gen != self.gen:
            return Gst.FlowReturn.OK
        buf = sample.get_buffer()
        ok, info = buf.map(Gst.MapFlags.READ)
        if ok:
            try:
                data = bytes(info.data)
            finally:
                buf.unmap(info)
            try:
                self.app.manager.on_snapshot(self.id, data, time.time(), source="live")
            except Exception:
                log.exception("saving a still")
        return Gst.FlowReturn.OK

    def _still_size(self, w, h):
        """Stills from live video: at most 1280 px wide (the wall asks for
        smaller copies by size)."""
        c = self.still_caps
        if c is None or not w or not h:
            return
        tw = min(w, 1280) // 2 * 2
        th = max(2, int(round(h * tw / w)) // 2 * 2)
        c.set_property("caps", Gst.Caps.from_string(
            f"video/x-raw, width=(int){tw}, height=(int){th}, pixel-aspect-ratio=(fraction)1/1"))

    def _probe_encoded(self, pad, info):
        try:
            buf = info.get_buffer()
            if buf is not None:
                self.stats.on_data(buf.get_size(), not buf.has_flags(Gst.BufferFlags.DELTA_UNIT))
        except Exception:
            pass
        return Gst.PadProbeReturn.OK

    def _probe_rtp(self, pad, info):
        self.rtp_in += 1          # just a counter; the watchdog turns it into "last seen"
        return Gst.PadProbeReturn.OK

    def _probe_out(self, pad, info):
        self.stats.queue_out += 1
        return Gst.PadProbeReturn.OK

    def _probe(self, pad, info):
        if info.type & Gst.PadProbeType.BUFFER:
            now = time.monotonic()
            if self.last_buffer == 0.0:
                self.healthy_since = now
                self.state = "streaming"
                self.log(logging.INFO, "receiving video (%.1f s after start)", now - self.started_at)
                GLib.idle_add(self._first_frame_main, self.gen, now - self.started_at)
            self.last_buffer = now
            self.stats.on_frame(now)
            self.stats.queue_in += 1
        else:
            ev = info.get_event()
            if ev is not None and ev.type == Gst.EventType.CAPS:
                self._on_caps(ev.parse_caps())
        return Gst.PadProbeReturn.OK

    def _first_frame_main(self, gen, took):
        if gen != self.gen or self.pipeline is None:
            return False
        self.wake_s = round(took, 1)
        self.error = None            # live again: the last failure is history (kept in the log)
        self.stage = "live"
        self.test_mark("First video frame", True, f"after {took:.1f} s")
        if self.src:
            self._test_details()
        return False

    def _test_details(self):
        w, h, fps = self.src
        self.test_mark("Stream details", True, f"{(self.codec or '?').upper()} {w}x{h}"
                       + (f" @ {float(fps):g} fps" if fps else ""))

    def _on_caps(self, caps):
        s = caps.get_structure(0)
        ok_w, w = s.get_int("width")
        ok_h, h = s.get_int("height")
        if not (ok_w and ok_h):
            return
        fps = None
        ok, n, d = s.get_fraction("framerate")
        if ok and n > 0 and d > 0:
            fps = Fraction(n, d)
        new = (w, h, fps)
        if new != self.src:
            self.src = new
            self._still_size(w, h)
            try:
                self.app.manager.info.update(self.id, w, h, float(fps) if fps else self.cfg.get("fps"),
                                             source="stream")
            except Exception:
                log.exception("saving camera size")
            if self.last_buffer:
                GLib.idle_add(lambda g=self.gen: (g == self.gen and self.pipeline is not None
                                                  and self._test_details()) and False)
            feat = caps.get_features(0).to_string() if caps.get_features(0) else ""
            self.log(logging.INFO, "source %dx%d @ %s fps %s", w, h,
                     f"{float(fps):g}" if fps else "unknown", f"({feat})" if feat else "")
            if fps is None:
                self.log(logging.INFO, "camera does not advertise its framerate; assuming %g fps for "
                         "bitrate maths (set fps = ... on this camera to change)", self.fps_for_math())

    # ---- policy helpers
    def fps_for_math(self) -> float:
        if self.src and self.src[2]:
            return float(self.src[2])
        return self.cfg["fps"] or 20.0

    def levels(self, w=None, h=None, fps=None):
        if w is None:
            if not self.src:
                return None
            w, h, fps = self.src
        return self.app.levels(w, h, fps, self.cfg["fps"] or 20.0)

    def camera_max(self) -> int:
        enc = self.app.cfg["encoder"]
        if self.cfg["max_bitrate"]:
            return min(self.cfg["max_bitrate"], enc["max_bitrate"])
        lv = self.levels()
        full = lv.full_rate() if lv else enc["max_bitrate"]
        return max(enc["min_bitrate"], min(enc["max_bitrate"], int(full * 1.1)))

    def cap_for(self, peer: str):
        """(cap bit/s, human description)."""
        enc = self.app.cfg["encoder"]
        cmax = self.camera_max()
        tile = self.app.hints.get(peer, self.id)
        if tile is None or not self.src:
            return cmax, "no size hint, camera max"
        sw, sh, _ = self.src
        nw, nh = policy.needed_size(tile["w"], tile["h"], tile["fit"], sw, sh)
        cap = policy.cap_for_size(nw, nh, self.fps_for_math(), enc["bits_per_pixel"],
                                  enc["min_bitrate"], cmax)
        return cap, f"tile {int(tile['w'])}x{int(tile['h'])} {tile['fit']} needs {nw}x{nh}"

    def gcc_target(self, cap: int) -> int:
        enc = self.app.cfg["encoder"]
        return max(enc["min_bitrate"], min(enc["max_bitrate"], int(cap * 1.25 + 100_000)))

    # ---- webrtcsink signal handlers (called from GStreamer threads while
    #      webrtcsink holds internal locks: never call back into webrtcsink here)
    def _consumer(self, peer) -> Consumer:
        c = self.consumers.get(peer)
        if c is None:
            c = self.consumers[peer] = Consumer(peer)
        return c

    def _on_consumer_pipeline(self, sink, peer, pipeline):
        name = pipeline.get_name()

        def added(_bin, _sub, el):
            f = el.get_factory()
            if f is not None and f.get_name() == "rtpgccbwe":
                with self.lock:
                    self._consumer(peer).gccs.append((name, el))
        pipeline.connect("deep-element-added", added)

    def _on_consumer_added(self, sink, peer, webrtcbin):
        try:
            self.app.hints.consumer_added(peer)
            with self.lock:
                c = self._consumer(peer)
                c.sessions += 1
                cap, why = self.cap_for(peer)
                c.cap = cap
            self.log(logging.INFO, "viewer %s connected: cap %.2f Mbit/s (%s)", peer, cap / 1e6, why)
        except Exception:
            log.exception("consumer-added handler")

    def _on_consumer_removed(self, sink, peer, webrtcbin):
        try:
            parent = webrtcbin.get_parent()
            pname = parent.get_name() if parent is not None else None
            with self.lock:
                c = self.consumers.get(peer)
                if c is not None:
                    c.sessions -= 1
                    c.gccs = [(n, e) for (n, e) in c.gccs if n != pname]
                    if c.sessions <= 0:
                        del self.consumers[peer]
            if c is not None:
                self.app.hints.consumer_removed(peer)
            self.log(logging.INFO, "viewer %s disconnected", peer)
        except Exception:
            log.exception("consumer-removed handler")

    def _on_encoder_setup(self, sink, consumer_id, pad_name, encoder):
        try:
            name = encoder.get_factory().get_name()
            if not self.logged_encoder:
                self.logged_encoder = True
                self.log(logging.INFO, "webrtcsink selected encoder: %s", name)
            want = self.app.cfg["encoder"]["element"]
            if name != want:
                self.log(logging.ERROR, "webrtcsink is using %s, not the configured %s", name, want)
            rec = {"name": name, "frames": 0, "fps": None, "mark": (time.monotonic(), 0)}
            with self.lock:
                self.encoders[consumer_id] = rec

            def count(_pad, _info, r=rec):
                r["frames"] += 1
                return Gst.PadProbeReturn.OK
            encoder.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, count)
        except Exception:
            log.exception("encoder-setup handler")
        return False  # let webrtcsink apply its default encoder settings

    def _on_define_bitrates(self, sink, peer, overall, structure):
        try:
            return self._define_bitrates(peer, overall, structure)
        except Exception:
            log.exception("define-encoder-bitrates handler")
            return structure

    def _define_bitrates(self, peer, overall, structure):
        lv = self.levels()
        if lv is None:
            return structure
        fields = [structure.nth_field_name(i) for i in range(structure.n_fields())]
        now = time.monotonic()
        out = []
        changed = None
        with self.lock:
            c = self._consumer(peer)
            cap, why = self.cap_for(peer)
            if c.governor is None or c.governor.levels is not lv:
                c.governor = policy.StepGovernor(lv)
            for f in fields:
                ok, v = structure.get_int(f)
                if not ok:
                    continue
                if f.startswith("video"):
                    idx, v = c.governor.update(min(v, cap), now, cap)
                    if idx != c.level or cap != c.cap:
                        changed = (lv[idx], v, cap, why, c.cap != cap)
                    c.level, c.cap = idx, cap
                out.append(f"{f}=(int){int(v)}")
            target = self.gcc_target(cap)
            if c.gccs and not c.gcc_pending and (overall > target * 1.05 or c.gcc_applied != target):
                c.gcc_pending = True
                GLib.idle_add(self._apply_gcc, peer)
        if changed:
            L, v, cap, why, cap_changed = changed
            self.log(logging.INFO if cap_changed else logging.DEBUG,
                     "viewer %s: %dx%d@%g at %.2f Mbit/s (cap %.2f, %s)",
                     peer, L.width, L.height, float(L.fps), v / 1e6, cap / 1e6, why)
        if not out:
            return structure
        return Gst.Structure.new_from_string("webrtcsink/encoder-bitrates, " + ", ".join(out))

    def _apply_gcc(self, peer):
        """Main-loop: clamp this viewer's congestion controller to its cap, so
        it does not probe (and pad) far above what the tile can use."""
        with self.lock:
            c = self.consumers.get(peer)
            if c is None:
                return False
            c.gcc_pending = False
            cap, _ = self.cap_for(peer)
            target = self.gcc_target(cap)
            gccs = [e for _, e in c.gccs]
            c.gcc_applied = target
        for e in gccs:
            try:
                e.set_property("max-bitrate", target)
            except Exception as ex:
                self.log(logging.DEBUG, "could not set rtpgccbwe max-bitrate: %s", ex)
        return False

    def hints_changed(self, peer):
        with self.lock:
            c = self.consumers.get(peer)
            if c is None:
                return
            cap, why = self.cap_for(peer)
            old, c.cap = c.cap, cap
        if old != cap:
            self.log(logging.INFO, "viewer %s: new cap %.2f Mbit/s (%s)", peer, cap / 1e6, why)
            GLib.idle_add(self._apply_gcc, peer)

    def _on_mitigation_caps(self, sink, stream_name, video_info, bitrate, modes):
        try:
            try:
                w, h = int(video_info.width), int(video_info.height)
                fps = Fraction(video_info.fps_n, video_info.fps_d) if video_info.fps_n > 0 and video_info.fps_d > 0 else None
                lv = self.levels(w, h, fps)
            except Exception:
                lv = self.levels()
            if lv is None:
                return Gst.Caps.from_string("video/x-raw(ANY)")
            try:
                m = int(modes)
            except Exception:
                m = 3
            L = lv.for_bitrate(bitrate)
            parts = ["video/x-raw(ANY)"]
            if L.scaled and m & 1:
                parts.append(f"width=(int){L.width}, height=(int){L.height}")
            if L.resampled and m & 2 and lv.fps_known:
                parts.append(f"framerate=(fraction){L.fps.numerator}/{L.fps.denominator}")
            return Gst.Caps.from_string(", ".join(parts))
        except Exception:
            log.exception("configure-mitigation-caps handler")
            return Gst.Caps.from_string("video/x-raw(ANY)")

    # ---- bus
    def _on_message(self, bus, msg):
        t = msg.type
        src = msg.src.get_name() if msg.src else "?"
        if t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            if "dec" in src:
                self.decode_errors += 1
            self.log(logging.ERROR, "error from %s: %s", src, diag.redact_text(err.message))
            self.log(logging.DEBUG, "debug: %s", diag.redact_text(dbg))
            if "Signalling" in err.message or "signalling" in (dbg or ""):
                self.log(logging.ERROR, "cannot reach the signalling server at ws://127.0.0.1:%d",
                         self.app.cfg["server"]["signalling_port"])
            reason = f"error from {src}: {err.message}"
            # rtspsrc puts the RTSP status ("Unauthorized (401)", "Not Found") in the debug text
            hint = re.search(r"(Unauthorized|Not Found|Forbidden|Connection refused|timed? ?out|"
                             r"Could not resolve[^\n]*|\b[45]\d\d\b[^\n]{0,40})", dbg or "", re.I)
            if hint:
                reason += f" ({hint.group(0).strip()})"
            if self.on_demand and src == "src":
                self._session_over(reason)
            else:
                self.schedule_restart(reason)
        elif t == Gst.MessageType.EOS:
            if self.on_demand:
                self._session_over("the stream ended (EOS)")
            else:
                self.schedule_restart("camera ended the stream (EOS)")
        elif t == Gst.MessageType.WARNING:
            w, _ = msg.parse_warning()
            self.log(logging.WARNING, "warning from %s: %s", src, diag.redact_text(w.message))
            if "dec" in src or "decod" in (w.message or "").lower():
                self.decode_errors += 1
        elif t == Gst.MessageType.STATE_CHANGED and msg.src == self.pipeline:
            old, new, _ = msg.parse_state_changed()
            self.log(logging.DEBUG, "pipeline %s -> %s", old.value_nick, new.value_nick)

    def status(self) -> dict:
        with self.lock:
            cons = {p: {"sessions": c.sessions, "cap": c.cap,
                        "level": (lambda L: f"{L.width}x{L.height}@{float(L.fps):g}")(c.governor.levels[c.level])
                        if c.governor is not None and c.level is not None else None}
                    for p, c in self.consumers.items()}
        src = None
        if self.src:
            src = {"width": self.src[0], "height": self.src[1],
                   "fps": float(self.src[2]) if self.src[2] else None}
        return {"state": self.state, "kind": self.kind, "on_demand": self.on_demand,
                "source": src, "viewers": cons,
                "seconds_since_frame": round(time.monotonic() - self.last_buffer, 1) if self.last_buffer else None}

    # ---- diagnostics (main loop): GStreamer-side numbers, cached for stats()
    def collect(self):
        now = time.monotonic()
        self.stats.tick(now)
        with self.lock:
            encs = list(self.encoders.values())
        for r in encs:
            t0, f0 = r["mark"]
            if now - t0 >= 1.0:
                r["fps"] = round((r["frames"] - f0) / (now - t0), 1)
                r["mark"] = (now, r["frames"])
        p = self.pipeline
        if p is None:
            return
        try:
            if self.kind == "ring" and self.rtc is not None:
                self._rtc_stats()
            else:
                self._jitter_stats(p)
        except Exception as e:
            self.log(logging.DEBUG, "stats: %s", e)

    def _jitter_stats(self, p):
        it = p.iterate_recurse()
        lost = late = 0
        jitter = None
        found = False
        while True:
            res, el = it.next()
            if res != Gst.IteratorResult.OK:
                break
            f = el.get_factory()
            if f is None or f.get_name() != "rtpjitterbuffer":
                continue
            s = el.get_property("stats")
            if s is None:
                continue
            found = True
            ok, v = s.get_uint64("num-lost")
            lost += v if ok else 0
            ok, v = s.get_uint64("num-late")
            late += v if ok else 0
            ok, v = s.get_uint64("avg-jitter")
            if ok:
                jitter = max(jitter or 0, v / 1e6)
        if found:
            self.rtp = {"lost": int(lost), "jitter_ms": round(jitter, 1) if jitter is not None else None,
                        "late": int(late)}

    def _rtc_stats(self):
        wb, gen = self.rtc, self.gen

        def done(promise, _data=None):
            try:
                reply = promise.get_reply()
                out = {"lost": 0, "jitter_ms": None, "late": 0}
                ice = {}

                def each(_field, value, _u=None):
                    if not isinstance(value, Gst.Structure):
                        return True
                    name = value.get_name()
                    if name == "inbound-rtp" or "inbound" in name:
                        ok, v = value.get_int64("packets-lost")
                        if not ok:
                            ok, v = value.get_int("packets-lost")
                        if ok:
                            out["lost"] += max(0, int(v))
                        ok, j = value.get_double("jitter")
                        if ok:
                            out["jitter_ms"] = max(out["jitter_ms"] or 0, round(j * 1000, 1))
                    elif "candidate" in name and "pair" not in name:
                        ct = value.get_string("candidate-type")
                        if ct:
                            key = "local" if "local" in name else "remote"
                            ice.setdefault(key, ct)
                    return True
                if reply is not None:
                    reply.foreach(each, None)
                GLib.idle_add(self._rtc_stats_main, gen, out, ice)
            except Exception as e:
                log.debug("webrtcbin stats: %s", e)
        wb.emit("get-stats", None, Gst.Promise.new_with_change_func(done, None))

    def _rtc_stats_main(self, gen, rtp, ice):
        if gen == self.gen:
            self.rtp = rtp
            if ice:
                self.ice = dict(self.ice or {}, **ice)
        return False

    def stats_view(self) -> dict:
        """CamStats (see the contract in README > Diagnostics)."""
        now = time.monotonic()
        d = self.detail()
        snap = self.stats.snapshot(now)
        live_for = (now - self.healthy_since) if (self.healthy_since and self.last_buffer) else None
        src = self.src or (None, None, None)
        with self.lock:
            consumers = list(self.consumers.items())
            encs = dict(self.encoders)
        enc_cfg = self.app.cfg["encoder"]
        viewers = []
        for peer, c in consumers:
            est = None
            for _n, el in c.gccs:
                try:
                    v = el.get_property("estimated-bitrate")
                    est = round(v / 1000, 1) if v else est
                except Exception:
                    pass
            lvl = None
            if c.governor is not None and c.level is not None:
                L = c.governor.levels[c.level]
                lvl = f"{L.width}x{L.height}@{float(L.fps):g}"
            e = encs.get(peer) or {}
            name = e.get("name")
            viewers.append({"peer": peer, "sessions": c.sessions, "cap_kbps": round(c.cap / 1000, 1) if c.cap else None,
                            "level": lvl, "estimated_kbps": est, "encoder": name,
                            "hardware": (name.startswith("va") or "qsv" in name or "nv" in name) if name else None,
                            "encode_fps": e.get("fps")})
        renew = None
        if self.kind == "ring" and live_for is not None:
            renew = max(0, round(RING_SESSION - live_for))
        ice = None
        if self.ice:
            ice = {"local": self.ice.get("local") or ("/".join(self.ice.get("local_seen", [])) or None),
                   "remote": self.ice.get("remote") or ("/".join(self.ice.get("remote_seen", [])) or None),
                   "state": self.ice.get("state")}
        out = {"id": self.id, "name": self.cfg.get("name") or self.id, "kind": self.kind, "state": d["state"],
               "stage": d["stage"], "on_demand": self.on_demand, "battery": self.cfg.get("battery"),
               "uptime_s": round(live_for, 1) if live_for is not None else None,
               "failures": self.failures, "restarts": self.restarts, "error": self.error,
               "last_error_at": self.last_error_at, "retry_in": d["retry_in"],
               "codec": self.codec, "width": src[0], "height": src[1],
               "fps_nominal": float(src[2]) if src[2] else (self.cfg.get("fps") or None),
               "decode_errors": self.decode_errors, "rtp": self.rtp, "ice": ice,
               "session_age_s": round(live_for, 1) if live_for is not None else None,
               "renew_in_s": renew, "wake_s": self.wake_s, "viewers": viewers}
        out.update(snap)
        if self.pipeline is None:
            out.update(fps_in=None, kbps_in=None)
        return out




class Control:
    """Settings reload / restart for the internal API (POST /reload,
    GET /settings/status, POST /restart). GStreamer-free.

    ``post(fn)`` runs fn on the owner's main context (GLib.idle_add in the
    full streamer); ``apply(parts)`` applies new settings there;
    ``boot_encoder`` is the encoder table this process started with:
    encoder changes cannot be applied live and set restart_required."""

    def __init__(self, source, apply, boot_encoder: dict, post=None, request_exit=None, extra_errors=()):
        self.source = source
        self.apply_fn = apply
        self.boot_encoder = boot_encoder
        self.post = post or (lambda fn: fn())
        self.request_exit = request_exit
        self.extra_errors = list(extra_errors)

    def check(self, force: bool = False) -> bool:
        parts = self.source.check(force)
        if parts is None:
            return False
        need = parts["encoder"] != self.boot_encoder
        if need and not self.source.restart_required:
            log.warning("settings: video quality / encoder settings changed; they take effect after a "
                        "restart of camwall (Settings page, or docker compose restart)")
        self.source.restart_required = need
        self.post(lambda: self._apply(parts))
        return True

    def _apply(self, parts):
        try:
            self.apply_fn(parts)
        except Exception:
            log.exception("settings: applying failed")
        return False

    def reload(self):
        self.check(force=True)

    def settings_status(self) -> dict:
        st = self.source.status()
        st["errors"] = st["errors"] + self.extra_errors
        return st

    def restart(self):
        log.info("restart requested from the admin UI; exiting so the container restarts")
        if self.request_exit:
            self.request_exit()


_scale_lock = threading.Lock()


def gst_scale_jpeg(data: bytes, width: int) -> bytes | None:
    """A smaller copy of a JPEG (for wall tiles); None on any problem."""
    with _scale_lock:
        pipe = Gst.parse_launch(
            "appsrc name=src caps=image/jpeg ! jpegdec ! videoconvert ! videoscale ! "
            f"video/x-raw,width={int(width)},pixel-aspect-ratio=1/1 ! jpegenc quality=80 ! "
            "appsink name=out sync=false")
        try:
            src, out = pipe.get_by_name("src"), pipe.get_by_name("out")
            pipe.set_state(Gst.State.PLAYING)
            src.emit("push-buffer", Gst.Buffer.new_wrapped(data))
            src.emit("end-of-stream")
            sample = out.emit("try-pull-sample", 3 * Gst.SECOND)
            if sample is None:
                return None
            buf = sample.get_buffer()
            ok, info = buf.map(Gst.MapFlags.READ)
            if not ok:
                return None
            try:
                return bytes(info.data)
            finally:
                buf.unmap(info)
        finally:
            pipe.set_state(Gst.State.NULL)


def versions() -> dict:
    gst = None
    try:
        gst = Gst.version_string() if Gst is not None else None
    except Exception:
        pass
    return {"camwall": os.environ.get("CAMWALL_VERSION") or "2026.12", "gstreamer": gst,
            "python": sys.version.split()[0]}


class HealthSampler:
    """Server-side numbers for GET /health: host/process CPU, RAM, GPU
    (sysstats.py, sampled every 10 s in its own thread because intel_gpu_top
    may take a moment) and a 10-minute history."""

    def __init__(self, app=None, every: float = 10.0):
        self.app, self.every = app, every
        self.latest = {}
        self.history = {"t": [], "cpu": [], "gpu": [], "mem": []}
        self._lk = threading.Lock()
        self._stop = threading.Event()
        try:
            import sysstats
            self.sampler = sysstats.Sampler()
        except Exception as e:      # never fatal
            log.warning("system statistics unavailable: %s", e)
            self.sampler = None

    def start(self):
        threading.Thread(target=self._run, name="health", daemon=True).start()

    def stop(self):
        self._stop.set()

    def sample_once(self):
        if self.sampler is None:
            return
        try:
            s = self.sampler.sample()
        except Exception as e:
            log.debug("sysstats: %s", e)
            return
        with self._lk:
            self.latest = s
            h = self.history
            host, gpu = s.get("host") or {}, s.get("gpu") or {}
            for k, v in (("t", round(time.time())), ("cpu", host.get("cpu_pct")), ("gpu", gpu.get("busy_pct")),
                         ("mem", host.get("mem_pct"))):
                h[k].append(v)
                del h[k][:-60]

    def _run(self):
        first = True
        while not self._stop.wait(1.0 if first else self.every):
            first = False
            self.sample_once()

    def view(self) -> dict:
        with self._lk:
            return {"system": dict(self.latest), "history": {k: list(v) for k, v in self.history.items()}}


def _encoder_info(cfg, cams) -> dict:
    e = cfg["encoder"]
    sessions = sum(sum(max(0, c.sessions) for c in cam.consumers.values()) for cam in cams)
    return {"element": e["element"], "mode": e["mode"], "hardware": e["mode"] == "va", "sessions": sessions}


class CameraActions:
    """Admin actions and diagnostics for the internal API (api.py). Called
    from HTTP threads; anything touching GStreamer runs on the main loop."""

    def __init__(self, app: "App"):
        self.app = app

    def _main(self, fn, timeout=5.0):
        box, ev = {}, threading.Event()

        def run():
            try:
                box["r"] = fn()
            except Exception as e:
                log.exception("camera action")
                box["r"] = {"error": f"internal error ({type(e).__name__})"}
            ev.set()
            return False
        GLib.idle_add(run)
        if not ev.wait(timeout):
            return {"error": "the streaming service is busy; try again"}
        return box["r"]

    def _cam(self, cam_id):
        return self.app.by_id.get(cam_id)

    def retry(self, cam_id):
        def f():
            cam = self._cam(cam_id)
            if cam is None:
                return {"error": "no such camera"}
            cam.log(logging.INFO, "retry requested from the admin panel")
            cam.retry_now()
            return {"ok": True}
        return self._main(f)

    def stop(self, cam_id):
        def f():
            cam = self._cam(cam_id)
            if cam is None:
                return {"error": "no such camera"}
            cam.log(logging.INFO, "stop requested from the admin panel")
            if cam.ctl is not None:
                cam.ctl.hold_until = float("-inf")
                cam.stop(idle=True)
                cam.ctl.stopped()
                return {"ok": True, "note": "stopped; it starts again when a screen shows it"}
            cam.stop(idle=True)
            cam.failures = 0
            return {"ok": True, "note": "stopped until the next retry or settings change"}
        return self._main(f)

    def wake(self, cam_id):
        def f():
            cam = self._cam(cam_id)
            if cam is None:
                return {"error": "no such camera"}
            if cam.ctl is None:
                cam.retry_now()
                return {"ok": True, "seconds": 0}
            now = time.monotonic()
            if cam.limiter is not None and cam.pipeline is None:
                wait, why = cam.limiter.check(now)
                if wait > 0:
                    return {"error": why, "retry_in": int(wait) + 1}
            cam.log(logging.INFO, "wake requested from the admin panel (kept on for %d s)", WAKE_HOLD)
            cam.ctl.hold(now, WAKE_HOLD)
            self.app.demand_soon()
            return {"ok": True, "seconds": WAKE_HOLD}
        return self._main(f)

    def test_start(self, cam_id):
        def f():
            cam = self._cam(cam_id)
            if cam is None:
                return {"error": "no such camera"}
            if cam.test and cam.test["running"]:
                return {"ok": True, "note": "a test is already running"}
            cam.log(logging.INFO, "live-view test started from the admin panel")
            cam.test_begin()
            t = cam.test
            if t["running"]:
                GLib.timeout_add_seconds(TEST_SECONDS, cam.test_timeout, t)
                if cam.pipeline is None:
                    if cam.limiter is not None:
                        wait, why = cam.limiter.check()
                        if wait > 0:
                            cam.test_fail(why + f"; try again in {int(wait) + 1} s")
                            return {"ok": True}
                    if cam.restart_timer:
                        GLib.source_remove(cam.restart_timer)
                        cam.restart_timer = None
                    cam.failures = 0
                    cam.blocked_until = None
                    if cam.ctl is not None:
                        cam.ctl.hold(time.monotonic(), TEST_SECONDS + 15)
                        if not cam.ctl.running:
                            cam.ctl.started(time.monotonic())
                    self.app._start(cam)
            return {"ok": True}
        return self._main(f)

    def test_get(self, cam_id):
        cam = self._cam(cam_id)
        return cam.test_view() if cam is not None else {"error": "no such camera"}

    def stats(self, cam_id):
        cam = self._cam(cam_id)
        return cam.stats_view() if cam is not None else {"error": "no such camera"}

    def health(self) -> dict:
        cams = self.app.cameras
        h = self.app.health.view()
        return {"uptime_s": round(time.time() - BOOT_WALL), "versions": versions(),
                "system": h["system"], "history": h["history"],
                "encoder": _encoder_info(self.app.cfg, cams),
                "cameras": {c.id: c.stats_view() for c in cams}, "video": True}


class LiteActions:
    """--hints-only / startup check failed: no pipelines to act on."""

    def __init__(self, cfg, why):
        self.cfg, self.why = cfg, why
        self.health_sampler = HealthSampler()
        self.health_sampler.start()

    def _no(self, *_a):
        return {"error": f"video is not running ({self.why}); see Settings > Diagnostics"}

    retry = stop = wake = test_start = _no

    def test_get(self, _cam_id):
        return {"running": False, "started_at": None, "stages": [], "result": None}

    def stats(self, cam_id):
        return self._no()

    def health(self):
        h = self.health_sampler.view()
        e = self.cfg["encoder"]
        return {"uptime_s": round(time.time() - BOOT_WALL), "versions": versions(), "system": h["system"],
                "history": h["history"], "encoder": {"element": e["element"], "mode": e["mode"],
                                                     "hardware": e["mode"] == "va", "sessions": 0},
                "cameras": {}, "video": False, "why": self.why}


class App:
    def __init__(self, cfg: dict, data_dir: str | None = None, source=None):
        self.cfg = cfg
        self.hints = HintStore()
        self.stopping = False
        self.exit_code = 0
        self.loop = None
        self._levels_cache = {}
        self._levels_lock = threading.Lock()
        self._sync_pending = False
        self._demand_pending = False
        self.stale_before: dict[str, float] = {}
        # any Ring live view reached ICE "connected" since start (then a later
        # ICE failure is not blamed on blocked UDP, see ring_ice_failure_reason)
        self.ring_connected_once = False
        self.by_id: dict[str, Camera] = {}      # replaced, never mutated (read from other threads)
        self.manager = Manager(cfg, data_dir, on_change=self._entries_changed)
        self.manager.state_fn = self.cam_state
        self.manager.detail_fn = self.cam_detail
        if Gst is not None:
            self.manager.snapshots.scaler = gst_scale_jpeg
        self.source = source or settings_mod.SettingsSource(None, {k: v for k, v in cfg.items() if k != "server"})
        self.control = Control(self.source, self.apply_settings, cfg["encoder"],
                               post=lambda fn: GLib.idle_add(fn), request_exit=self.request_restart)
        self.health = HealthSampler(self)
        self._ticks = 0

    @property
    def cameras(self):
        return list(self.by_id.values())

    def levels(self, w, h, fps, fallback_fps):
        key = (w, h, fps, fallback_fps)
        with self._levels_lock:
            lv = self._levels_cache.get(key)
            if lv is None:
                e = self.cfg["encoder"]
                lv = policy.Levels(w, h, fps, e["bits_per_pixel"], e["min_height"], e["min_fps"],
                                   fallback_fps=fallback_fps)
                self._levels_cache[key] = lv
            return lv

    def cam_state(self, cam_id: str) -> str:
        cam = self.by_id.get(cam_id)
        return cam.api_state() if cam is not None else "idle"

    def cam_detail(self, cam_id: str) -> dict:
        cam = self.by_id.get(cam_id)
        if cam is None:
            return {}
        d = cam.detail()
        d.pop("state", None)
        return d

    def demand_soon(self):
        if self.loop is not None and not self._demand_pending:
            self._demand_pending = True
            GLib.idle_add(self._demand_now)

    def on_camera_failure(self, cam):
        """Auto fallback: a Ring camera that failed ring.fallback_after times in
        a row from one source switches to the other source, if that knows it
        and the camera's own source setting is "auto"."""
        r = self.cfg.get("ring") or {}
        if cam.kind not in ("ring", "ring-mqtt") or not r.get("fallback", True):
            return
        if cam.failures < int(r.get("fallback_after", 3)):
            return
        if ((r.get("cameras") or {}).get(cam.id) or {}).get("source", "auto") != "auto":
            return
        other = self.manager.other_source(cam.id, cam.kind)
        if not other:
            return
        cam.log(logging.WARNING, "%d failed starts via %s; switching this camera to %s (auto fallback)",
                cam.failures, cam.kind, "ring-mqtt" if other == "mqtt" else "direct Ring")
        GLib.idle_add(lambda: self.manager.registry.set_fallback(cam.id, other) and False)

    def on_hint(self, peer):
        # called from the HTTP thread
        for cam in self.cameras:
            cam.hints_changed(peer)
        if self.loop is not None and not self._demand_pending:
            self._demand_pending = True
            GLib.idle_add(self._demand_now)

    def status(self):
        return {c.id: c.status() for c in self.cameras}

    # ---- settings (main loop)
    def apply_settings(self, parts):
        """New cameras / MQTT / Ring settings. The encoder table stays as
        started (webrtcsink chooses its encoder once per process)."""
        new = with_parts(self.cfg, parts)
        new["encoder"] = self.cfg["encoder"]
        self.cfg = new
        self.manager.apply(new)
        self._entries_changed(None)
        log.info("settings applied: %d configured camera(s); %s", len(new["cameras"]), describe_ring(new))

    def _poll_settings(self):
        try:
            self.control.check()
        except Exception:
            log.exception("settings: check failed")
        return True

    def request_restart(self):
        GLib.timeout_add(300, self._exit_for_restart)

    def _exit_for_restart(self):
        self.exit_code = EXIT_RESTART
        self.shutdown()
        return False

    # ---- camera set (config + discovered), main loop only
    def _entries_changed(self, _entries):
        # called from the MQTT / Ring threads (and after a settings reload)
        if self.loop is not None and not self._sync_pending:
            self._sync_pending = True
            GLib.idle_add(self.sync_cameras)

    def sync_cameras(self):
        self._sync_pending = False
        if self.stopping:
            return False
        entries = self.manager.registry.entries()
        old = self.by_id
        new = {}
        for e in entries:
            cfg = entry_cfg(e)
            cam = old.get(e.id)
            if cam is not None and (cam.kind != e.kind or cam.on_demand != e.on_demand):
                cam.log(logging.INFO, "source or on-demand setting changed (%s -> %s)", cam.kind, e.kind)
                cam.stop()
                cam = None
            if cam is None:
                cam = Camera(self, cfg)
                self._limits(cam)
                new[e.id] = cam
                if not cam.on_demand:
                    self._start(cam)
                else:
                    cam.log(logging.INFO, "%s camera '%s' ready (starts when a wall page shows it)",
                            e.kind, e.name)
                continue
            if cfg != cam.cfg:
                restart = (cam.kind == "rtsp" and any(cfg.get(k) != cam.cfg.get(k) for k in ("url", "codec")))
                if cfg["idle_stop"] != cam.cfg.get("idle_stop") and cam.ctl is not None:
                    cam.ctl.grace = cfg["idle_stop"]
                if cfg.get("url") != cam.cfg.get("url") and not restart and cam.pipeline is not None:
                    cam.log(logging.INFO, "stream address changed; used from the next start")
                cam.cfg = cfg
                if restart and (cam.pipeline is not None or cam.restart_timer):
                    cam.log(logging.INFO, "settings changed; restarting this camera (%s)", redact(cfg["url"]))
                    cam.stop()
                    cam.failures = 0
                    self._start(cam)
            self._limits(cam)
            new[e.id] = cam
        for cid, cam in old.items():
            if cid not in new:
                cam.log(logging.INFO, "camera removed; stopping")
                try:
                    cam.stop()
                except Exception:
                    log.exception("stop")
        self.by_id = new
        return False

    def _limits(self, cam):
        if cam.limiter is None:
            return
        r = self.cfg.get("ring") or {}
        o = (r.get("cameras") or {}).get(cam.id) or {}
        gap = o.get("wake_min_gap_seconds")
        mx = o.get("max_live_seconds_per_hour")
        cam.limiter.configure(r.get("wake_min_gap_seconds", 30) if gap is None else gap,
                              r.get("battery_max_live_seconds_per_hour", 900) if mx is None else mx)

    def _start(self, cam):
        try:
            cam.start()
        except Exception as e:
            cam.log(logging.ERROR, "start failed: %s", diag.redact_text(e))
            cam.schedule_restart(str(e) or "start failed")

    # ---- on-demand
    def _demand_now(self):
        self._demand_pending = False
        self._demand()
        return False

    def _demand(self):
        now = time.monotonic()
        strong, weak = demand.hinted(self.hints.peer_views(), now, HINT_LIVE, self.stale_before)
        for cam in self.cameras:
            ctl = cam.ctl
            if ctl is None:
                continue
            live_since = cam.healthy_since if cam.last_buffer else None
            lim = cam.limiter
            if (lim is not None and ctl.running and cam.on_demand and lim.max_per_hour
                    and lim.live_seconds(now) >= lim.max_per_hour):
                why = (f"battery protection: live for {int(lim.live_seconds(now) / 60)} min in the last hour "
                       f"(limit {int(lim.max_per_hour / 60)} min)")
                cam.log(logging.WARNING, "stopping: %s", why)
                cam.stop(idle=True)
                ctl.stopped()
                cam.set_error(why)
                cam.blocked_until = now + max(60.0, lim.check(now)[0])
                continue
            act = ctl.step(now, cam.id in strong, cam.id in weak, cam.consumer_count(), live_since)
            if act == demand.START:
                if cam.limiter is not None:
                    wait, why = cam.limiter.check(now)
                    if wait > 0:
                        if not cam.blocked_until or cam.blocked_until <= now:
                            cam.log(logging.WARNING, "%s; next wake in %d s", why, wait)
                            cam.set_error(why)
                        cam.blocked_until = now + wait
                        continue
                    cam.blocked_until = None
                cam.log(logging.INFO, "starting on demand (%s)", ctl.reason)
                ctl.started(now)
                cam.failures = 0
                self._start(cam)
            elif act == demand.STOP:
                cam.log(logging.INFO, "stopping: %s", ctl.reason)
                if "stale" in ctl.reason:
                    self.stale_before[cam.id] = now
                cam.stop(idle=True)
                ctl.stopped()

    # ---- timers
    def _tick(self):
        now = time.monotonic()
        self._ticks += 1
        for cam in self.cameras:
            try:
                cam.watchdog(now)
                if self._ticks % 2 == 0:
                    cam.collect()
            except Exception:
                log.exception("watchdog")
            try:
                self._still_tick(cam, now)
            except Exception:
                log.exception("stills")
        try:
            self._demand()
        except Exception:
            log.exception("on-demand")
        return True

    def _still_tick(self, cam, now):
        if cam.pipeline is None or not cam.last_buffer or cam.still_valve is None or now < cam.still_next:
            return
        conf = next((c for c in self.cfg.get("cameras") or [] if c["id"] == cam.id), {}) if cam.kind == "rtsp" else {}
        every = stills.rtsp_plan(conf, self.manager.stills_cfg, True)["sample"]
        if every <= 0:
            cam.still_next = now + 30
            return
        cam.still_next = now + every
        cam.still_sample()

    def _expire(self):
        for peer in self.hints.expire():
            log.debug("size hints for %s expired", peer)
        return True

    def shutdown(self, *_):
        if self.stopping:
            return False
        self.stopping = True
        log.info("stopping (%s)", "restart requested" if self.exit_code == EXIT_RESTART else "signal received")
        for cam in self.cameras:
            try:
                cam.stop()
            except Exception:
                log.exception("stop")
        self.manager.stop()
        self.loop.quit()
        return False

    def run(self) -> int:
        self.loop = GLib.MainLoop()
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, self.shutdown)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, self.shutdown)
        logbuffer.install(log)
        hs = HintServer(self.cfg["server"]["hint_port"], self.hints, self.on_hint, self.status,
                        api=Api(self.manager, control=self.control, actions=CameraActions(self),
                                logs=logbuffer.BUFFER))
        self.health.start()
        hs.start()
        log.info("size-hint listener and internal API on 127.0.0.1:%d", self.cfg["server"]["hint_port"])
        self.sync_cameras()
        if not self.by_id:
            log.info("no cameras yet: add them on the admin panel's Cameras page")
        self.manager.start()     # Ring sources: their cameras arrive through sync_cameras
        GLib.timeout_add_seconds(2, self._tick)
        GLib.timeout_add_seconds(30, self._expire)
        GLib.timeout_add_seconds(SETTINGS_POLL, self._poll_settings)
        self.loop.run()
        hs.stop()
        log.info("stopped")
        return self.exit_code


SETTINGS_POLL = 3


def describe_ring(cfg) -> str:
    r = cfg["ring"]
    parts = []
    if r["mqtt"]:
        parts.append(f"ring-mqtt discovery (topic '{r['mqtt_topic']}/')"
                     + (" [inactive: MQTT off]" if cfg.get("ring_mqtt_inactive") else ""))
    if r["direct"]:
        parts.append("direct Ring sign-in")
    if not parts:
        return "Ring: off"
    extra = f", prefer {r['prefer']}" if r["mqtt"] and r["direct"] else ""
    return "Ring: " + " + ".join(parts) + extra


def run_lite(cfg, data_dir, source, problems=(), why="hints-only mode") -> int:
    """No pipelines: size hints, the internal API, settings reload, Ring
    discovery/sign-in/snapshots. Used by --hints-only, and when the startup
    checks fail (so the admin UI keeps working and the settings can be fixed)."""
    hints = HintStore()
    mgr = Manager(cfg, data_dir)
    stop = threading.Event()
    state = {"code": 0}
    lock = threading.Lock()

    def apply(parts):
        with lock:
            new = with_parts(cfg, parts)
            mgr.apply(new)

    def request_exit():
        state["code"] = EXIT_RESTART
        threading.Timer(0.3, stop.set).start()

    extra = [{"path": "environment", "message": p} for p in problems]
    control = Control(source, apply, cfg["encoder"], request_exit=request_exit, extra_errors=extra)
    logbuffer.install(log)
    hs = HintServer(cfg["server"]["hint_port"], hints,
                    lambda p: log.debug("hint from %s: %s", p, hints.snapshot().get(p)),
                    api=Api(mgr, control=control, actions=LiteActions(cfg, why), logs=logbuffer.BUFFER))
    log.info("%s: API on 127.0.0.1:%d, no video pipelines", why, cfg["server"]["hint_port"])
    try:
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
    except ValueError:
        pass                    # not the main thread (tests)
    hs.start()
    mgr.start()
    n = 0
    while not stop.wait(1):
        n += 1
        if n % SETTINGS_POLL == 0:
            try:
                control.check()
            except Exception:
                log.exception("settings: check failed")
    hs.stop()
    mgr.stop()
    return state["code"]


def check_settings_file(path: str) -> int:
    try:
        with open(path, "rb") as f:
            raw = json.loads(f.read().decode("utf-8-sig"))
    except FileNotFoundError:
        log.error("settings file not found: %s", path)
        return 2
    except (OSError, ValueError, UnicodeDecodeError) as e:
        log.error("settings file %s: cannot read it: %s", path, type(e).__name__)
        return 2
    parts, errors = settings_mod.normalize(raw)
    for e in errors:
        (log.warning if e.get("level") == "warning" else log.error)(
            "settings: %s: %s", e["path"] or "(file)", e["message"])
    if settings_mod.fatal(errors):
        return 2
    log.info("settings %s: %d camera(s), MQTT %s, encoder %s (%s mode); %s", path, len(parts["cameras"]),
             "on" if parts["mqtt"] else "off", parts["encoder"]["element"], parts["encoder"]["mode"],
             describe_ring(parts))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="camwall streamer")
    ap.add_argument("--config", default=os.environ.get("CAMWALL_CONFIG", "/config/config.toml"))
    ap.add_argument("--data", default=os.environ.get("CAMWALL_DATA", "/data"),
                    help="writable folder: settings.json (from the admin UI), Ring sign-in, snapshots, ...")
    ap.add_argument("--settings", default=None,
                    help="settings file (default <data>/settings.json); with --check-config it is validated")
    ap.add_argument("--check-config", action="store_true", help="validate the config (and settings) and exit")
    ap.add_argument("--hints-only", action="store_true",
                    help="run only the size-hint listener and internal API (no GStreamer), for testing")
    ap.add_argument("--selftest", action="store_true",
                    help="check every GStreamer element, property, signal and typelib camwall needs, run a "
                         "hardware encode/decode and a WebRTC loopback, print PASS/WARN/FAIL and exit")
    ap.add_argument("--no-gpu", action="store_true", help="with --selftest: skip GPU checks (image build)")
    ap.add_argument("--no-e2e", action="store_true", help="with --selftest: skip the WebRTC loopback")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if (args.verbose or os.environ.get("CAMWALL_DEBUG")) else logging.INFO,
        format="%(asctime)s streamer %(levelname)s %(message)s", datefmt="%H:%M:%S", stream=sys.stdout)

    try:
        cfg = load_config(args.config)
    except ConfigError as e:
        log.error("config: %s", e)
        return 2
    if not os.path.exists(args.config):
        log.info("config: no config file at %s; using environment variables and defaults", args.config)
    settings_path = args.settings or os.path.join(args.data, "settings.json")
    if args.check_config:
        rc = 0
        for e in cfg["config_errors"]:
            if e.get("level") == "warning":
                log.warning("%s: %s", e["path"], e["message"])
            else:
                log.error("%s: %s", e["path"], e["message"])
                rc = 2
        if os.path.exists(settings_path) or args.settings:
            rc = max(rc, check_settings_file(settings_path))
        else:
            log.info("config %s: %d camera(s) in old-style tables, %s (no settings file at %s)", args.config,
                     len(cfg["cameras"]), describe_ring(cfg), settings_path)
        return rc

    fallback = {k: v for k, v in cfg.items() if k not in ("server", "config_errors")}
    source = settings_mod.SettingsSource(settings_path, fallback, cfg["config_errors"])
    cfg = with_parts(cfg, source.check(force=True))
    log.info("%d camera(s), encoder %s (%s mode); %s", len(cfg["cameras"]), cfg["encoder"]["element"],
             cfg["encoder"]["mode"], describe_ring(cfg))

    if args.selftest:
        import selftest
        return selftest.run(cfg, no_gpu=args.no_gpu, e2e=not args.no_e2e)

    if args.hints_only:
        return run_lite(cfg, args.data, source)

    try:
        import_gst(cfg["encoder"]["element"])
    except Exception as e:
        log.error("cannot load GStreamer Python bindings (PyGObject + Gst typelibs): %s", e)
        return run_lite(cfg, args.data, source, [f"GStreamer cannot be loaded: {e}"],
                        why="NO VIDEO (GStreamer missing)")
    log.info("GStreamer %s", Gst.version_string())
    problems = check_environment(cfg)
    if problems:
        for p in problems:
            log.error("STARTUP CHECK FAILED: %s", p)
        # Stay up without video, so the admin UI can still change the settings.
        return run_lite(cfg, args.data, source, problems, why="NO VIDEO (startup check failed)")
    force_encoder(cfg["encoder"]["element"])
    return App(cfg, args.data, source).run()


if __name__ == "__main__":
    sys.exit(main())
