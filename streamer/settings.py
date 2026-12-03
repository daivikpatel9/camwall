"""camwall settings: <data>/settings.json (written by the web service's admin
UI), validated and normalised for the streamer. Pure Python, unit tested.

  {"version": 1,
   "cameras": [{"id", "name", "url", "codec", "max_bitrate", "fps", "on_demand", "idle_stop_seconds",
                "still_source", "still_seconds", "snapshot_url"}],
   "stills":  {"live_sample_seconds", "http_seconds"},
   "mqtt":    {"enabled", "host", "port", "username", "password", "discovery_prefix", "base_topic"},
   "ring":    {"mqtt", "mqtt_topic", "rtsp_host", "rtsp_port", "rtsp_user", "rtsp_password", "direct",
               "prefer", "idle_stop_seconds", "snapshot_seconds", "battery_snapshot_seconds", "exclude",
               "webrtc_feedback", ...},
   "encoder": {"mode", "element", "bits_per_pixel", "min_height", "min_fps", "min_bitrate",
               "start_bitrate", "max_bitrate", "smooth_mitigation", "va_memory"}}

null, "" and a missing key all mean "use the default". Validation errors are
reported per field ({"path": "cameras[2].url", "message": ...}); a file with
any error is not applied at all (the last good settings stay in effect).
Values the admin UI lets through but that need adjusting (a URL-shaped Ring
video host, a too-short Ring snapshot interval, a malformed encoder element
name) are fixed up and reported as warnings ({"path", "message", "level":
"warning"}), which do not block the file: whatever the web service writes must
be applied. Messages never contain secret values.

Until settings.json exists (the web service creates it on its first start,
migrating the old config.toml tables), the same validator is applied to the
legacy tables of config.toml ([[camera]], [mqtt], [ring], [encoder]).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from urllib.parse import urlsplit

from manager import RING_DEFAULTS, RingConfigError, parse_ring_config
from stills import STILL_DEFAULTS, STILL_SOURCES

log = logging.getLogger("camwall")

VERSION = 1
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DEFAULT_ENCODER_ELEMENT = {"va": "vah264lpenc", "software": "x264enc"}
ENCODER_DEFAULTS = {
    "mode": "va", "element": "", "bits_per_pixel": 0.08, "min_height": 180, "min_fps": 5.0,
    "min_bitrate": 60_000, "start_bitrate": 1_000_000, "max_bitrate": 8_000_000,
    "smooth_mitigation": True, "va_memory": False, "stall_seconds": 10.0, "rtsp_latency_ms": 200,
}


def _unset(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


class _V:
    """Collects errors while reading values."""

    def __init__(self):
        self.errors: list[dict] = []

    def err(self, path, message):
        self.errors.append({"path": path, "message": message})

    def warn(self, path, message):
        """Not fatal: the value was adjusted and the file is still applied."""
        self.errors.append({"path": path, "message": message, "level": "warning"})


    def num(self, obj, key, path, default, *, integer=False, lo=None, hi=None, lo_open=False):
        v = obj.get(key) if isinstance(obj, dict) else None
        if _unset(v):
            return default
        if isinstance(v, bool) or not isinstance(v, (int, float)) or (integer and isinstance(v, float) and not v.is_integer()):
            self.err(path, "must be a whole number" if integer else "must be a number")
            return default
        if (lo is not None and (v <= lo if lo_open else v < lo)) or (hi is not None and v > hi):
            rng = (f"greater than {lo}" if lo_open else f"at least {lo}") if lo is not None else ""
            if hi is not None:
                rng = (rng + " and " if rng else "") + f"at most {hi}"
            self.err(path, f"must be {rng}")
            return default
        return int(v) if integer else float(v)

    def boolean(self, obj, key, path, default):
        v = obj.get(key) if isinstance(obj, dict) else None
        if v is None:
            return default
        if not isinstance(v, bool):
            self.err(path, "must be true or false")
            return default
        return v

    def string(self, obj, key, path, default=""):
        v = obj.get(key) if isinstance(obj, dict) else None
        if v is None:
            return default
        if not isinstance(v, str):
            self.err(path, "must be text")
            return default
        return v.strip() or default

    def table(self, s, key):
        v = s.get(key)
        if v is None:
            return {}
        if not isinstance(v, dict):
            self.err(key, "must be an object")
            return {}
        return v


def fatal(errors) -> list[dict]:
    return [e for e in errors if e.get("level") != "warning"]


def _rtsp_scheme_lower(url: str) -> str:
    """rtspsrc only knows lower-case schemes; the admin UI accepts RTSP://."""
    for s in ("rtsps://", "rtsp://"):
        if url[:len(s)].lower() == s:
            return s + url[len(s):]
    return url


def _host_only(v: _V, r: dict) -> None:
    """[ring] rtsp_host is a bare host name/IP. The admin UI's free-text field
    may hold "rtsp://host:8554/x", "user@host" or "host:8554": keep the host
    (and the port, when rtsp_port is not set) and warn."""
    raw = r.get("rtsp_host")
    if not isinstance(raw, str) or not raw.strip():
        return
    h = raw.strip()
    port = None
    if "://" in h:
        try:
            u = urlsplit(h)
            h, port = (u.hostname or ""), u.port
        except ValueError:
            h = ""
    else:
        h = h.rsplit("@", 1)[-1].split("/", 1)[0]
        if h.count(":") == 1:                       # host:port (not IPv6)
            h, p = h.split(":")
            port = int(p) if p.isdigit() and 0 < int(p) < 65536 else None
        h = h.strip("[]")
    if h == raw.strip():
        return
    if not h:
        v.err("ring.rtsp_host", "must be a host name or IP address, e.g. 192.168.1.10")
        r.pop("rtsp_host", None)
        return
    r["rtsp_host"] = h
    if port and _unset(r.get("rtsp_port")):
        r["rtsp_port"] = port
    v.warn("ring.rtsp_host", f"using host '{h}'" + (f" and port {port}" if port else "")
           + " (enter only the host name or IP address)")


def _cameras(v: _V, cams) -> list[dict]:
    out = []
    if cams is None:
        return out
    if not isinstance(cams, list):
        v.err("cameras", "must be a list")
        return out
    seen = set()
    for i, c in enumerate(cams):
        p = f"cameras[{i}]"
        if not isinstance(c, dict):
            v.err(p, "must be an object")
            continue
        n_err = len(v.errors)
        cid = c.get("id")
        if not isinstance(cid, str) or not ID_RE.match(cid):
            v.err(f"{p}.id", "use 1-64 letters, digits, '-' or '_'")
            cid = None
        elif cid in seen:
            v.err(f"{p}.id", f"another camera already has the id '{cid}'")
        seen.add(cid)
        url = c.get("url")
        if isinstance(url, str):
            url = _rtsp_scheme_lower(url.strip())
        if not isinstance(url, str) or not url.startswith(("rtsp://", "rtsps://")):
            v.err(f"{p}.url", "must start with rtsp:// (or rtsps://)")
            url = None
        codec = c.get("codec")
        codec = "auto" if _unset(codec) else codec
        if codec not in ("auto", "h264", "h265"):
            v.err(f"{p}.codec", 'must be "auto", "h264" or "h265"')
        mb = v.num(c, "max_bitrate", f"{p}.max_bitrate", None, integer=True, lo=10_000)
        fps = v.num(c, "fps", f"{p}.fps", None, lo=0, lo_open=True, hi=240)
        od = v.boolean(c, "on_demand", f"{p}.on_demand", False)
        idle = v.num(c, "idle_stop_seconds", f"{p}.idle_stop_seconds", 20.0, lo=0, hi=86400)
        still = _camera_still(v, c, p)
        name = c.get("name")
        if name is not None and not isinstance(name, str):
            v.err(f"{p}.name", "must be text")
            name = None
        if len(v.errors) > n_err:
            continue
        out.append({"id": cid, "name": (name or "").strip() or cid, "url": url.strip(), "codec": codec,
                    "max_bitrate": mb, "fps": fps, "on_demand": od, "idle_stop_seconds": idle, **still})
    return out


def _camera_still(v: _V, c: dict, p: str) -> dict:
    """still_source / still_seconds / snapshot_url (same rules as web/settings.py)."""
    src = c.get("still_source")
    src = "auto" if _unset(src) else src
    if src not in STILL_SOURCES:
        v.err(f"{p}.still_source", "must be auto, live, http or off")
        src = "auto"
    secs = v.num(c, "still_seconds", f"{p}.still_seconds", None, integer=True, lo=0, hi=86400)
    if secs is not None and 0 < secs < 10:
        v.err(f"{p}.still_seconds", "use 0 (off) or at least 10 seconds")
        secs = None
    url = c.get("snapshot_url")
    url = "" if _unset(url) else url
    if not isinstance(url, str) or len(url) > 1000 or not (
            url == "" or url.strip().lower() == "reolink" or url.strip().lower().startswith(("http://", "https://"))):
        v.err(f"{p}.snapshot_url", 'must be an http:// or https:// address, "reolink" or empty')
        url = ""
    return {"still_source": src, "still_seconds": secs, "snapshot_url": url.strip()}


def _stills(v: _V, t: dict) -> dict:
    out = dict(STILL_DEFAULTS)
    out.pop("ring_passive_seconds", None)          # that one lives in [ring] passive_snapshot_seconds
    for k, lo in (("live_sample_seconds", 2), ("http_seconds", 10)):
        val = v.num(t, k, f"stills.{k}", out[k], integer=True, lo=0, hi=86400)
        if 0 < val < lo:
            v.err(f"stills.{k}", f"use 0 (off) or at least {lo} seconds")
            val = out[k]
        out[k] = val
    for k in sorted(set(t) - set(out)):
        v.err(f"stills.{k}", "unknown setting")
    return out


def _mqtt(v: _V, m: dict) -> dict:
    out = {"enabled": v.boolean(m, "enabled", "mqtt.enabled", False),
           "host": v.string(m, "host", "mqtt.host"),
           "port": v.num(m, "port", "mqtt.port", 1883, integer=True, lo=1, hi=65535),
           "username": v.string(m, "username", "mqtt.username") or None,
           "password": (m.get("password") if isinstance(m.get("password"), str) and m.get("password") else None)}
    if m.get("password") is not None and not isinstance(m.get("password"), str):
        v.err("mqtt.password", "must be text")
    for k in ("discovery_prefix", "base_topic"):      # used by the web service only
        v.string(m, k, f"mqtt.{k}")
    return out


def _ring(v: _V, r: dict) -> dict:
    r = dict(r)
    _host_only(v, r)
    # The admin UI accepts any interval; too-short ones would hammer Ring's
    # servers (or drain batteries): raise them instead of rejecting the file.
    for k, least in (("snapshot_seconds", 30), ("battery_snapshot_seconds", 600), ("passive_snapshot_seconds", 60)):
        val = r.get(k)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and 0 < val < least:
            r[k] = least
            v.warn(f"ring.{k}", f"{val:g} s is too short; using {least} s (0 = off)")
    clean = {k: val for k, val in r.items() if not _unset(val)}
    unknown = sorted(set(clean) - set(RING_DEFAULTS))
    for k in unknown:
        v.err(f"ring.{k}", "unknown setting")
        clean.pop(k)
    # report every bad key, not only the first one parse_ring_config finds
    good = {}
    for k, val in clean.items():
        try:
            parse_ring_config({"ring": {k: val}})
            good[k] = val
        except RingConfigError as e:
            v.err(f"ring.{k}", re.sub(r"^\[ring\] \w+ ", "", str(e)))
    try:
        return parse_ring_config({"ring": good})
    except RingConfigError as e:
        v.err("ring", str(e))
        return parse_ring_config({})


def _encoder(v: _V, e: dict) -> dict:
    d = ENCODER_DEFAULTS
    mode = e.get("mode")
    mode = "va" if _unset(mode) else mode
    if mode not in ("va", "software"):
        v.err("encoder.mode", 'must be "va" or "software"')
        mode = "va"
    element = v.string(e, "element", "encoder.element") or DEFAULT_ENCODER_ELEMENT[mode]
    if not re.match(r"^[A-Za-z0-9_-]{1,64}$", element):
        v.warn("encoder.element", f"not a GStreamer element name; using {DEFAULT_ENCODER_ELEMENT[mode]}")
        element = DEFAULT_ENCODER_ELEMENT[mode]
    out = {
        "mode": mode, "element": element,
        "bits_per_pixel": v.num(e, "bits_per_pixel", "encoder.bits_per_pixel", d["bits_per_pixel"], lo=0.005, hi=1.0),
        "min_height": v.num(e, "min_height", "encoder.min_height", d["min_height"], integer=True, lo=16, hi=4320),
        "min_fps": v.num(e, "min_fps", "encoder.min_fps", d["min_fps"], lo=0.5, hi=120),
        "min_bitrate": v.num(e, "min_bitrate", "encoder.min_bitrate", d["min_bitrate"], integer=True, lo=10_000),
        "start_bitrate": v.num(e, "start_bitrate", "encoder.start_bitrate", d["start_bitrate"], integer=True, lo=10_000),
        "max_bitrate": v.num(e, "max_bitrate", "encoder.max_bitrate", d["max_bitrate"], integer=True, lo=10_000,
                             hi=200_000_000),
        "smooth_mitigation": v.boolean(e, "smooth_mitigation", "encoder.smooth_mitigation", True),
        "va_memory": v.boolean(e, "va_memory", "encoder.va_memory", False),
        "stall_seconds": v.num(e, "stall_seconds", "encoder.stall_seconds", d["stall_seconds"], lo=2, hi=600),
        "rtsp_latency_ms": v.num(e, "rtsp_latency_ms", "encoder.rtsp_latency_ms", d["rtsp_latency_ms"],
                                 integer=True, lo=0, hi=10_000),
    }
    if not (out["min_bitrate"] <= out["start_bitrate"] <= out["max_bitrate"]):     # as web/settings.py
        v.err("encoder.start_bitrate", "need min_bitrate <= start_bitrate <= max_bitrate (bit/s)")
    return out


def normalize(s) -> tuple[dict | None, list[dict]]:
    """settings dict -> (parts, errors). parts = {"cameras", "mqtt", "mqtt_settings",
    "ring", "encoder", "ring_mqtt_inactive"}; "mqtt" is the broker connection
    for the Ring discovery client (None when MQTT is off or has no host)."""
    v = _V()
    if not isinstance(s, dict):
        return None, [{"path": "", "message": "the settings file must hold a JSON object"}]
    ver = s.get("version")
    if ver is not None and ver != VERSION:
        v.err("version", f"unsupported settings version {ver!r} (this camwall understands {VERSION})")
    cams = _cameras(v, s.get("cameras"))
    m = _mqtt(v, v.table(s, "mqtt"))
    ring = _ring(v, v.table(s, "ring"))
    enc = _encoder(v, v.table(s, "encoder"))
    st = _stills(v, v.table(s, "stills"))
    conn = None
    inactive = None
    if m["enabled"] and m["host"]:
        conn = {k: m[k] for k in ("host", "port", "username", "password")}
    if ring["mqtt"] and conn is None:
        inactive = ("Home Assistant MQTT is turned off" if not m["enabled"] else "no MQTT broker host set")
    parts = {"cameras": cams, "mqtt": conn, "mqtt_settings": m, "ring": ring, "encoder": enc, "stills": st,
             "ring_mqtt_inactive": inactive}
    return parts, v.errors


def from_toml(raw: dict) -> dict:
    """Legacy config.toml tables -> a settings dict (same validation applies)."""
    s = {"version": VERSION, "cameras": raw.get("camera", []), "encoder": raw.get("encoder", {}),
         "ring": raw.get("ring", {})}
    m = raw.get("mqtt")
    if isinstance(m, dict):
        s["mqtt"] = dict(m, enabled=bool(str(m.get("host") or "").strip()))
    elif m is not None:
        s["mqtt"] = m
    return s


def defaults() -> dict:
    parts, _ = normalize({})
    return parts


class SettingsSource:
    """Watches <data>/settings.json. ``check()`` returns new parts to apply, or
    None when nothing changed or the file is invalid (errors kept in
    ``errors``; the last good parts stay ``current``). While the file does not
    exist, the config.toml fallback parts are used."""

    def __init__(self, path: str | None, fallback: dict, fallback_errors=()):
        self.path = path
        self.fallback = fallback
        self.fallback_errors = list(fallback_errors)
        self.lock = threading.Lock()
        self.current: dict | None = None
        self.applied_mtime: float | None = None
        self.errors: list[dict] = []
        self.restart_required = False
        self._seen = object()
        self._warned: set = set()
        self.source = None          # "settings" | "config"

    def _stat(self):
        if not self.path:
            return None
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size, st.st_mtime)
        except OSError:
            return None

    def check(self, force: bool = False) -> dict | None:
        with self.lock:
            st = self._stat()
            sig = st[:2] if st else None
            if not force and sig == self._seen:
                return None
            self._seen = sig
            if st is None:
                new, mtime, errors, source = self.fallback, None, list(self.fallback_errors), "config"
            else:
                try:
                    with open(self.path, "rb") as f:
                        raw = json.loads(f.read().decode("utf-8-sig"))
                    new, errors = normalize(raw)
                except (OSError, ValueError, UnicodeDecodeError) as e:
                    new, errors = None, [{"path": "", "message": f"cannot read the settings file: "
                                                                  f"{type(e).__name__}"}]
                mtime, source = st[2], "settings"
                if fatal(errors):
                    self.errors = errors
                    bad = fatal(errors)
                    log.error("settings: %s has %d problem(s); keeping the previous settings: %s",
                              os.path.basename(self.path), len(bad),
                              "; ".join(f"{x['path'] or '(file)'}: {x['message']}" for x in bad[:5]))
                    if self.current is None:          # nothing good yet: start from the fallback
                        self.current, self.source = self.fallback, "config"
                        return self.current
                    return None
            for x in errors:
                if x.get("level") == "warning" and (sig, x["path"]) not in self._warned:
                    self._warned.add((sig, x["path"]))
                    log.warning("settings: %s: %s", x["path"], x["message"])
            if source != self.source:
                log.info("settings: using %s", "the settings file " + os.path.basename(self.path)
                         if source == "settings" else "the config file tables (no settings file yet)")
            self.errors = errors
            self.applied_mtime = mtime
            self.source = source
            if new == self.current:
                return None
            self.current = new
            return new

    def status(self) -> dict:
        with self.lock:
            return {"applied_version_mtime": self.applied_mtime, "restart_required": self.restart_required,
                    "errors": list(self.errors)}
