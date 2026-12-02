"""Camwall settings store: CAMWALL_DATA/settings.json (cameras, MQTT, Ring,
encoder). The web service is its only writer; the streamer reads it.

Secrets (camera URL passwords, MQTT and Ring RTSP passwords) never leave the
server once saved: redact() blanks them for the UI, and merge_secrets() keeps
the stored value when the UI sends a blank password or a URL with "***".
"""
import copy
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse

VERSION = 1
CAMERA_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
TOPIC = re.compile(r"^[A-Za-z0-9_\-/]{1,100}$")
ELEMENT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
HOSTNAME = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9_.-]{0,251}[A-Za-z0-9])?$")
MASK = "***"


def _bare_host(h):
    """A host name or IP address only (IPv6 without brackets or with them)."""
    if HOSTNAME.match(h):
        return True
    try:
        ipaddress.IPv6Address(h[1:-1] if h.startswith("[") and h.endswith("]") else h)
        return True
    except ValueError:
        return False

DEFAULTS = {
    "version": VERSION,
    "cameras": [],
    "mqtt": {"enabled": False, "host": "", "port": 1883, "username": "", "password": "",
             "discovery_prefix": "homeassistant", "base_topic": "camwall"},
    "ring": {"mqtt": False, "mqtt_topic": "ring", "rtsp_host": "", "rtsp_port": None, "rtsp_user": "",
             "rtsp_password": "", "direct": False, "prefer": "mqtt", "idle_stop_seconds": 20,
             "snapshot_seconds": 60, "battery_snapshot_seconds": 0, "exclude": []},
    "encoder": {"mode": "va", "element": "", "bits_per_pixel": 0.08, "min_height": 180, "min_fps": 5,
                "min_bitrate": 60000, "start_bitrate": 1000000, "max_bitrate": 8000000,
                "smooth_mitigation": True, "va_memory": True},
}
CAMERA_DEFAULTS = {"codec": "auto", "max_bitrate": None, "fps": None, "on_demand": False, "idle_stop_seconds": None}
SECRET_FIELDS = {"mqtt": ["password"], "ring": ["rtsp_password"]}
LEGACY_TABLES = ("camera", "mqtt", "ring", "encoder")


# ------------------------------------------------------------------ URLs
URL_RE = re.compile(r"^(rtsps?)://(?:([^:@/]*)(?::([^@/]*))?@)?([^:/?#@]+|\[[^\]]+\])(?::(\d+))?(/[^#]*)?$", re.I)


def split_url(url):
    """(scheme, user, password, host, port, path) or None."""
    m = URL_RE.match(url or "")
    return m.groups() if m else None


def mask_url(url):
    """The URL with its password replaced by ***."""
    parts = split_url(url)
    if not parts or parts[2] is None or parts[2] == "":
        return url
    scheme, user, _pw, host, port, path = parts
    return f"{scheme}://{user or ''}:{MASK}@{host}" + (f":{port}" if port else "") + (path or "")


def with_password(url, password):
    """Replace the URL's password (used to restore *** from the stored URL)."""
    parts = split_url(url)
    if not parts:
        return url
    scheme, user, _pw, host, port, path = parts
    auth = (user or "") + (":" + password if password else "")
    return f"{scheme}://" + (auth + "@" if auth else "") + host + (f":{port}" if port else "") + (path or "")


def stored_password(url):
    parts = split_url(url)
    return parts[2] if parts and parts[2] else ""


# ------------------------------------------------------------------ migration
def from_config(cfg):
    """Settings built from the legacy config tables ([[camera]], [mqtt], ...)."""
    s = copy.deepcopy(DEFAULTS)
    for c in cfg.get("camera", []) or []:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        cam = {"id": str(c["id"]), "name": str(c.get("name") or c["id"]), "url": str(c.get("url") or "")}
        for k, v in CAMERA_DEFAULTS.items():
            cam[k] = c.get(k, v)
        s["cameras"].append(cam)
    m = cfg.get("mqtt")
    if isinstance(m, dict):
        s["mqtt"].update({k: m[k] for k in s["mqtt"] if k in m})
        s["mqtt"]["enabled"] = bool(m.get("enabled", bool(m.get("host"))))
    for table in ("ring", "encoder"):
        t = cfg.get(table)
        if isinstance(t, dict):
            s[table].update({k: t[k] for k in s[table] if k in t})
    return s


# ------------------------------------------------------------------ validation
class Errors(list):
    def add(self, path, message):
        self.append({"path": path, "message": message})


def _bool(errs, path, v):
    if not isinstance(v, bool):
        errs.add(path, "must be true or false")
    return bool(v)


def _int(errs, path, v, lo, hi, optional=False):
    if optional and v in (None, ""):
        return None
    if isinstance(v, str) and v.strip().lstrip("-").isdigit():
        v = int(v.strip())
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
        errs.add(path, f"must be a whole number from {lo} to {hi}")
        return None
    return v


def _num(errs, path, v, lo, hi):
    try:
        f = float(v)
    except (TypeError, ValueError):
        f = None
    if f is None or isinstance(v, bool) or not lo <= f <= hi:
        errs.add(path, f"must be a number from {lo} to {hi}")
        return None
    return f


def _str(errs, path, v, maxlen=200, required=False):
    if v is None:
        v = ""
    if not isinstance(v, str) or len(v) > maxlen:
        errs.add(path, f"must be text (max {maxlen} characters)")
        return ""
    if required and not v.strip():
        errs.add(path, "is required")
    return v.strip() if path.endswith(("host", "name", "element", "topic", "prefix", "user", "username")) else v


def validate(s):
    """Normalized copy of settings and a list of {path, message} errors."""
    errs = Errors()
    out = copy.deepcopy(DEFAULTS)
    if not isinstance(s, dict):
        errs.add("", "settings must be an object")
        return out, errs
    cams = s.get("cameras", [])
    if not isinstance(cams, list):
        errs.add("cameras", "must be a list")
        cams = []
    seen = set()
    for i, c in enumerate(cams):
        p = f"cameras[{i}]"
        if not isinstance(c, dict):
            errs.add(p, "must be an object")
            continue
        cam = dict(CAMERA_DEFAULTS)
        cid = c.get("id")
        if not isinstance(cid, str) or not CAMERA_ID.match(cid):
            errs.add(p + ".id", "use 1-40 letters, digits, - or _")
        elif cid in seen:
            errs.add(p + ".id", "is already used by another camera")
        seen.add(cid)
        cam["id"] = cid if isinstance(cid, str) else ""
        cam["name"] = _str(errs, p + ".name", c.get("name") or cid, 60) or cam["id"]
        url = c.get("url")
        if not isinstance(url, str) or not split_url(url.strip()):
            errs.add(p + ".url", "must be an address like rtsp://user:password@host:554/path")
            url = url if isinstance(url, str) else ""
        cam["url"] = url.strip()
        m = re.match(r"^(rtsps?)://", cam["url"], re.I)
        if m:   # RTSP://... -> rtsp://...
            cam["url"] = m.group(1).lower() + cam["url"][len(m.group(1)):]
        codec = c.get("codec", "auto")
        if codec not in ("auto", "h264", "h265"):
            errs.add(p + ".codec", "must be auto, h264 or h265")
        cam["codec"] = codec
        cam["max_bitrate"] = _int(errs, p + ".max_bitrate", c.get("max_bitrate"), 50000, 100000000, True)
        cam["fps"] = _int(errs, p + ".fps", c.get("fps"), 1, 60, True)
        cam["on_demand"] = _bool(errs, p + ".on_demand", c.get("on_demand", False))
        cam["idle_stop_seconds"] = _int(errs, p + ".idle_stop_seconds", c.get("idle_stop_seconds"), 0, 3600, True)
        out["cameras"].append(cam)

    m, om = s.get("mqtt") or {}, out["mqtt"]
    om["enabled"] = _bool(errs, "mqtt.enabled", m.get("enabled", False))
    om["host"] = _str(errs, "mqtt.host", m.get("host"), 253, required=om["enabled"])
    om["port"] = _int(errs, "mqtt.port", m.get("port", 1883), 1, 65535) or 1883
    om["username"] = _str(errs, "mqtt.username", m.get("username"), 200)
    om["password"] = _str(errs, "mqtt.password", m.get("password"), 500)
    for k in ("discovery_prefix", "base_topic"):
        v = _str(errs, "mqtt." + k, m.get(k, DEFAULTS["mqtt"][k]), 100, required=True)
        if v and not TOPIC.match(v):
            errs.add("mqtt." + k, "use letters, digits, -, _ and /")
        om[k] = v.strip("/")

    r, orr = s.get("ring") or {}, out["ring"]
    orr["mqtt"] = _bool(errs, "ring.mqtt", r.get("mqtt", False))
    orr["direct"] = _bool(errs, "ring.direct", r.get("direct", False))
    orr["mqtt_topic"] = _str(errs, "ring.mqtt_topic", r.get("mqtt_topic", "ring"), 100) or "ring"
    if not TOPIC.match(orr["mqtt_topic"]):
        errs.add("ring.mqtt_topic", "use only letters, digits, -, _ and / (no spaces, + or #)")
    orr["rtsp_host"] = _str(errs, "ring.rtsp_host", r.get("rtsp_host"), 253)
    if orr["rtsp_host"] and not _bare_host(orr["rtsp_host"]):
        errs.add("ring.rtsp_host", "enter only a host name or IP address, without rtsp://, a path, a user "
                                   "or a :port (the port has its own field)")
    orr["rtsp_port"] = _int(errs, "ring.rtsp_port", r.get("rtsp_port"), 1, 65535, True)
    orr["rtsp_user"] = _str(errs, "ring.rtsp_user", r.get("rtsp_user"), 200)
    orr["rtsp_password"] = _str(errs, "ring.rtsp_password", r.get("rtsp_password"), 500)
    prefer = r.get("prefer", "mqtt")
    if prefer not in ("mqtt", "direct"):
        errs.add("ring.prefer", "must be mqtt or direct")
    orr["prefer"] = prefer
    orr["idle_stop_seconds"] = _int(errs, "ring.idle_stop_seconds", r.get("idle_stop_seconds", 20), 0, 3600)
    orr["snapshot_seconds"] = _int(errs, "ring.snapshot_seconds", r.get("snapshot_seconds", 60), 0, 86400)
    if orr["snapshot_seconds"] and orr["snapshot_seconds"] < 30:
        errs.add("ring.snapshot_seconds", "use 0 (off) or at least 30 seconds")
    orr["battery_snapshot_seconds"] = _int(errs, "ring.battery_snapshot_seconds", r.get("battery_snapshot_seconds", 0), 0, 86400)
    if orr["battery_snapshot_seconds"] and orr["battery_snapshot_seconds"] < 600:
        errs.add("ring.battery_snapshot_seconds", "use 0 (one picture only) or at least 600 seconds: each picture wakes the camera")
    ex = r.get("exclude", [])
    if not isinstance(ex, list) or not all(isinstance(x, str) and len(x) <= 100 for x in ex):
        errs.add("ring.exclude", "must be a list of camera ids or names")
        ex = []
    orr["exclude"] = ex

    e, oe = s.get("encoder") or {}, out["encoder"]
    mode = e.get("mode", "va")
    if mode not in ("va", "software"):
        errs.add("encoder.mode", "must be va (hardware) or software")
    oe["mode"] = mode
    oe["element"] = _str(errs, "encoder.element", e.get("element"), 100)
    if oe["element"] and not ELEMENT.match(oe["element"]):
        errs.add("encoder.element", "enter a GStreamer element name such as vah264lpenc or vah264enc (letters, digits, - and _)")
    oe["bits_per_pixel"] = _num(errs, "encoder.bits_per_pixel", e.get("bits_per_pixel", 0.08), 0.01, 0.5)
    oe["min_height"] = _int(errs, "encoder.min_height", e.get("min_height", 180), 90, 2160)
    oe["min_fps"] = _int(errs, "encoder.min_fps", e.get("min_fps", 5), 1, 60)
    for k, lo, hi in (("min_bitrate", 10000, 50000000), ("start_bitrate", 50000, 100000000), ("max_bitrate", 50000, 200000000)):
        oe[k] = _int(errs, "encoder." + k, e.get(k, DEFAULTS["encoder"][k]), lo, hi)
    if all(isinstance(oe[k], int) for k in ("min_bitrate", "start_bitrate", "max_bitrate")):
        if not oe["min_bitrate"] <= oe["start_bitrate"] <= oe["max_bitrate"]:
            errs.add("encoder.start_bitrate", "must be between the minimum and maximum bitrate")
    oe["smooth_mitigation"] = _bool(errs, "encoder.smooth_mitigation", e.get("smooth_mitigation", True))
    oe["va_memory"] = _bool(errs, "encoder.va_memory", e.get("va_memory", True))
    return out, errs


# ------------------------------------------------------------------ secrets
def redact(s):
    """Copy safe to send to the admin UI: no passwords, masked camera URLs."""
    r = copy.deepcopy(s)
    for c in r.get("cameras", []):
        c["has_password"] = bool(stored_password(c.get("url", "")))
        c["url"] = mask_url(c.get("url", ""))
    for section, fields in SECRET_FIELDS.items():
        for f in fields:
            r[section]["has_" + f] = bool(r[section].get(f))
            r[section][f] = ""
    return r


def merge_secrets(new, old):
    """Blank passwords / *** in URLs mean "keep the stored one"."""
    olds = {c.get("id"): c for c in old.get("cameras", [])}
    for c in new.get("cameras", []) or []:
        if not isinstance(c, dict) or not isinstance(c.get("url"), str):
            continue
        parts = split_url(c["url"].strip())
        if parts and parts[2] == MASK:
            prev = olds.get(c.get("id"))
            c["url"] = with_password(c["url"].strip(), stored_password(prev["url"]) if prev else "")
    for section, fields in SECRET_FIELDS.items():
        sec = new.get(section)
        if isinstance(sec, dict):
            for f in fields:
                if sec.get(f) in (None, "") and not sec.get("clear_" + f):
                    sec[f] = old.get(section, {}).get(f, "")
                sec.pop("clear_" + f, None)
                sec.pop("has_" + f, None)
    for c in new.get("cameras", []) or []:
        if isinstance(c, dict):
            c.pop("has_password", None)
    return new


# ------------------------------------------------------------------ store
class Store:
    def __init__(self, path, log=print):
        self.path = path
        self.log = log
        self.lock = threading.Lock()
        self.data = copy.deepcopy(DEFAULTS)
        self.hooks = []          # called after every successful write (no args)

    def load(self, cfg):
        """Read settings.json; create it from legacy config tables (or defaults) if missing."""
        legacy = [t for t in LEGACY_TABLES if t in (cfg or {})]
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                data, errs = validate(raw)
                if errs:
                    self.log(f"settings: {len(errs)} invalid value(s) in {self.path.name} replaced by defaults: "
                             + "; ".join(f"{e['path']} {e['message']}" for e in errs[:5]))
                self.data = data
            except (OSError, ValueError) as e:
                self.log(f"settings: {self.path.name} unreadable ({e}); using defaults, file left untouched")
                self.data = copy.deepcopy(DEFAULTS)
                return
            if legacy:
                self.log("settings: config file still has [" + "], [".join(legacy)
                         + "]; they are ignored now (settings.json is the only source, edit them in the admin UI)")
            return
        data, errs = validate(from_config(cfg or {}))
        if errs:
            self.log("settings: some migrated values were invalid and replaced by defaults: "
                     + "; ".join(f"{e['path']} {e['message']}" for e in errs[:5]))
        self.data = data
        self._write()
        self.log("settings: created " + self.path.name + (" from the config file's [" + "], [".join(legacy) + "]"
                                                           if legacy else " with defaults"))

    def get(self):
        with self.lock:
            return copy.deepcopy(self.data)

    def update(self, patch):
        """Apply a partial update (whole sections). Returns (settings, errors)."""
        if not isinstance(patch, dict):
            return None, [{"path": "", "message": "body must be an object"}]
        with self.lock:
            new = copy.deepcopy(self.data)
            patch = copy.deepcopy(patch)
            merge_secrets(patch, self.data)
            for k in ("cameras", "mqtt", "ring", "encoder"):
                if k not in patch:
                    continue
                if k == "cameras":
                    new[k] = patch[k]
                elif isinstance(patch[k], dict):
                    new[k] = dict(new[k], **patch[k])
                else:
                    new[k] = patch[k]
            data, errs = validate(new)
            if errs:
                return None, errs
            try:
                self._write(data)   # memory follows the file only once it is saved
            except OSError as e:
                self.log(f"settings: cannot save {self.path.name}: {e}")
                return None, [{"path": "", "message": f"cannot save the settings file: {e.strerror or e}"}]
            self.data = data
        for h in list(self.hooks):
            try:
                h()
            except Exception as e:  # never fail a save because of a listener
                self.log(f"settings hook failed: {e}")
        return self.get(), []

    def _write(self, data=None):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data if data is None else data, f, indent=1)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        for attempt in range(20):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:
                # Windows only: the streamer may be reading the file this instant.
                if os.name != "nt" or attempt == 19:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                time.sleep(0.05)

    def mtime(self):
        try:
            return self.path.stat().st_mtime
        except OSError:
            return None
