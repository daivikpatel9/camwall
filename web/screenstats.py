"""Playback reports from wall screens (POST /api/health/screen), kept in memory
for the Health page. Every field is validated and clamped: the endpoint is
open (wall screens do not log in), so nothing a page sends is trusted.

  ScreenStats().report(data, ip)    raises ValueError on a malformed report
  ScreenStats().snapshot()          screens heard from in the last 60 s

Stdlib only, thread-safe, unit tested (tests/test_screenstats.py).
"""
import math
import re
import threading
import time

CAM_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
MAX_SCREENS = 64
MAX_TILES = 32
STALE = 60.0            # seconds without a report -> left out of snapshot() (and forgotten)
HISTORY_SECONDS = 600.0
HISTORY_POINTS = 150

# tile number fields -> (low, high)
TILE_NUMS = {
    "w": (0, 16384), "h": (0, 16384), "fps": (0, 1000), "kbps": (0, 1e7), "lost": (0, 1e12),
    "lost_pct": (0, 100), "jitter_ms": (0, 1e6), "jb_delay_ms": (0, 1e6), "dropped": (0, 1e12),
    "decoded": (0, 1e12), "freezes": (0, 1e9), "freeze_s": (0, 1e9), "nack": (0, 1e12), "pli": (0, 1e12),
    "rtt_ms": (0, 1e6),
}
PAGE_NUMS = {"mem_gb": (0, 4096), "cores": (0, 4096), "long_frames": (0, 1e9), "max_frame_gap_ms": (0, 1e7)}
CANDIDATE_TYPES = ("host", "srflx", "prflx", "relay")


def _num(v, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    if not math.isfinite(v):
        return None
    v = min(hi, max(lo, v))
    return int(v) if v.is_integer() and abs(v) < 2 ** 53 else round(v, 3)


def _text(v, n):
    if not isinstance(v, str):
        return None
    v = "".join(ch for ch in v if ch.isprintable()).strip()
    return v[:n] or None


def clean_report(data):
    """Validated copy of a ScreenReport; ValueError if unusable."""
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    peer = data.get("peer")
    if not isinstance(peer, str) or not (0 < len(peer) <= 128) or not peer.isprintable():
        raise ValueError("peer must be a non-empty string (max 128)")
    out = {"peer": peer, "display": _text(data.get("display"), 40), "device": _text(data.get("device"), 64),
           "ua": _text(data.get("ua"), 300), "visible": data.get("visible") is not False}
    for k, (lo, hi) in PAGE_NUMS.items():
        out[k] = _num(data.get(k), lo, hi)
    tiles = data.get("tiles", [])
    if not isinstance(tiles, list):
        raise ValueError("tiles must be a list")
    clean = []
    seen = set()
    for t in tiles[:MAX_TILES]:
        if not isinstance(t, dict):
            continue
        cam = t.get("cam")
        if not isinstance(cam, str) or not CAM_ID.match(cam) or cam in seen:
            continue
        seen.add(cam)
        ct = {"cam": cam}
        for k, (lo, hi) in TILE_NUMS.items():
            ct[k] = _num(t.get(k), lo, hi)
        ct["decoder"] = _text(t.get("decoder"), 60)
        cand = t.get("cand")
        ct["cand"] = cand if cand in CANDIDATE_TYPES else None
        clean.append(ct)
    out["tiles"] = clean
    return out


class ScreenStats:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.Lock()
        self.screens = {}        # peer -> {"report": dict, "ip": str, "t": float}
        self.history = {}        # (peer, cam) -> {"t": [], "fps": [], "kbps": [], "lost_pct": []}

    def report(self, data, ip=None):
        r = clean_report(data)
        now = self.clock()
        with self.lock:
            self._expire_locked(now)
            peer = r["peer"]
            if peer not in self.screens and len(self.screens) >= MAX_SCREENS:
                oldest = min(self.screens, key=lambda p: self.screens[p]["t"])
                self._forget_locked(oldest)
            self.screens[peer] = {"report": r, "ip": _text(ip, 64), "t": now}
            for t in r["tiles"]:
                h = self.history.setdefault((peer, t["cam"]), {"t": [], "fps": [], "kbps": [], "lost_pct": []})
                h["t"].append(round(now, 1))
                for k in ("fps", "kbps", "lost_pct"):
                    h[k].append(t.get(k))
                while h["t"] and (len(h["t"]) > HISTORY_POINTS or now - h["t"][0] > HISTORY_SECONDS):
                    for k in h:
                        h[k].pop(0)
        return {"ok": True, "every": 5}

    def _forget_locked(self, peer):
        self.screens.pop(peer, None)
        for key in [k for k in self.history if k[0] == peer]:
            del self.history[key]

    def _expire_locked(self, now):
        for peer in [p for p, s in self.screens.items() if now - s["t"] > STALE]:
            self._forget_locked(peer)

    def snapshot(self):
        now = self.clock()
        out = []
        with self.lock:
            self._expire_locked(now)
            for peer, s in sorted(self.screens.items(), key=lambda kv: -kv[1]["t"]):
                r = s["report"]
                item = {k: r[k] for k in ("peer", "display", "device", "ua", "visible", "mem_gb", "cores",
                                          "long_frames", "max_frame_gap_ms")}
                item["ip"] = s["ip"]
                item["age_s"] = round(now - s["t"], 1)
                tiles = []
                for t in r["tiles"]:
                    h = self.history.get((peer, t["cam"])) or {"t": [], "fps": [], "kbps": [], "lost_pct": []}
                    tiles.append(dict(t, history={k: list(v) for k, v in h.items()}))
                item["tiles"] = tiles
                out.append(item)
        return out
