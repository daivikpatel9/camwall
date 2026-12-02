"""Latest still picture per camera, so a wall tile is never blank.

Pure Python (no GStreamer), unit tested in test_stills.py.

Where stills come from (``source`` values, newest wins):
  "live"        a JPEG sampled from the already-decoded video while a camera
                is live (streamer.py: a valve + jpegenc branch, opened every
                ``live_sample_seconds``; no extra camera connection)
  "http"        the camera's own HTTP snapshot URL (RTSP cameras; given by the
                admin, or derived for Reolink: /cgi-bin/api.cgi?cmd=Snap)
  "ring"        a still Ring's cloud already holds (POST snapshots/timestamps,
                GET snapshots/image/<id>: no wake-up, see ringdirect.py)
  "ring-request" a still we asked a Ring camera to take (mains: periodic;
                battery: only when the admin opted in, it wakes the camera)
  "ring-mqtt"   a still published by ring-mqtt on <ring>/.../snapshot/image

StillStore keeps the newest JPEG per camera in memory and on disk under
<data>/snapshots/<id>.jpg (+ index.json with the source and time; atomic
writes, at most one write per camera per ``disk_every`` seconds, flushed on
shutdown), so stills survive restarts and show at once after boot.

StillSchedule is the per-camera timer with error back-off; ring_intervals()
and rtsp_plan() hold the "what may we fetch, how often" rules.
"""

from __future__ import annotations

import json
import os
import random
import threading
import time
import zlib
from urllib.parse import quote, unquote, urlsplit

MAX_BYTES = 3 * 1024 * 1024        # a 4K JPEG at high quality is ~1-2 MB
SIZES = (160, 240, 320, 480, 640, 960, 1280, 1920)
STILL_DEFAULTS = {"live_sample_seconds": 10, "http_seconds": 300, "ring_passive_seconds": 120}
RTSP_STILL_KEYS = ("still_source", "still_seconds", "snapshot_url")
STILL_SOURCES = ("auto", "live", "http", "off")
BACKOFF_MIN, BACKOFF_MAX = 60.0, 3600.0


def _write_atomic(path: str, data: bytes):
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def size_bucket(width) -> int | None:
    """Requested width -> the next allowed size (bounded; None = original)."""
    try:
        w = int(width)
    except (TypeError, ValueError):
        return None
    if w <= 0:
        return None
    for s in SIZES:
        if w <= s:
            return s
    return None


def etag_for(data: bytes, ts: float) -> str:
    return f'"{int(ts * 1000):x}-{zlib.crc32(data) & 0xffffffff:08x}"'


class StillStore:
    """put/get/meta/scaled/age/has/flush; thread safe. ``scaler(jpeg, width)``
    -> smaller JPEG or None (GStreamer in streamer.py; absent = originals)."""

    def __init__(self, directory: str | None, disk_every: float = 60.0, clock=time.time,
                 max_bytes: int = MAX_BYTES, scaler=None):
        self.dir = directory
        self.disk_every = disk_every
        self.clock = clock
        self.max_bytes = max_bytes
        self.scaler = scaler
        self._lock = threading.Lock()
        self._mem: dict[str, tuple[bytes, float, str]] = {}   # id -> (jpeg, ts, source)
        self._written: dict[str, float] = {}
        self._scaled: dict[tuple, bytes] = {}                  # (id, etag, width) -> jpeg
        self._loaded = False

    # -- disk
    def _path(self, cam_id):
        return os.path.join(self.dir, f"{cam_id}.jpg")

    def _load(self):
        if self._loaded:
            return
        self._loaded = True
        if not self.dir:
            return
        try:
            names = os.listdir(self.dir)
        except OSError:
            return
        try:
            with open(os.path.join(self.dir, "index.json"), encoding="utf-8") as f:
                index = json.load(f)
            if not isinstance(index, dict):
                index = {}
        except (OSError, ValueError):
            index = {}
        for n in names:
            if not n.endswith(".jpg"):
                continue
            cid = n[:-4]
            try:
                p = os.path.join(self.dir, n)
                with open(p, "rb") as f:
                    data = f.read(self.max_bytes + 1)
                if data[:2] == b"\xff\xd8" and len(data) <= self.max_bytes:
                    meta = index.get(cid) if isinstance(index.get(cid), dict) else {}
                    src = meta.get("source") if isinstance(meta.get("source"), str) else "saved"
                    self._mem[cid] = (data, os.path.getmtime(p), src[:20])
            except OSError:
                pass

    def _write(self, cam_id, data, ts):
        try:
            os.makedirs(self.dir, exist_ok=True)
            _write_atomic(self._path(cam_id), data)
            os.utime(self._path(cam_id), (ts, ts))
            with self._lock:
                index = {k: {"at": v[1], "source": v[2]} for k, v in self._mem.items()}
            _write_atomic(os.path.join(self.dir, "index.json"), json.dumps(index).encode())
        except OSError:
            pass

    # -- data
    def put(self, cam_id: str, data: bytes, ts: float | None = None, source: str = "camera") -> bool:
        if not data or data[:2] != b"\xff\xd8" or len(data) > self.max_bytes:
            return False
        ts = float(ts) if ts else self.clock()
        with self._lock:
            self._load()
            old = self._mem.get(cam_id)
            if old is not None and old[1] > ts:
                return False                   # never replace a newer picture with an older one
            self._mem[cam_id] = (bytes(data), ts, str(source)[:20])
            self._scaled = {k: v for k, v in self._scaled.items() if k[0] != cam_id}
            due = bool(self.dir) and self.clock() - self._written.get(cam_id, -1e18) >= self.disk_every
            if due:
                self._written[cam_id] = self.clock()
        if due:
            self._write(cam_id, data, ts)
        return True

    def get(self, cam_id: str) -> tuple[bytes, float] | None:
        with self._lock:
            self._load()
            s = self._mem.get(cam_id)
        return None if s is None else (s[0], s[1])

    def meta(self, cam_id: str) -> dict | None:
        with self._lock:
            self._load()
            s = self._mem.get(cam_id)
        if s is None:
            return None
        return {"at": s[1], "source": s[2], "bytes": len(s[0]), "etag": etag_for(s[0], s[1])}

    def scaled(self, cam_id: str, width=None):
        """-> (jpeg, ts, source, etag, scaled_to or None) or None."""
        with self._lock:
            self._load()
            s = self._mem.get(cam_id)
        if s is None:
            return None
        data, ts, src = s
        tag = etag_for(data, ts)
        w = size_bucket(width)
        if w is None or self.scaler is None:
            return data, ts, src, tag, None
        from catalog import jpeg_size
        size = jpeg_size(data)
        if size and size[0] <= w:
            return data, ts, src, tag, None
        key = (cam_id, tag, w)
        with self._lock:
            hit = self._scaled.get(key)
        if hit is None:
            try:
                hit = self.scaler(data, w)
            except Exception:
                hit = None
            if not hit or hit[:2] != b"\xff\xd8":
                return data, ts, src, tag, None
            with self._lock:
                if len(self._scaled) > 64:
                    self._scaled.clear()
                self._scaled[key] = hit
        return hit, ts, src, tag[:-1] + f'-w{w}"', w

    def has(self, cam_id: str) -> bool:
        return self.get(cam_id) is not None

    def age(self, cam_id: str) -> float | None:
        s = self.get(cam_id)
        return None if s is None else max(0.0, self.clock() - s[1])

    def flush(self):
        """Write every in-memory still that is newer than its file (shutdown)."""
        if not self.dir:
            return
        with self._lock:
            items = list(self._mem.items())
        for cam_id, (data, ts, _src) in items:
            p = self._path(cam_id)
            try:
                if os.path.exists(p) and os.path.getmtime(p) >= ts - 0.001:
                    continue
            except OSError:
                pass
            self._write(cam_id, data, ts)


class StillSchedule:
    """Per-camera "next fetch" times with exponential back-off on errors
    (BACKOFF_MIN doubling to BACKOFF_MAX, never sooner than the interval)."""

    def __init__(self):
        self.next: dict[str, float] = {}
        self.fails: dict[str, int] = {}

    def due(self, cam_id: str, now: float, interval: float, age: float | None = None) -> bool:
        """True when a fetch should happen now. A still younger than the
        interval (from any source) postpones the fetch instead."""
        if interval <= 0:
            return False
        if now < self.next.get(cam_id, 0.0):
            return False
        if age is not None and age < interval and not self.fails.get(cam_id):
            self.next[cam_id] = now + (interval - age)
            return False
        return True

    def ok(self, cam_id: str, now: float, interval: float):
        self.fails.pop(cam_id, None)
        self.next[cam_id] = now + max(interval, 1.0)

    def fail(self, cam_id: str, now: float, interval: float) -> float:
        n = self.fails.get(cam_id, 0) + 1
        self.fails[cam_id] = n
        delay = max(min(BACKOFF_MIN * 2 ** (n - 1), BACKOFF_MAX), interval)
        self.next[cam_id] = now + delay
        return delay

    def forget(self, cam_id: str | None = None):
        if cam_id is None:
            self.next.clear()
            self.fails.clear()
        else:
            self.next.pop(cam_id, None)
            self.fails.pop(cam_id, None)


def ring_intervals(ring_cfg: dict, cam_id: str, battery: bool) -> dict:
    """-> {"request": s, "passive": s} for one Ring camera (0 = never).

    request: ask the camera for a NEW picture. Mains: ring.snapshot_seconds
      (default 60). Battery: ring.battery_snapshot_seconds, default 0 = never:
      a new picture means waking the camera, which drains its battery.
    passive: read the still Ring's cloud already has (the camera's own
      "Snapshot Capture" pictures, motion/ding pictures). No wake-up; one call
      covers all cameras. ring.passive_snapshot_seconds (default 120).
    A per-camera ring.cameras.<id>.snapshot_seconds overrides "request"."""
    own = ((ring_cfg.get("cameras") or {}).get(cam_id) or {}).get("snapshot_seconds")
    if own is not None:
        request = float(own)
    elif battery:
        request = float(ring_cfg.get("battery_snapshot_seconds") or 0)
    else:
        request = float(ring_cfg.get("snapshot_seconds", 60) or 0)
    if battery and 0 < request < 600:
        request = 600.0            # validators already refuse this; belt and braces
    if not battery and 0 < request < 30:
        request = 30.0
    passive = float(ring_cfg.get("passive_snapshot_seconds", STILL_DEFAULTS["ring_passive_seconds"]) or 0)
    return {"request": request, "passive": passive}


def rtsp_plan(cam: dict, stills_cfg: dict, live: bool) -> dict:
    """-> {"sample": s, "http": s, "url": str | None} for one RTSP camera.
    sample = live-frame interval (only while live); http = snapshot URL
    interval (only while NOT live, i.e. on-demand cameras or failures)."""
    src = cam.get("still_source") or "auto"
    if src == "off":
        return {"sample": 0, "http": 0, "url": None}
    sample = float(stills_cfg.get("live_sample_seconds", STILL_DEFAULTS["live_sample_seconds"]) or 0)
    own = cam.get("still_seconds")
    http_every = float(own) if own not in (None, "") else float(
        stills_cfg.get("http_seconds", STILL_DEFAULTS["http_seconds"]) or 0)
    url = snapshot_url_for(cam) if src in ("auto", "http") else None
    if src == "http":
        sample = 0
    if src == "live":
        url = None
    return {"sample": sample if live else 0, "http": http_every if (url and not live) else 0, "url": url}


def snapshot_url_for(cam: dict) -> str | None:
    """The HTTP snapshot URL of an RTSP camera (credentials included, server
    side only), or None. snapshot_url "reolink" derives Reolink's
    /cgi-bin/api.cgi?cmd=Snap from the RTSP address and its credentials."""
    s = (cam.get("snapshot_url") or "").strip()
    if not s:
        return None
    if s.lower() == "reolink":
        try:
            u = urlsplit(cam.get("url") or "")
            host = u.hostname
        except ValueError:
            return None
        if not host:
            return None
        if ":" in host:
            host = f"[{host}]"
        user, pw = unquote(u.username or ""), unquote(u.password or "")
        ch = 0
        import re
        m = re.search(r"(?:Preview_|channel)(\d{1,2})", u.path or "", re.I)
        if m:
            ch = max(0, int(m.group(1)) - 1)
        return (f"http://{host}/cgi-bin/api.cgi?cmd=Snap&channel={ch}&rs={random.randrange(16 ** 8):08x}"
                f"&user={quote(user, safe='')}&password={quote(pw, safe='')}")
    if s.lower().startswith(("http://", "https://")):
        return s
    return None


def fetch_http_snapshot(url: str, timeout: float = 10.0, limit: int = MAX_BYTES) -> bytes:
    """GET a camera's snapshot URL -> JPEG bytes. Credentials in the URL's
    user info are sent as HTTP Basic/Digest auth. Raises ValueError with a
    redacted, human message."""
    import urllib.error
    import urllib.request
    try:
        u = urlsplit(url)
    except ValueError:
        raise ValueError("not a valid snapshot address")
    handlers = []
    if u.username is not None:
        mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
        netloc = u.hostname + (f":{u.port}" if u.port else "")
        clean = u._replace(netloc=netloc).geturl()
        mgr.add_password(None, clean, unquote(u.username), unquote(u.password or ""))
        handlers += [urllib.request.HTTPBasicAuthHandler(mgr), urllib.request.HTTPDigestAuthHandler(mgr)]
        url = clean
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "camwall"}), timeout=timeout) as res:
            data = res.read(limit + 1)
            ctype = res.headers.get("Content-Type") or ""
    except urllib.error.HTTPError as e:
        e.close()
        raise ValueError({401: "the camera refused the user name or password (401)",
                          403: "the camera refused access (403)",
                          404: "the camera has no snapshot at that address (404)"}.get(
                              e.code, f"the camera answered HTTP {e.code}"))
    except (urllib.error.URLError, OSError) as e:
        why = getattr(e, "reason", e)
        raise ValueError(f"cannot reach the camera ({type(why).__name__})")
    if len(data) > limit:
        raise ValueError("the snapshot is too large")
    if data[:2] != b"\xff\xd8":
        if b'"rspCode"' in data or b"login" in data[:400].lower():
            raise ValueError("the camera answered with an error instead of a picture "
                             "(wrong user name or password?)")
        raise ValueError(f"the camera did not send a JPEG picture ({ctype.split(';')[0] or 'unknown type'})")
    return data
