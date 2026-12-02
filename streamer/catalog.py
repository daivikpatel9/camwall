"""Camera catalog for camwall: which cameras exist, where they come from, and
what we remember about them. Pure Python (no GStreamer), unit tested.

Sources ("kinds"):
  rtsp       [[camera]] entries in config.toml
  ring-mqtt  Ring cameras discovered from ring-mqtt (ringmqtt.py)
  ring       Ring cameras from camwall's own Ring sign-in (ringdirect.py)

A Ring camera gets the id ``ring_<device id>`` where <device id> is Ring's
own ``device_id`` (usually the camera's MAC address without separators). Both
ring-mqtt (``device.data.device_id``) and python-ring-doorbell
(``RingGeneric.device_id``) expose that same value, so a camera seen through
both sources gets the same camwall id and is listed once.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace

KINDS = ("rtsp", "ring-mqtt", "ring")
_ID_SAFE = re.compile(r"[^a-z0-9]+")
MAX_ID = 40          # web/server.py accepts camera ids of at most 40 characters


def redact(url: str) -> str:
    """A URL for logs: scheme, host, port and path only. Credentials and the
    query string (some cameras take ?user=&password=) are dropped."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url or "")
        host = u.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = f":{u.port}" if u.port else ""
        cred = "***@" if u.username or u.password else ""
        q = "?…" if u.query else ""
        return f"{u.scheme}://{cred}{host}{port}{u.path}{q}" if u.scheme else "(url)"
    except ValueError:
        return "(unparsable url)"


def ring_camera_id(device_id) -> str | None:
    """Stable camwall id for a Ring device id (None if unusable)."""
    s = _ID_SAFE.sub("_", str(device_id or "").strip().lower()).strip("_")
    if not s:
        return None
    return ("ring_" + s)[:MAX_ID]


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def write_atomic(path: str, data: bytes, mode: int = 0o644) -> None:
    """Write a file atomically (temp file + rename) with the given mode.

    The temp file is created 0600 by mkstemp and only then widened, so a
    secret is never readable by others, not even briefly."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_json_atomic(path: str, obj, mode: int = 0o644) -> None:
    write_atomic(path, json.dumps(obj, indent=1, sort_keys=True).encode(), mode)


def read_json(path: str, default=None):
    try:
        with open(path, "rb") as f:
            return json.loads(f.read().decode("utf-8-sig"))     # a BOM never matters
    except (OSError, ValueError):                               # incl. UnicodeDecodeError
        return default


def jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a JPEG's SOF header, or None."""
    if not data or len(data) < 4 or data[0:2] != b"\xff\xd8":
        return None
    i, n = 2, len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            i += 2
            continue
        if i + 4 > n:
            break
        seglen = (data[i + 2] << 8) | data[i + 3]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if i + 9 > n:
                return None
            h = (data[i + 5] << 8) | data[i + 6]
            w = (data[i + 7] << 8) | data[i + 8]
            return (w, h) if w and h else None
        if marker == 0xDA:      # start of scan without a frame header: give up
            return None
        i += 2 + seglen
    return None


# --------------------------------------------------------------------------
# Remembered picture size per camera (/data/camera_info.json)
# --------------------------------------------------------------------------

class CameraInfoStore:
    """Last known width/height/fps per camera id, persisted so that idle
    on-demand and offline cameras still report their shape.

    ``source`` is "stream" (negotiated caps of a real session) or "snapshot"
    (dimensions of a still). A snapshot never overwrites stream values."""

    def __init__(self, path: str | None):
        self.path = path
        self._lock = threading.Lock()
        data = read_json(path, {}) if path else {}
        self._info: dict[str, dict] = data if isinstance(data, dict) else {}

    def get(self, cam_id: str) -> dict:
        with self._lock:
            i = self._info.get(cam_id) or {}
            return {"width": i.get("width"), "height": i.get("height"), "fps": i.get("fps")}

    def update(self, cam_id: str, width: int | None, height: int | None,
               fps: float | None = None, source: str = "stream") -> bool:
        if not width or not height:
            return False
        with self._lock:
            old = self._info.get(cam_id) or {}
            if source == "snapshot" and old.get("source") == "stream":
                return False
            new = {"width": int(width), "height": int(height),
                   "fps": round(float(fps), 3) if fps else (old.get("fps") if source == "snapshot" else None),
                   "source": source}
            if {k: old.get(k) for k in new} == new:
                return False
            self._info[cam_id] = dict(new, updated=int(time.time()))
            snap = dict(self._info)
        if self.path:
            try:
                write_json_atomic(self.path, snap)
            except OSError:
                pass
        return True


# --------------------------------------------------------------------------
# Latest still per camera (memory + /data/snapshots/<id>.jpg)
# --------------------------------------------------------------------------

class SnapshotStore:
    def __init__(self, directory: str | None, disk_every: float = 300.0, clock=time.time):
        self.dir = directory
        self.disk_every = disk_every
        self.clock = clock
        self._lock = threading.Lock()
        self._mem: dict[str, tuple[bytes, float]] = {}
        self._written: dict[str, float] = {}
        self._loaded = False

    def _path(self, cam_id):
        return os.path.join(self.dir, f"{cam_id}.jpg")

    def _load(self):
        if self._loaded or not self.dir:
            self._loaded = True
            return
        self._loaded = True
        try:
            names = os.listdir(self.dir)
        except OSError:
            return
        for n in names:
            if not n.endswith(".jpg"):
                continue
            try:
                p = os.path.join(self.dir, n)
                with open(p, "rb") as f:
                    data = f.read(8 * 1024 * 1024)
                if data[:2] == b"\xff\xd8":
                    self._mem[n[:-4]] = (data, os.path.getmtime(p))
            except OSError:
                pass

    def put(self, cam_id: str, data: bytes, ts: float | None = None) -> bool:
        if not data or data[:2] != b"\xff\xd8" or len(data) > 8 * 1024 * 1024:
            return False
        ts = float(ts) if ts else self.clock()
        with self._lock:
            self._load()
            self._mem[cam_id] = (bytes(data), ts)
            due = self.dir and self.clock() - self._written.get(cam_id, 0) >= self.disk_every
            if due:
                self._written[cam_id] = self.clock()
        if due:
            try:
                write_atomic(self._path(cam_id), data)
                os.utime(self._path(cam_id), (ts, ts))
            except OSError:
                pass
        return True

    def get(self, cam_id: str) -> tuple[bytes, float] | None:
        with self._lock:
            self._load()
            return self._mem.get(cam_id)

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
        for cam_id, (data, ts) in items:
            try:
                p = self._path(cam_id)
                if os.path.exists(p) and os.path.getmtime(p) >= ts:
                    continue
                write_atomic(p, data)
                os.utime(p, (ts, ts))
            except OSError:
                pass


# --------------------------------------------------------------------------
# Registry: config cameras + discovered Ring cameras, merged and de-duplicated
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Entry:
    id: str
    name: str
    kind: str                       # rtsp | ring-mqtt | ring
    on_demand: bool = False
    battery: bool | None = None
    url: str | None = None          # RTSP URL (rtsp, ring-mqtt); may hold credentials
    codec: str = "auto"
    max_bitrate: int | None = None
    fps: float | None = None
    idle_stop: float = 20.0
    device_id: str | None = None    # Ring device id
    available: bool = True          # ring-mqtt reports the camera online
    note: str = field(default="", compare=False)   # how the URL was chosen (logs)


class Registry:
    """Thread-safe. Sources replace their whole set with ``set_source``; the
    merged list is recomputed and ``on_change(list)`` is called when it changes.

    Merge rules: config cameras first, in config order, and they win any id
    clash; then Ring cameras sorted by name. A Ring camera known to both
    ring-mqtt and the direct sign-in is listed once, from ``prefer``."""

    def __init__(self, config_entries=(), prefer: str = "mqtt", exclude=(), on_change=None, log=None):
        if prefer not in ("mqtt", "direct"):
            raise ValueError('prefer must be "mqtt" or "direct"')
        self.prefer = prefer
        self.exclude = {str(x).strip().lower() for x in exclude}
        self.on_change = on_change
        self.log = log
        self._lock = threading.Lock()
        self._config = list(config_entries)
        self._sources: dict[str, dict[str, Entry]] = {"ring-mqtt": {}, "ring": {}}
        self._merged: list[Entry] = []
        self._warned: set = set()
        self.overrides: dict[str, dict] = {}     # ring.cameras settings per camera id
        self.fallback: dict[str, str] = {}       # runtime source switch after failures
        self._merged = self._merge()

    def _excluded(self, e: Entry) -> bool:
        return bool(self.exclude) and (e.id.lower() in self.exclude or e.name.strip().lower() in self.exclude
                                       or (e.device_id or "").lower() in self.exclude)

    def _preferred(self, cid: str) -> str:
        """"ring-mqtt" or "ring": runtime fallback, then the camera's own source
        setting, then the global prefer."""
        p = self.fallback.get(cid) or self.overrides.get(cid, {}).get("source") or "auto"
        if p == "auto":
            p = self.prefer
        return "ring-mqtt" if p == "mqtt" else "ring"

    def _merge(self) -> list[Entry]:
        out = list(self._config)
        taken = {e.id for e in out}
        ring: dict[str, Entry] = {}
        ids = []
        for kind in ("ring-mqtt", "ring"):
            for cid in self._sources[kind]:
                if cid not in ids:
                    ids.append(cid)
        for cid in ids:
            first = self._preferred(cid)
            second = "ring" if first == "ring-mqtt" else "ring-mqtt"
            a, b = self._sources[first].get(cid), self._sources[second].get(cid)
            e = a or b
            if cid in taken:
                kind = e.kind
                if self.log and (kind, cid) not in self._warned:
                    self._warned.add((kind, cid))
                    self.log(f"{kind}: camera id {cid} is already used by a camera on the "
                             "Cameras page; that one wins")
                continue
            if a is not None and b is not None and a.battery is None and b.battery is not None:
                # keep a known battery flag if the preferred source does not know it
                e = replace(a, battery=b.battery)
            if self._excluded(e):
                continue
            o = self.overrides.get(cid) or {}
            if o.get("name"):
                e = replace(e, name=o["name"])
            if o.get("always_on"):
                e = replace(e, on_demand=False)
            ring[cid] = e
        out += sorted(ring.values(), key=lambda e: (e.name.lower(), e.id))
        return out

    def discovered(self) -> list[dict]:
        """Every Ring camera any source knows, excluded ones included."""
        with self._lock:
            seen: dict[str, dict] = {}
            for kind in ("ring-mqtt", "ring"):
                for cid, e in self._sources[kind].items():
                    d = seen.setdefault(cid, {"id": cid, "name": e.name, "sources": [], "battery": e.battery,
                                              "device_id": e.device_id})
                    d["sources"].append(kind)
                    if d["battery"] is None:
                        d["battery"] = e.battery
            for d in seen.values():
                d["excluded"] = self._excluded(Entry(id=d["id"], name=d["name"], kind="ring",
                                                     device_id=d["device_id"]))
        return sorted(seen.values(), key=lambda d: (d["name"].lower(), d["id"]))

    def sources_of(self, cid: str) -> list[str]:
        with self._lock:
            return [k for k in ("ring", "ring-mqtt") if cid in self._sources[k]]

    def set_overrides(self, overrides: dict) -> bool:
        return self._update(lambda: setattr(self, "overrides", dict(overrides or {})))

    def set_fallback(self, cid: str, source: str | None) -> bool:
        """source "mqtt" / "direct" (runtime switch after failures), None = clear."""
        def f():
            if source:
                self.fallback[cid] = source
            else:
                self.fallback.pop(cid, None)
        return self._update(f)

    def set_config(self, entries) -> bool:
        """Replace the configured (rtsp) cameras (settings reload)."""
        return self._update(lambda: setattr(self, "_config", list(entries)))

    def set_policy(self, prefer: str, exclude=()) -> bool:
        if prefer not in ("mqtt", "direct"):
            raise ValueError('prefer must be "mqtt" or "direct"')

        def f():
            self.prefer = prefer
            self.exclude = {str(x).strip().lower() for x in exclude}
        return self._update(f)

    def set_source(self, kind: str, entries) -> bool:
        if kind not in self._sources:
            raise ValueError(kind)
        return self._update(lambda: self._sources.__setitem__(kind, {e.id: e for e in entries}))

    def _update(self, mutate) -> bool:
        with self._lock:
            mutate()
            merged = self._merge()
            changed = merged != self._merged or [e.note for e in merged] != [e.note for e in self._merged]
            self._merged = merged
        if changed and self.on_change:
            self.on_change(list(merged))
        return changed

    def entries(self) -> list[Entry]:
        with self._lock:
            return list(self._merged)

    def get(self, cam_id: str) -> Entry | None:
        with self._lock:
            for e in self._merged:
                if e.id == cam_id:
                    return e
        return None

    def count(self, kind: str) -> int:
        with self._lock:
            return len(self._sources.get(kind, {}))
