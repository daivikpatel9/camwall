"""Diagnostics helpers for the streamer. Pure Python (no GStreamer), unit tested.

* redact_text(): strips credentials out of any free text (log lines, error
  messages) before it leaves the process.
* humanize(): turns raw failure reasons (GStreamer, RTSP, Ring) into one
  actionable sentence for the admin UI.
* fix_answer_directions(): Ring sometimes answers a recvonly m-line with
  sendrecv; python-ring-doorbell 0.9.14 corrects only the first m-line
  (its answer iterator is exhausted after the first offer section).
* WakeLimiter: battery protection for on-demand battery cameras.
* FrameStats: per-camera ingest statistics (fps, bitrate, gaps, key frames)
  and a 10-minute history for sparklines.
"""

from __future__ import annotations

import re
import time
from collections import deque

# ---------------------------------------------------------------- redaction

_URL_CRED = re.compile(r"\b([a-z][a-z0-9+.-]{1,9}://)[^/\s@]+@", re.I)
_KV_SECRET = re.compile(r"(?i)\b(password|passwd|pwd|token|access_token|refresh_token|auth|ticket|secret|key|"
                        r"otp_code|2fa_code)(\s*[=:]\s*|\"\s*:\s*\")([^\s&\"',;}]+)")
_BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]+")
_LONG_HEX = re.compile(r"\b[0-9a-f]{40,}\b", re.I)


def redact_text(s) -> str:
    """Credentials in URLs, key=value secrets, bearer tokens and long hex
    blobs (session ids, tickets) replaced by ***."""
    s = "" if s is None else str(s)
    s = _URL_CRED.sub(r"\1***@", s)
    s = _KV_SECRET.sub(lambda m: m.group(1) + m.group(2) + "***", s)
    s = _BEARER.sub(r"\1 ***", s)
    s = _LONG_HEX.sub("***", s)
    return s


# ---------------------------------------------------------------- reasons

def _has(s, *words):
    return any(w in s for w in words)


def humanize(reason, kind: str = "rtsp", battery: bool | None = None) -> str:
    """One plain, actionable sentence (no secrets) for a failure reason."""
    raw = redact_text(reason).strip()
    s = raw.lower()
    ring = kind in ("ring", "ring-mqtt")
    if not s:
        return "Unknown problem (see Settings > Diagnostics for the log)"
    if _has(s, "401", "unauthorized", "not authorized", "wrong username or password"):
        if kind == "ring-mqtt":
            return ("ring-mqtt's video server rejected the login (401): set the ring-mqtt RTSP user and password "
                    "in the Ring section, or leave them empty if ring-mqtt has none")
        if kind == "ring":
            return "Ring no longer accepts camwall's sign-in (401): sign in to Ring again in the Ring section"
        return ("Wrong username or password: the camera answered 401. Check the user and password "
                "(special characters are fine, camwall encodes them)")
    if _has(s, "429", "too many requests", "rate limit", "rate-limit"):
        return "Ring is rate-limiting requests; camwall backs off and retries automatically"
    if ring and _has(s, "403", "forbidden", "subscription", "not subscribed"):
        return ("Ring refused the live view (403): check that live view is allowed for this camera "
                "(Ring app: Modes / shared-user permissions) and the camera's plan")
    if _has(s, "ice") and _has(s, "fail"):
        # streamer.ring_ice_failure_reason() mentions UDP only while no Ring
        # live view has connected since start: then the network is suspect.
        if _has(s, "udp"):
            return ("WebRTC connection to Ring failed (ICE): outgoing UDP from the container seems blocked. "
                    "Allow outgoing UDP (any port) from the camwall container, or try another STUN server")
        return ("Ring or the camera did not complete the connection this time (camera busy, asleep or on "
                "weak Wi-Fi); camwall retries")
    if _has(s, "battery protection"):
        return raw[0].upper() + raw[1:]
    if ring and _has(s, "offline", "disconnected", "not connected to wi"):
        return "Ring reports the camera offline (no Wi-Fi or no power); check it in the Ring app"
    if ring and _has(s, "busy", "in use", "already streaming"):
        return "The camera is busy (another live view or a recording); camwall retries shortly"
    if ring and _has(s, "not signed in"):
        return "Not signed in to Ring: sign in in the Ring section of the Cameras page"
    if ring and _has(s, "not in the ring account"):
        return "This camera is no longer in the Ring account (removed or shared access ended)"
    if ring and _has(s, "direct ring is off"):
        return "Built-in Ring sign-in is off: switch it on in the Ring section, or use ring-mqtt for this camera"
    if _has(s, "gstwebrtc bindings"):
        return "This image lacks the GstWebRTC bindings needed for Ring live view; update the camwall image"
    if _has(s, "no video within", "did not deliver video", "no first frame"):
        if kind == "ring" and battery:
            return ("The battery camera did not wake up in time (asleep, low battery or weak Wi-Fi); "
                    "camwall retries. Check its battery and Wi-Fi signal in the camera's options")
        if kind == "ring":
            return "Ring accepted the live view but sent no video; camwall retries (see the log for Ring's messages)"
        if kind == "ring-mqtt":
            return ("No video from ring-mqtt: its video server (port 8554) is unreachable, the RTSP login is wrong, "
                    "or Ring did not start the stream")
        return "The camera sent no video: offline, wrong address, or a codec the decoder cannot handle"
    if _has(s, "404", "not found") and not ring:
        return "Stream path not found (404): check the path (Reolink: /h264Preview_01_main)"
    if _has(s, "could not resolve", "name or service not known", "nodename", "name resolution"):
        return "The camera's host name cannot be resolved (DNS): use its IP address"
    if _has(s, "connection refused", "refused"):
        return "The camera refused the connection: wrong IP or port, or RTSP is switched off on the camera"
    if _has(s, "timeout", "timed out", "no answer", "unreachable", "no route"):
        return "No answer from the camera (timeout): it is offline, the IP is wrong, or a firewall blocks it"
    if _has(s, "could not open resource", "could not connect"):
        return "Could not connect to the camera: check the IP address, port and that RTSP is enabled"
    if _has(s, "unsupported codec", "only h.264 and h.265"):
        return "The camera sends a video codec camwall cannot decode: set it to H.264 (or H.265)"
    if _has(s, "missing decoder", "element") and _has(s, "missing"):
        return "A decoder is missing for this video format (see Settings > Diagnostics > Run self-test)"
    if _has(s, "eos", "ended the stream"):
        return "The camera ended the stream; camwall reconnects"
    if _has(s, "stalled", "no frames for"):
        return raw[0].upper() + raw[1:] + " (network or camera hiccup)"
    return raw[0].upper() + raw[1:]


# ---------------------------------------------------------------- SDP

_MSECTION = re.compile(r"(?m)^m=")


def _sections(sdp: str):
    idx = [m.start() for m in _MSECTION.finditer(sdp)]
    if not idx:
        return sdp, []
    return sdp[:idx[0]], [sdp[a:b] for a, b in zip(idx, idx[1:] + [len(sdp)])]


def _direction(section: str):
    m = re.search(r"(?m)^a=(sendrecv|sendonly|recvonly|inactive)\s*$", section)
    return m.group(1) if m else None


def fix_answer_directions(offer: str, answer: str) -> str:
    """Per m-line (by position): where we offered recvonly and Ring answered
    sendrecv, make it sendonly (RFC 3264). All m-lines, not just the first."""
    if not isinstance(offer, str) or not isinstance(answer, str):
        return answer
    _, offs = _sections(offer)
    head, ans = _sections(answer)
    out = []
    for i, sec in enumerate(ans):
        if i < len(offs) and _direction(offs[i]) == "recvonly" and _direction(sec) == "sendrecv":
            sec = re.sub(r"(?m)^a=sendrecv(\s*)$", r"a=sendonly\1", sec, count=1)
        out.append(sec)
    return head + "".join(out)


def _ext_name(uri: str) -> str:
    """Short name of a header extension URI (…/transport-wide-cc-extensions-01
    -> transport-wide-cc-extensions-01, urn:ietf:params:rtp-hdrext:toffset -> toffset)."""
    uri = uri.strip().rstrip("/")
    return re.split(r"[/:]", uri)[-1][:60] or "?"


def sdp_media_summary(sdp, media: str = "video") -> str:
    """One log line for one m-section of an SDP: codecs, rtcp-fb, extmap,
    direction. Built only from those attributes, so ICE credentials and
    fingerprints never end up in the log."""
    if not isinstance(sdp, str):
        return f"{media}: no SDP"
    _, secs = _sections(sdp)
    sec = next((s for s in secs if s.startswith(f"m={media} ")), None)
    if sec is None:
        return f"{media}: no {media} section"
    mline = sec.splitlines()[0].split()
    port = mline[1] if len(mline) > 1 else "?"
    if port == "0":
        return f"{media}: rejected (port 0)"
    codecs = [f"{name}/{pt}" for pt, name in re.findall(r"(?m)^a=rtpmap:(\d+) ([A-Za-z0-9_.-]+)/", sec)]
    fbs = []
    for val in re.findall(r"(?m)^a=rtcp-fb:(?:\d+|\*) ([^\r\n]+?)\s*$", sec):
        val = " ".join(val.split())[:30]
        if val not in fbs:
            fbs.append(val)
    exts = [f"{i} {_ext_name(u)}" for i, u in re.findall(r"(?m)^a=extmap:(\d+)(?:/\w+)? (\S+)", sec)]
    fmtp = re.search(r"(?m)^a=fmtp:\d+ .*?profile-level-id=([0-9A-Fa-f]{6})", sec)
    parts = [f"{media}: " + (", ".join(codecs) or "no codecs"),
             "rtcp-fb: " + (", ".join(fbs) or "none"),
             "extmap: " + (", ".join(exts) or "none")]
    if fmtp:
        parts.append("profile-level-id " + fmtp.group(1))
    parts.append(_direction(sec) or "no direction")
    return "; ".join(parts)


def candidate_type(cand) -> str | None:
    m = re.search(r"\btyp\s+(host|srflx|prflx|relay)\b", str(cand or ""))
    return m.group(1) if m else None


# ---------------------------------------------------------------- battery

class WakeLimiter:
    """min_gap: seconds between two wakes; max_per_hour: live seconds allowed
    in any 60-minute window (0 = unlimited)."""

    def __init__(self, min_gap: float = 30, max_per_hour: float = 900, clock=time.monotonic):
        self.min_gap, self.max_per_hour = float(min_gap or 0), float(max_per_hour or 0)
        self.clock = clock
        self.last_start = None
        self.since = None              # start of the current live interval
        self.spans: deque = deque()    # (start, end) of finished live intervals

    def configure(self, min_gap, max_per_hour):
        self.min_gap, self.max_per_hour = float(min_gap or 0), float(max_per_hour or 0)

    def live_seconds(self, now=None) -> float:
        now = self.clock() if now is None else now
        lo = now - 3600
        while self.spans and self.spans[0][1] < lo:
            self.spans.popleft()
        t = sum(max(0.0, e - max(s, lo)) for s, e in self.spans)
        if self.since is not None:
            t += max(0.0, now - max(self.since, lo))
        return t

    def check(self, now=None) -> tuple[float, str]:
        """(seconds to wait, reason); (0, "") = a wake is allowed now."""
        now = self.clock() if now is None else now
        if self.since is not None:
            return 0.0, ""
        if self.min_gap and self.last_start is not None and now - self.last_start < self.min_gap:
            w = self.min_gap - (now - self.last_start)
            return w, f"battery protection: the last wake was {int(now - self.last_start)} s ago (minimum gap {int(self.min_gap)} s)"
        if self.max_per_hour and self.live_seconds(now) >= self.max_per_hour:
            # wait until the oldest live second leaves the window
            lo = now - 3600
            first = next((max(s, lo) for s, _ in self.spans), now)
            w = max(1.0, first + 3600 - now)
            return w, (f"battery protection: live for {int(self.live_seconds(now) / 60)} min in the last hour "
                       f"(limit {int(self.max_per_hour / 60)} min)")
        return 0.0, ""

    def started(self, now=None):
        now = self.clock() if now is None else now
        self.last_start = now
        if self.since is None:
            self.since = now

    def stopped(self, now=None):
        now = self.clock() if now is None else now
        if self.since is not None:
            self.spans.append((self.since, now))
            self.since = None


# ---------------------------------------------------------------- ingest stats

HISTORY_EVERY = 10.0
HISTORY_LEN = 60          # 10 minutes
STALL_GAP = 1.0


class FrameStats:
    """Called from GStreamer streaming threads (on_frame / on_data) and read
    from the main loop / HTTP threads: only simple attribute updates, and
    sample() copies under no lock (values are advisory)."""

    def __init__(self, clock=time.monotonic, wall=time.time):
        self.clock, self.wall = clock, wall
        self.history = deque(maxlen=HISTORY_LEN)   # (wall t, fps, kbps)
        self.reset()

    def reset(self):
        self.frames = 0
        self.bytes = 0
        self.last_frame = None
        self.gaps = deque()            # (time, gap seconds) of gaps > STALL_GAP (10 min)
        self.max_gap_win = deque()     # (time, gap) for the last 60 s
        self.last_key = None
        self.key_interval = None
        self._mark = (self.clock(), 0, 0)
        self.fps = None
        self.kbps = None
        self.queue_in = 0
        self.queue_out = 0

    def on_frame(self, now=None):
        now = self.clock() if now is None else now
        if self.last_frame is not None:
            gap = now - self.last_frame
            if gap > 0.25:
                self.max_gap_win.append((now, gap))
            if gap > STALL_GAP:
                self.gaps.append((now, gap))
        self.last_frame = now
        self.frames += 1

    def on_data(self, n: int, key: bool, now=None):
        now = self.clock() if now is None else now
        self.bytes += int(n)
        if key:
            if self.last_key is not None:
                self.key_interval = now - self.last_key
            self.last_key = now

    def tick(self, now=None, force_history=False):
        """Recompute fps/kbps since the previous tick (call every few seconds)."""
        now = self.clock() if now is None else now
        t0, f0, b0 = self._mark
        dt = now - t0
        if dt >= 1.0:
            self.fps = round((self.frames - f0) / dt, 2)
            self.kbps = round((self.bytes - b0) * 8 / dt / 1000, 1)
            self._mark = (now, self.frames, self.bytes)
        last = self.history[-1][0] if self.history else None
        w = self.wall()
        if force_history or last is None or w - last >= HISTORY_EVERY - 0.5:
            self.history.append((w, self.fps, self.kbps))

    def snapshot(self, now=None) -> dict:
        now = self.clock() if now is None else now
        while self.gaps and now - self.gaps[0][0] > 600:
            self.gaps.popleft()
        while self.max_gap_win and now - self.max_gap_win[0][0] > 60:
            self.max_gap_win.popleft()
        gap = max((g for _, g in self.max_gap_win), default=None)
        if self.last_frame is not None:
            cur = now - self.last_frame
            if cur > 0.25:
                gap = max(gap or 0, cur)
        h = list(self.history)
        return {"fps_in": self.fps, "kbps_in": self.kbps,
                "max_gap_ms": round(gap * 1000) if gap is not None else None,
                "stalls": len(self.gaps),
                "keyframe_interval_s": round(self.key_interval, 2) if self.key_interval else None,
                "last_frame_age_s": round(now - self.last_frame, 1) if self.last_frame is not None else None,
                "queue_drops": max(0, self.queue_in - self.queue_out - 3),
                "history": {"t": [round(x[0]) for x in h], "fps": [x[1] for x in h], "kbps": [x[2] for x in h]}}
