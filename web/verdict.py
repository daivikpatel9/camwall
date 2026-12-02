"""Plain-language diagnosis for the Health page: which side is acting up,
the camera, the server, the network or the screen.

    diagnose(server, cameras, screens) -> [{"camera", "screen", "side", "severity", "text", "evidence"}]

server   = the "server" part of /api/health (system = sysstats.Sampler().sample(), encoder, ...)
cameras  = {id: CamStats} from the streamer (see the streamer's /cameras/<id>/stats)
screens  = screenstats.ScreenStats().snapshot()

Pure functions, every field optional (old streamers, browsers without
getStats details). Thresholds are the constants below. Unit tested
(tests/test_verdict.py).
"""

# ---- camera side (camera -> server)
MIN_FPS = 5.0                 # below this a live camera is "stuttering" whatever its nominal rate
FPS_RATIO = 0.6               # measured fps below 60 % of the nominal rate
GAP_MS = 2000.0               # a gap this long between frames is visible
STALLS_WARN = 3               # gaps > 1 s in the last 10 minutes
RTP_LOSS_PCT = 2.0            # packets lost on the way from the camera
KEYFRAME_S = 10.0             # long key-frame interval: slow start / long smears after loss
FAILURES_WARN = 3

# ---- server side
CPU_PCT = 90.0
PROC_CPU_PCT = 90.0           # % of one core (a process near this is single-thread bound)
GPU_PCT = 90.0
MEM_PCT = 90.0
SOFTWARE_SESSIONS = 4         # software encoding of this many viewer sessions is a lot for a small CPU
ENCODE_RATIO = 0.8            # encoder output fps below 80 % of the camera's input fps
QUEUE_DROPS = 50              # frames dropped by the leaky input queue (server could not keep up)

# ---- network (server -> screen)
LOSS_PCT = 3.0
RTT_MS = 300.0
BITRATE_RATIO = 0.5           # received kbps below half of what the size hint allows

# ---- screen
DROP_RATIO = 0.10             # frames dropped by the screen's decoder / renderer
FREEZES_WARN = 3
LONG_FRAMES_WARN = 20         # page frames longer than 50 ms per report (~5 s)
WEAK_CORES = 2
WEAK_MEM_GB = 2.0


def _n(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _f(v, digits=0):
    v = _n(v)
    if v is None:
        return "?"
    return f"{v:.{digits}f}" if digits else f"{round(v):d}"


def _v(camera, screen, side, severity, text, evidence):
    return {"camera": camera, "screen": screen, "side": side, "severity": severity, "text": text,
            "evidence": [e for e in evidence if e]}


def _screen_name(s):
    return s.get("device") or s.get("display") or (s.get("peer") or "screen")[:12]


# --------------------------------------------------------------------- server
def server_verdicts(server):
    out = []
    server = server or {}
    sysd = server.get("system") or {}
    host = sysd.get("host") or {}
    gpu = sysd.get("gpu") or {}
    enc = server.get("encoder") or {}
    cpu = _n(host.get("cpu_pct"))
    if cpu is not None and cpu >= CPU_PCT:
        procs = sorted((p for p in sysd.get("processes") or [] if _n(p.get("cpu_pct")) is not None),
                       key=lambda p: -p["cpu_pct"])
        ev = [f"host CPU {_f(cpu)} %"] + [f"{p.get('name')} {_f(p['cpu_pct'])} %" for p in procs[:3]]
        if enc.get("hardware") is False:
            ev.append(f"software encoding ({enc.get('element') or '?'})")
        out.append(_v(None, None, "server", "bad", f"Server is the limit: CPU {_f(cpu)} %"
                      + (", encoder falling behind (software encoding in use)" if enc.get("hardware") is False else ""),
                      ev))
    else:
        for p in sysd.get("processes") or []:
            pc = _n(p.get("cpu_pct"))
            if pc is not None and pc >= PROC_CPU_PCT and p.get("name") == "streamer":
                out.append(_v(None, None, "server", "warn",
                              f"Server: the streaming process uses {_f(pc)} % of a CPU core",
                              [f"{p.get('name')} (pid {p.get('pid')}) {_f(pc)} %"]))
    busy = _n(gpu.get("busy_pct"))
    if busy is not None and busy >= GPU_PCT:
        out.append(_v(None, None, "server", "bad", f"Server is the limit: GPU {_f(busy)} % busy",
                      [f"GPU busy {_f(busy)} %", f"video engine {_f(gpu.get('video_pct'))} %"]))
    mem = _n(host.get("mem_pct"))
    if mem is not None and mem >= MEM_PCT:
        out.append(_v(None, None, "server", "warn", f"Server memory is nearly full ({_f(mem)} %)",
                      [f"{_f(host.get('mem_used_mb'))} of {_f(host.get('mem_total_mb'))} MB used"]))
    sessions = _n(enc.get("sessions"))
    if enc.get("hardware") is False and sessions is not None and sessions >= SOFTWARE_SESSIONS:
        out.append(_v(None, None, "server", "warn",
                      f"Server: {int(sessions)} viewer streams are encoded in software ({enc.get('element') or '?'})",
                      ["hardware encoding (Quick Sync) is not in use; see README, Checking Quick Sync",
                       f"host CPU {_f(cpu)} %" if cpu is not None else None]))
    return out


# --------------------------------------------------------------------- camera
def camera_verdicts(cid, c, server_bad=False):
    name = c.get("name") or cid
    out = []
    state = c.get("state")
    if state == "error" or (c.get("error") and state not in ("live", "idle")):
        ev = [c.get("error") or "no reason reported", f"failures {_f(c.get('failures'))}"]
        if _n(c.get("retry_in")) is not None:
            ev.append(f"next retry in {_f(c.get('retry_in'))} s")
        out.append(_v(cid, None, "camera", "bad",
                      f"Camera is the problem: {name} does not deliver video ({c.get('error') or 'error'})", ev))
        return out
    if state != "live":
        return out
    fps, nominal = _n(c.get("fps_in")), _n(c.get("fps_nominal"))
    gap, stalls = _n(c.get("max_gap_ms")), _n(c.get("stalls"))
    slow = fps is not None and (fps < MIN_FPS or (nominal and fps < nominal * FPS_RATIO))
    gappy = (gap is not None and gap >= GAP_MS) or (stalls is not None and stalls >= STALLS_WARN)
    rtp = c.get("rtp") or {}
    lost = _n(rtp.get("lost"))
    drops = _n(c.get("queue_drops"))
    if (slow or gappy) and not server_bad:
        parts = []
        if fps is not None:
            parts.append(f"{_f(fps, 1 if fps < 10 else 0)} fps")
        if gap is not None and gap >= GAP_MS:
            parts.append(f"{_f(gap / 1000.0, 1)} s gaps")
        elif stalls:
            parts.append(f"{_f(stalls)} stalls")
        ev = [f"measured {_f(fps, 1)} fps" + (f" (camera says {_f(nominal, 1)})" if nominal else ""),
              f"longest gap {_f(gap)} ms" if gap is not None else None,
              f"{_f(stalls)} stalls over 1 s in 10 min" if stalls is not None else None,
              f"{_f(lost)} RTP packets lost" if lost else None,
              f"kbps in {_f(c.get('kbps_in'))}" if _n(c.get("kbps_in")) is not None else None]
        out.append(_v(cid, None, "camera", "bad" if gappy else "warn",
                      f"Camera is the problem: {name} delivers " + " with ".join(parts) + " to the server", ev))
    if lost:
        pkts = _n(rtp.get("received")) or _n(rtp.get("packets"))
        pct = 100.0 * lost / (pkts + lost) if pkts else None
        if pct is None or pct >= RTP_LOSS_PCT:
            out.append(_v(cid, None, "network", "warn",
                          f"Camera network: {name} loses packets on the way to the server",
                          [f"{_f(lost)} packets lost" + (f" ({_f(pct, 1)} %)" if pct is not None else ""),
                           f"jitter {_f(rtp.get('jitter_ms'))} ms" if _n(rtp.get("jitter_ms")) is not None else None]))
    ki = _n(c.get("keyframe_interval_s"))
    if ki is not None and ki > KEYFRAME_S:
        out.append(_v(cid, None, "camera", "warn",
                      f"{name}: key frames only every {_f(ki)} s, so pictures start slowly and smear after a loss",
                      [f"key-frame interval {_f(ki, 1)} s", "set the camera's I-frame interval to 1-2x the frame rate"]))
    de = _n(c.get("decode_errors"))
    if de:
        out.append(_v(cid, None, "camera", "warn", f"{name}: the server reported {_f(de)} decode errors",
                      [f"decode errors {_f(de)}", f"codec {c.get('codec') or '?'}"]))
    if drops is not None and drops >= QUEUE_DROPS:
        out.append(_v(cid, None, "server", "warn",
                      f"Server: frames of {name} are dropped before encoding (the server cannot keep up)",
                      [f"{_f(drops)} frames dropped by the input queue"]))
    for vw in c.get("viewers") or []:
        efps = _n(vw.get("encode_fps"))
        if efps is not None and fps and efps < fps * ENCODE_RATIO:
            out.append(_v(cid, vw.get("peer"), "server", "warn",
                          f"Server: the encoder for {name} falls behind ({_f(efps, 1)} of {_f(fps, 1)} fps)",
                          [f"encoder {vw.get('encoder') or '?'}" + (" (software)" if vw.get("hardware") is False else ""),
                           f"encode {_f(efps, 1)} fps vs input {_f(fps, 1)} fps"]))
    f = _n(c.get("failures"))
    if f is not None and f >= FAILURES_WARN and not out:
        out.append(_v(cid, None, "camera", "warn", f"{name} is live but reconnected {_f(f)} times recently",
                      [c.get("error") or "", f"restarts {_f(c.get('restarts'))}"]))
    return out


# --------------------------------------------------------------------- screens
def screen_verdicts(s, cameras):
    out = []
    sname = _screen_name(s)
    peer = s.get("peer")
    if s.get("visible") is False:
        out.append(_v(None, peer, "screen", "ok", f"{sname}: page is hidden (not shown), cameras are paused there",
                      ["document hidden"]))
        return out
    lf = _n(s.get("long_frames"))
    weak = (_n(s.get("cores")) is not None and s["cores"] <= WEAK_CORES) or \
           (_n(s.get("mem_gb")) is not None and s["mem_gb"] <= WEAK_MEM_GB)
    for t in s.get("tiles") or []:
        cid = t.get("cam")
        cam = (cameras or {}).get(cid) or {}
        cname = cam.get("name") or cid
        lost_pct, rtt = _n(t.get("lost_pct")), _n(t.get("rtt_ms"))
        kbps = _n(t.get("kbps"))
        cap = None
        for vw in cam.get("viewers") or []:
            if vw.get("peer") == peer:
                cap = _n(vw.get("cap_kbps"))
                est = _n(vw.get("estimated_kbps"))
                break
        else:
            est = None
        net_ev = []
        if lost_pct is not None and lost_pct >= LOSS_PCT:
            net_ev.append(f"{_f(lost_pct, 1)} % packet loss")
        if rtt is not None and rtt >= RTT_MS:
            net_ev.append(f"round trip {_f(rtt)} ms")
        if t.get("cand") == "relay":
            net_ev.append("connection goes through a TURN relay")
        if kbps is not None and cap and kbps < cap * BITRATE_RATIO and (lost_pct or 0) >= 1:
            net_ev.append(f"bitrate held at {_f(kbps)} kbps (tile allows {_f(cap)})")
        if est is not None and cap and est < cap * BITRATE_RATIO:
            net_ev.append(f"bandwidth estimate {_f(est)} kbps")
        if net_ev:
            bad = lost_pct is not None and lost_pct >= LOSS_PCT * 2
            out.append(_v(cid, peer, "network", "bad" if bad else "warn",
                          f"Network to {sname}: " + ", ".join(net_ev[:2]) + f" ({cname})", net_ev))
        dec, drop = _n(t.get("decoded")), _n(t.get("dropped"))
        freezes = _n(t.get("freezes"))
        scr_ev = []
        ratio = drop / (dec + drop) if dec is not None and drop is not None and (dec + drop) > 0 else None
        if ratio is not None and ratio >= DROP_RATIO:
            scr_ev.append(f"{_f(ratio * 100)} % of frames dropped by the screen ({_f(drop)} of {_f(dec + drop)})")
        if freezes is not None and freezes >= FREEZES_WARN and not net_ev:
            scr_ev.append(f"{_f(freezes)} freezes ({_f(t.get('freeze_s'), 1)} s)")
        if lf is not None and lf >= LONG_FRAMES_WARN:
            scr_ev.append(f"{_f(lf)} long page frames (max {_f(s.get('max_frame_gap_ms'))} ms): the device stutters")
        if scr_ev:
            dc = t.get("decoder")
            if dc:
                scr_ev.append(f"decoder {dc}")
            if weak:
                scr_ev.append(f"weak device ({_f(s.get('cores'))} cores, {_f(s.get('mem_gb'), 1)} GB)")
            what = "frames arrive but " + scr_ev[0] if ratio is not None and ratio >= DROP_RATIO else scr_ev[0]
            out.append(_v(cid, peer, "screen", "bad" if ratio is not None and ratio >= DROP_RATIO * 2 else "warn",
                          f"The screen itself ({sname}): {what}", scr_ev))
    return out


def diagnose(server, cameras, screens):
    out = []
    try:
        srv = server_verdicts(server)
    except Exception:          # noqa: BLE001 - a diagnosis must never break the page
        srv = []
    out += srv
    server_bad = any(v["severity"] == "bad" for v in srv)
    cameras = cameras if isinstance(cameras, dict) else {}
    flagged = set()
    for cid, c in cameras.items():
        if not isinstance(c, dict):
            continue
        try:
            vs = camera_verdicts(cid, c, server_bad)
        except Exception:      # noqa: BLE001
            vs = []
        out += vs
        if vs:
            flagged.add(cid)
    for s in screens or []:
        if not isinstance(s, dict):
            continue
        try:
            vs = screen_verdicts(s, cameras)
        except Exception:      # noqa: BLE001
            vs = []
        out += vs
        flagged |= {v["camera"] for v in vs if v["camera"] and v["severity"] != "ok"}
    for cid, c in cameras.items():
        if cid in flagged or not isinstance(c, dict):
            continue
        name = c.get("name") or cid
        st = c.get("state") or "unknown"
        if st == "live":
            text = f"{name}: OK" + (f", {_f(c.get('fps_in'), 0)} fps" if _n(c.get("fps_in")) is not None else "")
        elif st == "idle":
            text = f"{name}: idle (starts when a screen shows it)" if c.get("on_demand") else f"{name}: idle"
        else:
            text = f"{name}: {st}"
        out.append(_v(cid, None, "ok", "ok", text, []))
    order = {"bad": 0, "warn": 1, "ok": 2}
    out.sort(key=lambda v: order.get(v["severity"], 3))
    return out
