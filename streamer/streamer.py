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
import tomllib
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import policy  # noqa: E402
import demand  # noqa: E402
from api import Api  # noqa: E402
from catalog import redact  # noqa: E402,F401  (re-exported; used below)
from manager import Manager  # noqa: E402
import probe as probe_mod  # noqa: E402
import settings as settings_mod  # noqa: E402

EXIT_RESTART = 75       # "please restart me" (settings that need a new process)

log = logging.getLogger("camwall")

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HINT_LIVE = 330.0       # wall pages re-post their size hints every 5 minutes
SESSION_MIN = 60.0      # an on-demand stream that ran this long and then ends was a session limit

DEFAULT_ENCODER = {"va": "vah264lpenc", "software": "x264enc"}


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

class ConfigError(Exception):
    pass


def load_config(path: str) -> dict:
    try:
        with open(path, "rb") as f:
            # utf-8-sig: Windows editors may save the file with a byte-order mark
            raw = tomllib.loads(f.read().decode("utf-8-sig"))
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path}: {e}")

    srv = raw.get("server", {})
    if not isinstance(srv, dict):
        raise ConfigError("[server] must be a table")
    server = {}
    for k, d in (("web_port", 8080), ("signalling_port", 8443), ("hint_port", 8445)):
        v = srv.get(k, d)
        if isinstance(v, bool) or not isinstance(v, int) or not (0 < v < 65536):
            raise ConfigError(f"[server] {k} must be a port number")
        server[k] = v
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
            "device_id": e.device_id}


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

    # ---- logging
    def log(self, level, msg, *args):
        log.log(level, f"[cam:{self.id}] " + msg, *args)

    def api_state(self) -> str:
        if self.pipeline is None:
            return "error" if self.restart_timer else "idle"
        return "live" if self.last_buffer else "starting"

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

        if self.kind == "ring":
            self.log(logging.INFO, "starting: requesting a live view from Ring")
            src = self._make_ring_webrtcbin(gen)
        else:
            what = "ring-mqtt RTSP" if self.kind == "ring-mqtt" else "url"
            self.log(logging.INFO, "starting, %s %s", what, redact(self.cfg["url"]))
            src = Gst.ElementFactory.make("rtspsrc", "src")
            src.set_property("location", self.cfg["url"])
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
        if self.kind == "ring":
            # Like ring-client-api (used by ring-mqtt): ask Ring for a key frame
            # every 4 s; the first one is what lets decoding start.
            GLib.timeout_add_seconds(4, self._rtc_request_keyframe, gen)

    # ---- Ring live view (direct): webrtcbin as the receiving peer
    #
    # Offer: recvonly audio (Opus) + recvonly video (H.264), trickle ICE.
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

    def _make_ring_webrtcbin(self, gen):
        wb = Gst.ElementFactory.make("webrtcbin", "ring")
        wb.set_property("bundle-policy", GstWebRTC.WebRTCBundlePolicy.MAX_BUNDLE)
        stun = self.app.cfg["ring"].get("stun_server")
        if stun:
            wb.set_property("stun-server", stun)
        wb.set_property("latency", self.app.cfg["encoder"]["rtsp_latency_ms"])
        recv = GstWebRTC.WebRTCRTPTransceiverDirection.RECVONLY
        wb.emit("add-transceiver", recv, Gst.Caps.from_string(self.RING_AUDIO_CAPS))
        wb.emit("add-transceiver", recv, Gst.Caps.from_string(self.RING_VIDEO_CAPS))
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
                GLib.idle_add(self._rtc_fail, gen, "webrtcbin could not create an offer")
                return
            wb.emit("set-local-description", offer, None)
            GLib.idle_add(self._rtc_send_offer, offer.sdp.as_text(), gen)
        except Exception as e:
            GLib.idle_add(self._rtc_fail, gen, f"creating the offer failed: {e}")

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
        if self.rtc_sid:
            self.app.manager.direct.webrtc_candidate(self.rtc_sid, cand, int(mline))
        else:
            self.rtc_pending.append((int(mline), cand))
        return False

    def _rtc_from_ring(self, kind, data, gen):
        if gen != self.gen or self.pipeline is None or self.rtc is None:
            return False
        if kind == "answer":
            _res, msg = GstSdp.SDPMessage.new()
            GstSdp.sdp_message_parse_buffer(bytes(data.encode()), msg)
            desc = GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.ANSWER, msg)
            self.rtc.emit("set-remote-description", desc, None)
            self.log(logging.INFO, "Ring answered; connecting")
        elif kind == "candidate":
            cand, mline = data
            if cand:
                self.rtc.emit("add-ice-candidate", int(mline), cand)
        elif kind == "closed":
            self._session_over(f"Ring closed the live view ({data})")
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
            GLib.idle_add(self._rtc_fail, gen, "WebRTC connection to Ring failed (ICE). Outgoing UDP "
                          "blocked? See README, Ring cameras")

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
        self.state = "idle" if idle else "stopped"

    def schedule_restart(self, reason: str, delay: float | None = None, failure: bool = True):
        if self.restart_timer or self.app.stopping:
            return
        if failure:
            self.failures += 1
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
        self.restart_timer = GLib.timeout_add_seconds(delay, self._restart_cb)

    def _restart_cb(self):
        self.restart_timer = None
        try:
            self.start()
        except Exception as e:
            self.log(logging.ERROR, "start failed: %s", e)
            self.schedule_restart("start failed")
        return False

    def watchdog(self, now: float):
        if self.pipeline is None or self.restart_timer:
            return
        stall = self.app.cfg["encoder"]["stall_seconds"]
        if self.last_buffer == 0.0:
            first = max(45.0 if self.kind != "rtsp" else 30.0, stall * 3)
            if now - self.started_at > first:
                if self.kind == "ring-mqtt":
                    why = ("ring-mqtt's RTSP server unreachable, wrong address/credentials, or Ring did "
                           "not start the stream")
                elif self.kind == "ring":
                    why = "Ring did not deliver video (see the Ring lines above)"
                else:
                    why = "camera offline, wrong URL/credentials, or decoder problem"
                self.schedule_restart(f"no video within {int(now - self.started_at)} s ({why})")
            return
        if now - self.last_buffer > stall:
            if self.on_demand:
                self._session_over(f"stream stopped: no frames for {int(now - self.last_buffer)} s")
            else:
                self.schedule_restart(f"stalled: no frames for {int(now - self.last_buffer)} s")
            return
        if self.healthy_since and now - self.healthy_since > 60 and self.failures:
            self.failures = 0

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
        self._link_decoder(pad, codec)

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
            mem = "video/x-raw(memory:VAMemory)" if self.app.cfg["encoder"]["va_memory"] else "video/x-raw"
            cf.set_property("caps", Gst.Caps.from_string(mem))
            els.append(cf)
        p = self.pipeline
        if p is None:
            return
        if from_ring:
            depay = els[0]
            for prop in ("request-keyframe", "wait-for-keyframe"):
                if depay.find_property(prop) is not None:
                    depay.set_property(prop, True)
            self.rtc_depay = depay
        for el in els:
            p.add(el)
        for a, b in zip(els, els[1:] + [p.get_by_name("in")]):
            if not a.link(b):
                # e.g. the VA decoder cannot output VAMemory: say so instead of
                # waiting for the no-video watchdog
                self.log(logging.ERROR, "cannot link %s to %s (try GPU memory hand-over off in "
                         "Settings > Video quality)", a.get_factory().get_name(), b.get_factory().get_name())
        for el in els:
            el.sync_state_with_parent()
        res = pad.link(els[0].get_static_pad("sink"))
        self.log(logging.INFO, "%s stream is %s, decoding with %s (link %s)",
                 "Ring" if from_ring else "camera", codec.upper(), names[2], res.value_nick)

    def _probe(self, pad, info):
        if info.type & Gst.PadProbeType.BUFFER:
            now = time.monotonic()
            if self.last_buffer == 0.0:
                self.healthy_since = now
                self.state = "streaming"
                self.log(logging.INFO, "receiving video")
            self.last_buffer = now
        else:
            ev = info.get_event()
            if ev is not None and ev.type == Gst.EventType.CAPS:
                self._on_caps(ev.parse_caps())
        return Gst.PadProbeReturn.OK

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
            try:
                self.app.manager.info.update(self.id, w, h, float(fps) if fps else self.cfg.get("fps"),
                                             source="stream")
            except Exception:
                log.exception("saving camera size")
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
            self.log(logging.ERROR, "error from %s: %s", src, err.message)
            self.log(logging.DEBUG, "debug: %s", dbg)
            if "Signalling" in err.message or "signalling" in (dbg or ""):
                self.log(logging.ERROR, "cannot reach the signalling server at ws://127.0.0.1:%d",
                         self.app.cfg["server"]["signalling_port"])
            if self.on_demand and src == "src":
                self._session_over(f"error from {src}")
            else:
                self.schedule_restart(f"error from {src}")
        elif t == Gst.MessageType.EOS:
            if self.on_demand:
                self._session_over("the stream ended (EOS)")
            else:
                self.schedule_restart("camera ended the stream (EOS)")
        elif t == Gst.MessageType.WARNING:
            w, _ = msg.parse_warning()
            self.log(logging.WARNING, "warning from %s: %s", src, w.message)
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
        self.by_id: dict[str, Camera] = {}      # replaced, never mutated (read from other threads)
        self.manager = Manager(cfg, data_dir, on_change=self._entries_changed)
        self.manager.state_fn = self.cam_state
        self.source = source or settings_mod.SettingsSource(None, {k: v for k, v in cfg.items() if k != "server"})
        self.control = Control(self.source, self.apply_settings, cfg["encoder"],
                               post=lambda fn: GLib.idle_add(fn), request_exit=self.request_restart)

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

    def _start(self, cam):
        try:
            cam.start()
        except Exception as e:
            cam.log(logging.ERROR, "start failed: %s", e)
            cam.schedule_restart("start failed")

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
            act = ctl.step(now, cam.id in strong, cam.id in weak, cam.consumer_count(), live_since)
            if act == demand.START:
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
        for cam in self.cameras:
            try:
                cam.watchdog(now)
            except Exception:
                log.exception("watchdog")
        try:
            self._demand()
        except Exception:
            log.exception("on-demand")
        return True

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
        hs = HintServer(self.cfg["server"]["hint_port"], self.hints, self.on_hint, self.status,
                        api=Api(self.manager, control=self.control))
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
    hs = HintServer(cfg["server"]["hint_port"], hints,
                    lambda p: log.debug("hint from %s: %s", p, hints.snapshot().get(p)),
                    api=Api(mgr, control=control))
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
