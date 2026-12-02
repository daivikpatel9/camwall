"""streamer.py --selftest: check, inside the container, everything the video
path depends on and print a PASS / WARN / FAIL list.

    docker compose exec camwall python3 /app/streamer/streamer.py --selftest

Static checks (always): Python modules and GObject typelibs, every GStreamer
element, property, enum nick and signal signature streamer.py uses, the H.264
encoder webrtcsink will pick, and the real webrtcsink signal handlers of
streamer.Camera called through GObject (define-encoder-bitrates,
configure-mitigation-caps), which is where Python <-> Rust marshalling would
break.

Live checks (skipped with --no-gpu, as in the image build): the GPU device,
a hardware encode + decode round trip with the exact encoder settings
webrtcsink applies, and a WebRTC loopback: webrtcsink (with camwall's
handlers) -> a private gst-webrtc-signalling-server -> webrtcsrc, which proves
negotiation, ICE, the per-viewer encoder, congestion control and decoding.
The software chain (x264enc + avdec_h264) is round-tripped in every mode.

Exit code 0 = no FAIL. Never prints secrets (it does not read camera URLs).
"""

from __future__ import annotations

import glob
import importlib
import inspect
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from fractions import Fraction

PASS, WARN, FAIL, SKIP = "PASS", "WARN", "FAIL", "SKIP"


class Report:
    def __init__(self, essential_only: bool = False):
        self.rows: list[tuple[str, str, str]] = []
        self.essential_only = essential_only
        self.essential_failed = False

    def add(self, status, name, detail="", essential=False):
        """essential: a missing package (not a check that could itself be
        wrong); with essential_only (image build) only these fail the run."""
        self.rows.append((status, name, detail))
        if status == FAIL and essential:
            self.essential_failed = True
        print(f"{status:4}  {name}" + (f": {detail}" if detail else ""), flush=True)

    def check(self, name, fn, fix="", warn_only=False):
        """fn() -> detail string (pass) or raises (fail/warn). Returns success."""
        try:
            detail = fn()
            self.add(PASS, name, detail or "")
            return True
        except Exception as e:      # noqa: BLE001 - every failure is reported, none is fatal
            msg = f"{type(e).__name__}: {e}" if not isinstance(e, AssertionError) else str(e)
            self.add(WARN if warn_only else FAIL, name, msg + (f"  -> {fix}" if fix else ""))
            return False

    def summary(self) -> int:
        n = {s: sum(1 for r in self.rows if r[0] == s) for s in (PASS, WARN, FAIL, SKIP)}
        print(f"\nselftest: {n[PASS]} passed, {n[WARN]} warnings, {n[FAIL]} failed, {n[SKIP]} skipped", flush=True)
        if n[FAIL]:
            print("FAILED checks:", flush=True)
            for s, name, d in self.rows:
                if s == FAIL:
                    print(f"  - {name}: {d}", flush=True)
        if self.essential_only:
            if n[FAIL] and not self.essential_failed:
                print("(image build: only missing packages fail the build; run the full selftest in the "
                      "container to see whether the other failures are real)", flush=True)
            return 1 if self.essential_failed else 0
        return 1 if n[FAIL] else 0


# element -> package that provides it (Alpine names), for the fix hint
ELEMENTS = {
    "webrtcsink": "gst-plugins-rs-rswebrtc", "webrtcsrc": "gst-plugins-rs-rswebrtc",
    "rtpgccbwe": "gst-plugins-rs-rsrtp",
    "webrtcbin": "gst-plugins-bad (built with libnice >= 0.1.23 on GStreamer 1.28)",
    "dtlssrtpenc": "gst-plugins-bad", "dtlssrtpdec": "gst-plugins-bad",
    "srtpenc": "gst-plugins-bad", "srtpdec": "gst-plugins-bad", "sctpenc": "gst-plugins-bad",
    "nicesrc": "libnice-gstreamer", "nicesink": "libnice-gstreamer",
    "rtpbin": "gst-plugins-good", "rtspsrc": "gst-plugins-good", "rtph264depay": "gst-plugins-good",
    "rtph265depay": "gst-plugins-good", "rtph264pay": "gst-plugins-good", "rtpopusdepay": "gst-plugins-good",
    "rtpulpfecenc": "gst-plugins-good", "rtprtxsend": "gst-plugins-good", "rtpredenc": "gst-plugins-good",
    "h264parse": "gst-plugins-bad", "h265parse": "gst-plugins-bad",
    "queue": "gstreamer", "capsfilter": "gstreamer", "fakesink": "gstreamer",
    "appsrc": "gst-plugins-base", "appsink": "gst-plugins-base", "videoconvert": "gst-plugins-base",
    "videoscale": "gst-plugins-base", "videorate": "gst-plugins-base", "videotestsrc": "gst-plugins-base",
    "x264enc": "gst-plugins-ugly", "avdec_h264": "gst-libav", "avdec_h265": "gst-libav",
}


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _type_name(t) -> str:
    try:
        return t.name or "?"
    except Exception:       # noqa: BLE001
        return "?"


def run(cfg: dict, no_gpu: bool = False, e2e: bool = True) -> int:
    import streamer as S            # noqa: PLC0415 (lazy: streamer imports this module lazily too)

    rep = Report(essential_only=no_gpu)
    enc = cfg["encoder"]
    va = enc["mode"] == "va" and not no_gpu
    element = enc["element"]
    print(f"camwall selftest: encoder mode {enc['mode']}, element {element}"
          + (" (no GPU: hardware checks skipped)" if no_gpu else ""), flush=True)
    if os.geteuid() == 0 if hasattr(os, "geteuid") else False:
        # don't leave a root-owned registry cache behind for user 'camwall'
        os.environ.setdefault("GST_REGISTRY", "/tmp/camwall-selftest-registry.bin")

    # ---- Python side
    rep.add(PASS, "python", sys.version.split()[0])
    rep.check("PyGObject", lambda: importlib.import_module("gi").__version__,
              "install py3-gobject3")
    rep.check("paho-mqtt", lambda: importlib.import_module("paho.mqtt").__version__,
              "install py3-paho-mqtt (Home Assistant link and ring-mqtt discovery)", warn_only=True)
    _check_ring_doorbell(rep)

    try:
        S.import_gst(element)
    except Exception as e:      # noqa: BLE001
        rep.add(FAIL, "GStreamer Python bindings", f"{e}  -> py3-gobject3, gstreamer, gst-plugins-base",
                essential=True)
        return rep.summary()
    Gst, GLib = S.Gst, S.GLib
    from gi.repository import GObject, GstVideo  # noqa: PLC0415
    rep.add(PASS, "GStreamer", Gst.version_string())
    if not shutil.which("gst-webrtc-signalling-server"):
        rep.add(FAIL, "gst-webrtc-signalling-server", "not found  -> install gst-plugins-rs-tools", essential=True)
    rep.check("typelib GstWebRTC + GstSdp", lambda: _need(S.GstWebRTC is not None and S.GstSdp is not None,
                                                          "not importable"),
              "gst-plugins-bad (GstWebRTC-1.0.typelib) and gst-plugins-base (GstSdp-1.0.typelib); "
              "only Ring live view (direct) needs them", warn_only=True)

    # ---- elements
    missing = set()
    for name, pkg in ELEMENTS.items():
        if Gst.ElementFactory.find(name) is None:
            missing.add(name)
            optional = name in ("avdec_h265", "rtpopusdepay", "sctpenc", "x264enc", "avdec_h264", "webrtcsrc")
            if name in ("x264enc", "avdec_h264") and enc["mode"] == "software":
                optional = False
            rep.add(WARN if optional else FAIL, f"element {name}", f"missing  -> install {pkg}", essential=True)
    if not missing:
        rep.add(PASS, "elements", f"all {len(ELEMENTS)} present")
    if "webrtcsink" in missing or "webrtcbin" in missing:
        rep.add(FAIL, "webrtc", "webrtcsink/webrtcbin missing: no video can be served at all", essential=True)

    def make(name):
        el = Gst.ElementFactory.make(name, None)
        if el is None:
            raise RuntimeError(f"cannot create {name}")
        return el

    def prop(el, name, type_name=None):
        ps = el.find_property(name)
        _need(ps is not None, f"{_what(el)} has no property '{name}'")
        if type_name:
            got = _type_name(ps.value_type)
            _need(got == type_name, f"{name} is {got}, expected {type_name}")
        return ps

    def nick(el, name, value):
        prop(el, name)
        Gst.util_set_object_arg(el, name, value)
        got = el.get_property(name)
        nicks = getattr(got, "value_nicks", None) or [getattr(got, "value_nick", str(got))]
        _need(value in nicks, f"{name}={value!r} not accepted (now {nicks})")

    def signal(el, name, params, ret=None):
        sid = GObject.signal_lookup(name, el.__gtype__)
        _need(sid, f"{_what(el)} has no signal '{name}'")
        params_t, ret_t = _signal_types(GObject, sid)
        got = [_type_name(t) for t in params_t]
        _need(len(got) == len(params), f"{name}: {len(got)} parameters {got}, expected {params}")
        for g, w in zip(got, params):
            _need(g == "?" or w is None or g == w, f"{name}: parameters {got}, expected {params}")
        if ret is not None:
            r = _type_name(ret_t)
            _need(r == "?" or r == ret, f"{name} returns {r}, expected {ret}")
        return f"({', '.join(got)})" + (f" -> {_type_name(ret_t)}" if ret else "")

    # ---- the encoder webrtcsink will pick (must run before the first webrtcsink exists)
    if Gst.ElementFactory.find(element) is not None:
        S.force_encoder(element)
        rep.check("H.264 encoder webrtcsink will use", lambda: _encoder_choice(Gst, element),
                  f"webrtcsink picks the highest-ranked H.264 encoder; expected {element}")
    elif not (enc["mode"] == "va" and no_gpu):
        rep.add(FAIL, f"encoder {element}", "not available  -> " + (
            "check the GPU (vainfo) and LIBVA_DRIVER_NAME, or set Encoder = Software in Settings > Video quality"
            if enc["mode"] == "va" else "install gst-plugins-ugly"))

    # ---- webrtcsink as streamer.py configures it
    if "webrtcsink" not in missing:
        ws = make("webrtcsink")
        rep.check("webrtcsink properties", lambda: (
            prop(ws, "video-caps", "GstCaps"), prop(ws, "stun-server", "gchararray"),
            prop(ws, "min-bitrate", "guint"), prop(ws, "start-bitrate", "guint"),
            prop(ws, "max-bitrate", "guint"), prop(ws, "meta", "GstStructure"),
            nick(ws, "congestion-control", "gcc"),
            prop(ws.get_property("signaller"), "uri", "gchararray"),
            _need(ws.get_pad_template("video_%u") is not None, "no video_%u pad template"),
            _need("memory:VAMemory" in ws.get_pad_template("video_%u").get_caps().to_string(),
                  "video_%u does not accept VAMemory"))[-1] and "ok")
        for name, params, ret in (
                ("consumer-added", ["gchararray", "GstElement"], None),
                ("consumer-removed", ["gchararray", "GstElement"], None),
                ("consumer-pipeline-created", ["gchararray", "GstPipeline"], None),
                ("encoder-setup", ["gchararray", "gchararray", "GstElement"], "gboolean"),
                ("define-encoder-bitrates", ["gchararray", "gint", "GstStructure"], "GstStructure"),
                ("configure-mitigation-caps", ["gchararray", "GstVideoInfo", "gint", None], "GstCaps")):
            rep.check(f"webrtcsink signal {name}", lambda n=name, p=params, r=ret: signal(ws, n, p, r))
        _check_handlers(rep, S, Gst, GstVideo, ws, cfg)
        ws.set_state(Gst.State.NULL)

    # ---- other elements streamer.py / ringdirect.py configure
    if "rtspsrc" not in missing:
        src = make("rtspsrc")
        rep.check("rtspsrc", lambda: (prop(src, "location", "gchararray"), prop(src, "latency", "guint"),
                                      prop(src, "tcp-timeout", "guint64"), nick(src, "protocols", "tcp"),
                                      signal(src, "select-stream", ["guint", "GstCaps"], "gboolean"))[-1])
    rep.check("queue leaky=downstream", lambda: nick(make("queue"), "leaky", "downstream"))
    if "rtpgccbwe" not in missing:
        rep.check("rtpgccbwe max-bitrate", lambda: prop(make("rtpgccbwe"), "max-bitrate", "guint") and "ok")
    if "rtph264depay" not in missing:
        d = make("rtph264depay")
        rep.check("rtph264depay request-keyframe / wait-for-keyframe",
                  lambda: (prop(d, "request-keyframe", "gboolean"), prop(d, "wait-for-keyframe", "gboolean"))
                  and "ok", "only matters for Ring live view (direct)", warn_only=True)
    if "webrtcbin" not in missing:
        wb = make("webrtcbin")
        rep.check("webrtcbin (Ring live view)", lambda: (
            nick(wb, "bundle-policy", "max-bundle"), prop(wb, "stun-server", "gchararray"),
            prop(wb, "latency", "guint"), prop(wb, "ice-connection-state"),
            signal(wb, "create-offer", [None, None]), signal(wb, "add-transceiver", [None, "GstCaps"]),
            signal(wb, "set-local-description", [None, None]), signal(wb, "set-remote-description", [None, None]),
            signal(wb, "add-ice-candidate", ["guint", "gchararray"]),
            signal(wb, "on-ice-candidate", ["guint", "gchararray"]),
            signal(wb, "on-negotiation-needed", []))[-1] and "ok", warn_only=True)
        if S.GstSdp is not None and S.GstWebRTC is not None:
            rep.check("SDP parsing (GstSdp / GstWebRTC)", lambda: _sdp_roundtrip(S), warn_only=True)

    # ---- GPU
    if va:
        _check_gpu(rep, Gst, element)
    else:
        rep.add(SKIP, "GPU / VA-API", "--no-gpu" if no_gpu else "encoder mode is software")

    # ---- encode + decode round trips
    rep.check("software encode/decode (x264enc -> avdec_h264)", lambda: _roundtrip(Gst, (
        "videotestsrc num-buffers=40 ! video/x-raw,width=640,height=360,framerate=20/1 ! "
        "x264enc bitrate=1000 key-int-max=2560 tune=zerolatency speed-preset=ultrafast threads=4 b-adapt=false "
        "! video/x-h264,profile=constrained-baseline ! h264parse ! avdec_h264 ! fakesink")),
        "gst-plugins-ugly + gst-libav", warn_only=enc["mode"] == "va")
    if va and Gst.ElementFactory.find(element) is not None:
        mem = "video/x-raw(memory:VAMemory)" if enc["va_memory"] else "video/x-raw"
        rep.check(f"hardware encode/decode ({element} -> vah264dec), webrtcsink's settings", lambda: _roundtrip(Gst, (
            "videotestsrc num-buffers=60 ! video/x-raw,format=NV12,width=1920,height=1080,framerate=20/1 ! "
            f"vapostproc ! {mem} ! {element} bitrate=2000 key-int-max=256 rate-control=cbr ! "
            "video/x-h264,profile=constrained-baseline ! h264parse ! vah264dec ! "
            "vapostproc ! video/x-raw(memory:VAMemory),width=640,height=360 ! fakesink")),
            f"try Settings > Video quality > Encoder element 'vah264enc', or Encoder = Software")
        if Gst.ElementFactory.find("vah265dec") is not None and Gst.ElementFactory.find("vah265lpenc") is not None:
            rep.check("hardware H.265 decode (vah265lpenc -> vah265dec)", lambda: _roundtrip(Gst, (
                "videotestsrc num-buffers=30 ! video/x-raw,format=NV12,width=1280,height=720,framerate=20/1 ! "
                "vapostproc ! vah265lpenc ! h265parse ! vah265dec ! fakesink")), warn_only=True)

    # ---- WebRTC loopback through camwall's own handlers
    if not e2e or no_gpu:
        rep.add(SKIP, "WebRTC loopback", "--no-e2e" if not e2e else "--no-gpu (image build)")
    elif missing & {"webrtcsink", "webrtcsrc", "webrtcbin", "nicesrc"}:
        rep.add(SKIP, "WebRTC loopback", "elements missing (see above)")
    else:
        _loopback(rep, S, Gst, GLib, cfg, va)

    return rep.summary()


def _what(obj) -> str:
    f = getattr(obj, "get_factory", lambda: None)()
    return f.get_name() if f is not None else type(obj).__name__


def _signal_types(GObject, sid):
    """(param GTypes, return GType); PyGObject returns a SignalQuery struct or,
    in older versions, a plain tuple."""
    q = GObject.signal_query(sid)
    if isinstance(q, tuple):
        return list(q[5]), q[4]
    return list(q.param_types), q.return_type


def _need(cond, msg):
    if not cond:
        raise AssertionError(msg)
    return True


def _check_ring_doorbell(rep):
    def f():
        rd = importlib.import_module("ring_doorbell")
        for n in ("Auth", "Ring", "Requires2FAError", "AuthenticationError"):
            _need(hasattr(rd, n), f"ring_doorbell.{n} missing")
        sig = inspect.signature(rd.Auth.__init__)
        _need({"token", "token_updater", "hardware_id"} <= set(sig.parameters), f"Auth{sig}")
        cls = getattr(rd, "RingDoorBell", None) or getattr(importlib.import_module("ring_doorbell.doorbot"),
                                                           "RingDoorBell")
        for m in ("generate_async_webrtc_stream", "on_webrtc_candidate", "close_webrtc_stream",
                  "async_get_snapshot"):
            _need(hasattr(cls, m), f"RingDoorBell.{m} missing")
        _need("keep_alive_timeout" in inspect.signature(cls.generate_async_webrtc_stream).parameters,
              "generate_async_webrtc_stream has no keep_alive_timeout")
        return getattr(rd, "__version__", "?")
    rep.check("ring_doorbell (direct Ring sign-in)", f, "rebuild the image (pip install -r requirements-ring.txt)",
              warn_only=True)


def _encoder_choice(Gst, want):
    """Replicates webrtcsink's choice (utils.rs Codec::new): the first ENCODER
    factory of rank >= MARGINAL, highest rank first, whose src template
    intersects video/x-h264."""
    h264 = Gst.Caps.from_string("video/x-h264")
    for f in Gst.ElementFactory.list_get_elements(Gst.ELEMENT_FACTORY_TYPE_ENCODER, Gst.Rank.MARGINAL):
        for t in f.get_static_pad_templates():
            if t.direction != Gst.PadDirection.SRC:
                continue
            caps = t.get_caps()
            if not caps.is_any() and h264.can_intersect(caps):
                name = f.get_name()
                _need(name == want, f"webrtcsink would pick {name} (rank {f.get_rank()}), not {want}")
                cb = Gst.Caps.from_string("video/x-h264, profile=(string)constrained-baseline")
                _need(cb.can_intersect(caps), f"{name} cannot produce H.264 constrained-baseline, the profile "
                                              "webrtcsink asks for")
                return f"{name} (rank {f.get_rank()}), constrained-baseline supported"
    raise AssertionError("no H.264 encoder found at all")


class _FakeInfo:
    def update(self, *a, **k):
        return False


class _FakeManager:
    info = _FakeInfo()
    direct = None


def _fake_camera(S, cfg):
    """A real streamer.Camera on a minimal App, so the real handlers run."""
    class App:
        levels = S.App.levels

        def __init__(self):
            self.cfg = {"server": {"signalling_port": 0}, "encoder": cfg["encoder"], "ring": cfg["ring"]}
            self.hints = S.HintStore()
            self._levels_cache, self._levels_lock = {}, threading.Lock()
            self.stopping = False
            self.manager = _FakeManager()
    cam = S.Camera(App(), {"id": "selftest", "name": "selftest", "kind": "rtsp", "on_demand": False, "url": "",
                           "codec": "auto", "max_bitrate": None, "fps": None, "idle_stop": 20.0,
                           "device_id": None})
    return cam


def _check_handlers(rep, S, Gst, GstVideo, ws, cfg):
    """Emit the two value-returning signals through GObject into the real
    Camera handlers (the same marshalling path as when Rust emits them)."""
    cam = _fake_camera(S, cfg)
    cam.src = (1920, 1080, Fraction(20))

    def bitrates():
        h = ws.connect("define-encoder-bitrates", cam._on_define_bitrates)
        try:
            st = Gst.Structure.new_from_string("webrtcsink/encoder-bitrates, video_0=(int)3000000")
            out = ws.emit("define-encoder-bitrates", "selftest-peer", 3000000, st)
            _need(out is not None, "handler returned nothing")
            ok, v = out.get_int("video_0")
            _need(ok and 0 < v <= 3000000, f"unexpected result {out.to_string()}")
            return f"3.0 Mbit/s offered -> {v / 1e6:.2f} Mbit/s"
        finally:
            ws.disconnect(h)
    rep.check("Camera._on_define_bitrates via GObject", bitrates)

    def mitigation():
        h = ws.connect("configure-mitigation-caps", cam._on_mitigation_caps)
        try:
            vi = GstVideo.VideoInfo.new()
            vi.set_format(GstVideo.VideoFormat.NV12, 1920, 1080)
            modes = ws.get_property("enable-mitigation-modes")    # a value of the plugin's own flags type
            out = ws.emit("configure-mitigation-caps", "video_0", vi, 300000, modes)
            _need(out is not None and out.get_size() == 1, f"unexpected caps {out}")
            s = out.get_structure(0)
            ok_h, hgt = s.get_int("height")
            _need(ok_h and 0 < hgt < 1080, f"300 kbit/s should scale down, got {out.to_string()}")
            return out.to_string()
        finally:
            ws.disconnect(h)
    if cfg["encoder"]["smooth_mitigation"]:
        rep.check("Camera._on_mitigation_caps via GObject", mitigation,
                  "set Smooth resolution steps off in Settings > Video quality to use webrtcsink's own steps")


def _sdp_roundtrip(S):
    sdp = ("v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\ns=-\r\nt=0 0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n"
           "c=IN IP4 0.0.0.0\r\na=rtpmap:96 H264/90000\r\na=sendonly\r\na=mid:0\r\n")
    _res, msg = S.GstSdp.SDPMessage.new()
    S.GstSdp.sdp_message_parse_buffer(sdp.encode(), msg)
    d = S.GstWebRTC.WebRTCSessionDescription.new(S.GstWebRTC.WebRTCSDPType.ANSWER, msg)
    _need(d.sdp.medias_len() == 1, "parsed SDP has no media")
    return "ok"


def _check_gpu(rep, Gst, element):
    nodes = sorted(glob.glob("/dev/dri/renderD*"))
    if not nodes:
        rep.add(FAIL, "GPU device", "no /dev/dri/renderD* in the container  -> docker-compose.yml: devices: "
                                    "- /dev/dri:/dev/dri (or Encoder = Software)")
        return
    usable = [n for n in nodes if os.access(n, os.R_OK | os.W_OK)]
    if usable:
        rep.add(PASS, "GPU device", ", ".join(usable))
    else:
        st = os.stat(nodes[0])
        rep.add(FAIL, "GPU device", f"{nodes[0]} not accessible (uid {os.getuid()}, groups {os.getgroups()}, "
                                    f"device gid {st.st_gid}); run the selftest as root (docker compose exec)")
    if shutil.which("vainfo"):
        try:
            out = subprocess.run(["vainfo", "--display", "drm", "--device", (usable or nodes)[0]],
                                 capture_output=True, text=True, timeout=15)
            text = out.stdout + out.stderr
            drv = next((ln.split(":", 1)[1].strip() for ln in text.splitlines() if "Driver version" in ln), None)
            lp = "VAProfileH264ConstrainedBaseline: VAEntrypointEncSliceLP" in text
            if drv:
                rep.add(PASS if lp or "lp" not in element else WARN, "vainfo",
                        drv + ("" if lp else "; no H.264 low-power (EncSliceLP) entry point listed"))
            else:
                rep.add(WARN, "vainfo", (text.strip().splitlines() or ["no output"])[-1])
        except Exception as e:      # noqa: BLE001
            rep.add(WARN, "vainfo", str(e))
    for name in ("vah264dec", "vapostproc", element):
        if Gst.ElementFactory.find(name) is None:
            rep.add(FAIL, f"element {name}", "missing: the VA plugin found no usable GPU  -> check vainfo, "
                                            "intel-media-driver, LIBVA_DRIVER_NAME=iHD")
    if Gst.ElementFactory.find("vah265dec") is None:
        rep.add(WARN, "element vah265dec", "missing: H.265 cameras will not work in hardware mode")
    if Gst.ElementFactory.find(element) is not None:
        e = Gst.ElementFactory.make(element, None)

        def props():
            for p, t in (("bitrate", "guint"), ("key-int-max", "guint")):
                ps = e.find_property(p)
                _need(ps is not None and _type_name(ps.value_type) == t,
                      f"{p} missing or not {t}: webrtcsink would abort when configuring the encoder")
            _need(e.find_property("rate-control") is not None, "no rate-control property")
            Gst.util_set_object_arg(e, "rate-control", "cbr")
            got = e.get_property("rate-control")
            _need(getattr(got, "value_nick", "") == "cbr", f"rate-control 'cbr' not supported (now {got}); "
                                                         "webrtcsink would abort when configuring the encoder")
            return "bitrate, key-int-max, rate-control=cbr ok"
        rep.check(f"{element} properties webrtcsink sets", props,
                  "use Encoder = Software, or another element (vah264enc)")


def _roundtrip(Gst, desc, timeout=30.0):
    p = Gst.parse_launch(desc)
    try:
        if p.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError("pipeline did not start")
        msg = p.get_bus().timed_pop_filtered(int(timeout * Gst.SECOND),
                                             Gst.MessageType.EOS | Gst.MessageType.ERROR)
        if msg is None:
            raise RuntimeError(f"no result within {timeout:g} s")
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            raise RuntimeError(f"{msg.src.get_name() if msg.src else '?'}: {err.message} ({(dbg or '')[:300]})")
        return "ok"
    finally:
        p.set_state(Gst.State.NULL)


def _loopback(rep, S, Gst, GLib, cfg, va):
    binary = shutil.which("gst-webrtc-signalling-server")
    if not binary:
        rep.add(FAIL, "WebRTC loopback", "gst-webrtc-signalling-server not found  -> install gst-plugins-rs-tools")
        return
    port = _free_port()
    proc = subprocess.Popen([binary, "--host", "127.0.0.1", "--port", str(port)],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=dict(os.environ, WEBRTCSINK_SIGNALLING_SERVER_LOG="error"))
    prod = cons = None
    seen = {"frames": 0, "errors": []}
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            rep.add(FAIL, "signalling server", f"did not listen on 127.0.0.1:{port}")
            return
        rep.add(PASS, "signalling server", f"{binary} answers")

        enc = cfg["encoder"]
        cam = _fake_camera(S, cfg)
        cam.app.cfg["server"]["signalling_port"] = port
        mem = ""
        if va:
            mem = "vapostproc ! " + ("video/x-raw(memory:VAMemory) ! " if enc["va_memory"] else "video/x-raw ! ")
        prod = Gst.parse_launch("videotestsrc is-live=true pattern=ball ! "
                                "video/x-raw,format=NV12,width=1280,height=720,framerate=20/1 ! "
                                f"{mem}queue name=in max-size-buffers=3 leaky=downstream")
        sink = cam._make_webrtcsink()                    # camwall's configuration and handlers
        sink.set_property("meta", Gst.Structure.new_from_string('meta, camera=(string)"__selftest"'))
        prod.add(sink)
        q = prod.get_by_name("in")
        q.get_static_pad("src").link(sink.request_pad_simple("video_%u"))
        q.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER | Gst.PadProbeType.EVENT_DOWNSTREAM,
                                           cam._probe)
        cam.pipeline = prod

        cons = Gst.Pipeline.new("selftest-viewer")
        src = Gst.ElementFactory.make("webrtcsrc", None)
        src.set_property("stun-server", None)
        src.get_property("signaller").set_property("uri", f"ws://127.0.0.1:{port}")
        cons.add(src)

        def count(_pad, info):
            seen["frames"] += 1
            return Gst.PadProbeReturn.OK

        def pad_added(_el, pad):
            fs = Gst.ElementFactory.make("fakesink", None)
            fs.set_property("sync", False)
            fs.set_property("async", False)
            cons.add(fs)
            fs.sync_state_with_parent()
            pad.link(fs.get_static_pad("sink"))
            fs.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, count)
        src.connect("pad-added", pad_added)

        _need(prod.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE, "producer did not start")
        ctx = GLib.MainContext.default()
        # webrtcsink registers as a producer once its codec discovery is done;
        # its peer id then appears as the signaller's client-id.
        pid, deadline = None, time.monotonic() + 20
        while pid is None and time.monotonic() < deadline:
            while ctx.iteration(False):
                pass
            m = prod.get_bus().timed_pop_filtered(100 * Gst.MSECOND, Gst.MessageType.ERROR)
            if m is not None:
                err, dbg = m.parse_error()
                raise RuntimeError(f"producer: {m.src.get_name() if m.src else '?'}: {err.message} "
                                   f"({(dbg or '')[:300]})")
            pid = sink.get_property("signaller").get_property("client-id")
        _need(pid, "webrtcsink did not register with the signalling server within 20 s (codec discovery "
                   "failed? run with GST_DEBUG=webrtcsink:5)")
        rep.add(PASS, "webrtcsink codec discovery + registration", f"producer {pid[:8]}...")
        time.sleep(0.5)
        src.get_property("signaller").set_property("producer-peer-id", pid)
        _need(cons.set_state(Gst.State.PLAYING) != Gst.StateChangeReturn.FAILURE, "viewer did not start")
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline and seen["frames"] < 60 and not seen["errors"]:
            while ctx.iteration(False):
                pass
            for p in (prod, cons):
                m = p.get_bus().timed_pop_filtered(50 * Gst.MSECOND, Gst.MessageType.ERROR)
                if m is not None:
                    err, dbg = m.parse_error()
                    seen["errors"].append(f"{m.src.get_name() if m.src else '?'}: {err.message} "
                                          f"({(dbg or '')[:200]})")
        time.sleep(2.0)                                  # let congestion control report once
        while ctx.iteration(False):
            pass
        st = cam.status()
        viewers = st["viewers"]
        if seen["errors"]:
            rep.add(FAIL, "WebRTC loopback", "; ".join(seen["errors"][:3]))
        elif seen["frames"] == 0:
            rep.add(FAIL, "WebRTC loopback", "the viewer received no video in 30 s (ICE/DTLS or encoder problem; "
                                             "run with GST_DEBUG=webrtcsink:5 for details)")
        else:
            rep.add(PASS, "WebRTC loopback", f"{seen['frames']} frames received through webrtcsink -> webrtcsrc")
        rep.add(PASS if viewers else WARN, "consumer-added handler",
                f"viewers: {viewers}" if viewers else "camwall's consumer-added handler did not run")
        rep.add(PASS if cam.logged_encoder else WARN, "encoder-setup handler",
                "ran (see 'webrtcsink selected encoder' above)" if cam.logged_encoder else "did not run")
        any_level = any(v.get("level") for v in viewers.values()) if viewers else False
        rep.add(PASS if any_level else WARN, "define-encoder-bitrates from congestion control",
                "per-viewer level set" if any_level else "not called yet (needs RTCP feedback; not fatal)")
    except Exception as e:          # noqa: BLE001
        rep.add(FAIL, "WebRTC loopback", f"{type(e).__name__}: {e}")
    finally:
        for p in (cons, prod):
            if p is not None:
                try:
                    p.set_state(Gst.State.NULL)
                except Exception:   # noqa: BLE001
                    pass
        proc.terminate()
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
