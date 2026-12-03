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
             "snapshot_seconds": 60, "battery_snapshot_seconds": 0, "passive_snapshot_seconds": 120, "exclude": [],
             "stun_server": "stun://stun.kinesisvideo.us-east-1.amazonaws.com:443", "webrtc_feedback": True,
             "fallback": True,
             "fallback_after": 3, "wake_min_gap_seconds": 30, "battery_max_live_seconds_per_hour": 900,
             "cameras": {}},
    "encoder": {"mode": "va", "element": "", "bits_per_pixel": 0.08, "min_height": 180, "min_fps": 5,
                "min_bitrate": 60000, "start_bitrate": 1000000, "max_bitrate": 8000000,
                "smooth_mitigation": True, "va_memory": False},
    # stills (wall tiles are never blank): sample the live video every N s;
    # fetch an RTSP camera's snapshot address every N s while it is not live
    "stills": {"live_sample_seconds": 10, "http_seconds": 300},
}
RING_CAMERA_DEFAULTS = {"name": "", "always_on": False, "source": "auto", "snapshot_seconds": None,
                        "wake_min_gap_seconds": None, "max_live_seconds_per_hour": None}
CAMERA_DEFAULTS = {"codec": "auto", "max_bitrate": None, "fps": None, "on_demand": True, "idle_stop_seconds": None,
                   "still_source": "auto", "still_seconds": None, "snapshot_url": ""}
STILL_SOURCES = ("auto", "live", "http", "off")
HTTP_URL = re.compile(r"^(https?)://(?:([^:@/]*)(?::([^@/]*))?@)?([^:/?#@]+|\[[^\]]+\])(?::(\d+))?([/?][^#]*)?$", re.I)
SECRET_FIELDS = {"mqtt": ["password"], "ring": ["rtsp_password"]}
LEGACY_TABLES = ("camera", "mqtt", "ring", "encoder")


# ------------------------------------------------------------------ URLs
URL_RE = re.compile(r"^(rtsps?)://(?:([^:@/]*)(?::([^@/]*))?@)?([^:/?#@]+|\[[^\]]+\])(?::(\d+))?(/[^#]*)?$", re.I)


def split_url(url):
    """(scheme, user, password, host, port, path) or None. user and password
    are returned as they appear in the URL (percent-encoded)."""
    m = URL_RE.match(url or "")
    return m.groups() if m else None


_ENC_OK = re.compile(r"^(?:[A-Za-z0-9._~!$&'()*+,;=-]|%[0-9A-Fa-f]{2})*$")   # RFC 3986 userinfo part, no ":"
_HOSTPART = re.compile(r"^([^:/?#@\s\[\]]+|\[[0-9A-Fa-f:.]+\])(?::\d{1,5})?(?:[/?].*)?$", re.S)


def _enc_once(part):
    """A user or password segment -> percent-encoded exactly once: kept when
    it is already valid encoded text, else encoded (raw '@', '/', '#', '%',
    space ... typed or pasted as they are)."""
    if part is None or part == "" or part == MASK or _ENC_OK.match(part):
        return part
    return urllib.parse.quote(part, safe="")


def normalize_url(url):
    """rtsp://user:p@ss/w#rd@host:554/path (raw characters pasted from the
    camera's settings) -> rtsp://user:p%40ss%2Fw%23rd@host:554/path. The user
    info ends at the LAST '@' that is followed by a host; the user name at the
    FIRST ':'. Already-encoded URLs are returned unchanged."""
    if not isinstance(url, str):
        return url
    u = url.strip()
    m = re.match(r"^(rtsps?)://", u, re.I)
    sp = split_url(u)
    if not m or sp and "@" not in (sp[5] or "") and _ENC_OK.match(sp[1] or "") and _ENC_OK.match(
            (sp[2] or "").replace(MASK, "")):
        return u
    rest = u[m.end():]
    for i in range(len(rest) - 1, -1, -1):
        if rest[i] == "@" and _HOSTPART.match(rest[i + 1:]):
            userinfo, hostpart = rest[:i], rest[i + 1:]
            break
    else:
        return u
    user, sep, pw = userinfo.partition(":")
    auth = _enc_once(user) + (":" + _enc_once(pw) if sep else "")
    return f"{m.group(1).lower()}://{auth}@{hostpart}"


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


def normalize_snapshot_url(url):
    """'' | 'reolink' | http(s)://user:pass@host/path with the password
    percent-encoded exactly once (as camera URLs)."""
    if url is None:
        return ""
    if not isinstance(url, str):
        return url
    u = url.strip()
    if u.lower() == "reolink":
        return "reolink"
    m = re.match(r"^(https?)://", u, re.I)
    if not m:
        return u
    rest = u[m.end():]
    head = rest.split("?", 1)[0]          # '@' in the query (Reolink's password=...) is not user info
    for i in range(len(head) - 1, -1, -1):
        if head[i] == "@" and _HOSTPART.match(rest[i + 1:]):
            user, sep, pw = rest[:i].partition(":")
            auth = _enc_once(user) + (":" + _enc_once(pw) if sep else "")
            return f"{m.group(1).lower()}://{auth}@{rest[i + 1:]}"
    return f"{m.group(1).lower()}://{rest}"


def valid_snapshot_url(url):
    return url == "" or url == "reolink" or (isinstance(url, str) and len(url) <= 1000 and bool(HTTP_URL.match(url)))


def _split_http(url):
    m = HTTP_URL.match(url or "")
    return m.groups() if m else None


_QUERY_SECRET = re.compile(r"([?&](?:password|passwd|pwd|pass|token|key)=)([^&#]*)", re.I)


def _query_secrets(url):
    return {m.group(1).lower(): m.group(2) for m in _QUERY_SECRET.finditer(url or "")}


def mask_snapshot_url(url):
    url = _QUERY_SECRET.sub(lambda m: m.group(1) + (MASK if m.group(2) else ""), url or "")
    parts = _split_http(url)
    if not parts or not parts[2]:
        return url
    scheme, user, _pw, host, port, path = parts
    return f"{scheme}://{user or ''}:{MASK}@{host}" + (f":{port}" if port else "") + (path or "")


def snapshot_url_with_password(url, password):
    parts = _split_http(url)
    if not parts:
        return url
    scheme, user, _pw, host, port, path = parts
    auth = (user or "") + (":" + password if password else "")
    return f"{scheme}://" + (auth + "@" if auth else "") + host + (f":{port}" if port else "") + (path or "")


def snapshot_password(url):
    parts = _split_http(url)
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
        url = normalize_url(c.get("url"))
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
        cam["on_demand"] = _bool(errs, p + ".on_demand", c.get("on_demand", True))
        cam["idle_stop_seconds"] = _int(errs, p + ".idle_stop_seconds", c.get("idle_stop_seconds"), 0, 3600, True)
        src = c.get("still_source") or "auto"
        if src not in STILL_SOURCES:
            errs.add(p + ".still_source", "must be auto, live, http or off")
            src = "auto"
        cam["still_source"] = src
        cam["still_seconds"] = _int(errs, p + ".still_seconds", c.get("still_seconds"), 0, 86400, True)
        if cam["still_seconds"] and cam["still_seconds"] < 10:
            errs.add(p + ".still_seconds", "use 0 (off) or at least 10 seconds")
        cam["snapshot_url"] = normalize_snapshot_url(c.get("snapshot_url"))
        if not valid_snapshot_url(cam["snapshot_url"]):
            errs.add(p + ".snapshot_url", 'must be an http:// or https:// address, "reolink" or empty')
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
    orr["passive_snapshot_seconds"] = _int(errs, "ring.passive_snapshot_seconds",
                                           r.get("passive_snapshot_seconds", 120), 0, 86400)
    if orr["passive_snapshot_seconds"] and orr["passive_snapshot_seconds"] < 60:
        errs.add("ring.passive_snapshot_seconds", "use 0 (off) or at least 60 seconds")
    orr["battery_snapshot_seconds"] = _int(errs, "ring.battery_snapshot_seconds", r.get("battery_snapshot_seconds", 0), 0, 86400)
    if orr["battery_snapshot_seconds"] and orr["battery_snapshot_seconds"] < 600:
        errs.add("ring.battery_snapshot_seconds", "use 0 (never wake the camera for a picture) or at least 600 "
                                                  "seconds: each picture wakes the camera and uses its battery")
    ex = r.get("exclude", [])
    if not isinstance(ex, list) or not all(isinstance(x, str) and len(x) <= 100 for x in ex):
        errs.add("ring.exclude", "must be a list of camera ids or names")
        ex = []
    orr["exclude"] = ex
    stun = _str(errs, "ring.stun_server", r.get("stun_server", DEFAULTS["ring"]["stun_server"]), 200).strip()
    if stun and not re.match(r"^stun://[A-Za-z0-9.\-\[\]:]+:\d{1,5}$", stun):
        errs.add("ring.stun_server", "use stun://host:port (empty = the default, Ring's own STUN server)")
    orr["stun_server"] = stun
    orr["webrtc_feedback"] = _bool(errs, "ring.webrtc_feedback", r.get("webrtc_feedback", True))
    orr["fallback"] = _bool(errs, "ring.fallback", r.get("fallback", True))
    for k, lo, hi in (("fallback_after", 1, 20), ("wake_min_gap_seconds", 0, 3600),
                      ("battery_max_live_seconds_per_hour", 0, 3600)):
        orr[k] = _int(errs, "ring." + k, r.get(k, DEFAULTS["ring"][k]), lo, hi)
    cams_in = r.get("cameras") or {}
    orr["cameras"] = {}
    if not isinstance(cams_in, dict) or len(cams_in) > 64:
        errs.add("ring.cameras", "must be an object of camera id -> options (at most 64)")
        cams_in = {}
    for cid, c in cams_in.items():
        p = f"ring.cameras.{cid}"
        if not isinstance(cid, str) or not CAMERA_ID.match(cid):
            errs.add("ring.cameras", "camera ids use 1-40 letters, digits, - or _")
            continue
        if not isinstance(c, dict):
            errs.add(p, "must be an object")
            continue
        unknown = sorted(set(c) - set(RING_CAMERA_DEFAULTS))
        if unknown:
            errs.add(p, "unknown option(s): " + ", ".join(unknown))
        oc = dict(RING_CAMERA_DEFAULTS)
        oc["name"] = _str(errs, p + ".name", c.get("name"), 60)
        oc["always_on"] = _bool(errs, p + ".always_on", c.get("always_on", False))
        src = c.get("source") or "auto"
        if src not in ("auto", "direct", "mqtt"):
            errs.add(p + ".source", "must be auto, direct or mqtt")
            src = "auto"
        oc["source"] = src
        oc["snapshot_seconds"] = _int(errs, p + ".snapshot_seconds", c.get("snapshot_seconds"), 0, 86400, True)
        if oc["snapshot_seconds"] and oc["snapshot_seconds"] < 30:
            errs.add(p + ".snapshot_seconds", "use 0 (off) or at least 30 seconds")
        oc["wake_min_gap_seconds"] = _int(errs, p + ".wake_min_gap_seconds", c.get("wake_min_gap_seconds"), 0, 3600, True)
        oc["max_live_seconds_per_hour"] = _int(errs, p + ".max_live_seconds_per_hour",
                                               c.get("max_live_seconds_per_hour"), 0, 3600, True)
        orr["cameras"][cid] = oc

    st, ost = s.get("stills") or {}, out["stills"]
    if not isinstance(st, dict):
        errs.add("stills", "must be an object")
        st = {}
    for k, lo in (("live_sample_seconds", 2), ("http_seconds", 10)):
        v = _int(errs, "stills." + k, st.get(k, DEFAULTS["stills"][k]), 0, 86400)
        if v and v < lo:
            errs.add("stills." + k, f"use 0 (off) or at least {lo} seconds")
        ost[k] = DEFAULTS["stills"][k] if v is None else v
    for k in sorted(set(st) - set(ost)):
        errs.add("stills." + k, "unknown setting")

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
    oe["va_memory"] = _bool(errs, "encoder.va_memory", e.get("va_memory", False))
    return out, errs


# ------------------------------------------------------------------ secrets
def redact(s):
    """Copy safe to send to the admin UI: no passwords, masked camera URLs."""
    r = copy.deepcopy(s)
    for c in r.get("cameras", []):
        c["has_password"] = bool(stored_password(c.get("url", "")))
        c["url"] = mask_url(c.get("url", ""))
        if c.get("snapshot_url"):
            c["snapshot_url"] = mask_snapshot_url(c["snapshot_url"])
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
    for c in new.get("cameras", []) or []:
        if isinstance(c, dict) and isinstance(c.get("snapshot_url"), str):
            prev = (olds.get(c.get("id")) or {}).get("snapshot_url") or ""
            sp = _split_http(c["snapshot_url"].strip())
            if sp and sp[2] == MASK:
                c["snapshot_url"] = snapshot_url_with_password(c["snapshot_url"].strip(), snapshot_password(prev))
            old_q = _query_secrets(prev)
            c["snapshot_url"] = _QUERY_SECRET.sub(
                lambda m: m.group(1) + (old_q.get(m.group(1).lower(), "") if m.group(2) == MASK else m.group(2)),
                c["snapshot_url"])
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
            for k in ("cameras", "mqtt", "ring", "encoder", "stills"):
                if k not in patch:
                    continue
                if k == "cameras":
                    new[k] = patch[k]
                elif isinstance(patch[k], dict):
                    new[k] = dict(new.get(k) or {}, **patch[k])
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
