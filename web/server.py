#!/usr/bin/env python3
"""Camwall web service: serves the dashboard pages, stores display layouts and
popups, and tells open viewer pages what to show.

Standard library only (the optional Home Assistant MQTT link in ha_mqtt.py
uses paho-mqtt when it is installed). Video never passes through this
process; browsers connect straight to the streamer over WebRTC.

API
  GET    /api/config                      cameras (no URLs) + signalling address
  GET    /api/displays                    saved display names
  GET    /api/displays/<name>             layout JSON
  PUT    /api/displays/<name>             save layout (bumps layout_rev)
  DELETE /api/displays/<name>             delete layout
  GET    /api/displays/<name>/events      Server-Sent Events: {"show", "layout_rev", "popups"}
  GET    /api/displays/<name>/state       {"show", "effective", "seconds_left", "viewers", "layout_rev", "popups"}
  GET    /api/status                      {"displays": {name: state}, "popups": [...], "mqtt": {...}}
  POST   /api/displays/<name>/show        {"show": "cameras", "seconds": 60}; <name> may be "all"
  GET    /api/displays/<name>/show?show=cameras&seconds=60   same, for URL-only callers
  GET    /api/popups                      definitions + on/off
  GET    /api/popups/<id>                 one definition + on/off
  PUT    /api/popups/<id>                 create/update a definition
  DELETE /api/popups/<id>                 delete
  POST   /api/popups/<id>/on|off|toggle   optional seconds=<n>, display=<name> (GET works too)
  GET    /api/mqtt                        {"enabled", "connected", "last_error"}
  POST   /api/hint                        forwarded to the streamer's hint endpoint
  POST   /api/displays/<name>/duplicate   {"name", "width"?, "height"?} independent (scaled) copy
  POST   /api/displays/<name>/device      viewer size report {w, h, dpr, ua, rotation}
  POST   /api/cameras/<id>/aspect         {width, height} learned from a playing video
  GET    /api/cameras/<id>/snapshot       latest still (JPEG) from the streamer, or 404; ?w=<px> asks
                                          for a smaller copy (bounded sizes); ETag/If-None-Match,
                                          X-Still-At (unix s) and X-Still-Source headers
  POST   /api/cameras/snapshot-test       {"id", "url", "snapshot_url"} -> {"ok", "bytes", "width",
                                          "height", "ms"} | {"ok": false, "error"} (admin)
  GET    /api/ring/status                 streamer's Ring status (+ "available"), 502 if unreachable
  POST   /api/ring/login|2fa|logout       forwarded to the streamer; the password is never
                                          logged, stored or echoed
  GET    /api/overview                    everything the admin panel shows
  GET    /api/setup                       "Get started" checklist {steps, optional, complete, dismissed, video}
  PUT    /api/setup                       {"dismissed": bool} (kept in DATA/setup.json)
  POST   /api/idle-check                  {"url"} -> {reachable, embeddable, reason, warnings} (admin only;
                                          also run in the background when a profile's idle URL is saved)
  POST   /api/devices/hello               /device registers or re-identifies {id?, w, h, dpr, ua}
  GET    /api/devices                     registered screens
  GET    /api/devices/<id>                one screen
  PUT    /api/devices/<id>                {name?, display?, rotation?, new_display?, duplicate_from?}
  DELETE /api/devices/<id>                forget a screen
  GET    /api/devices/<id>/events         SSE {"device": {id, code, name, display, w, h, rotation} | null}

  POST   /api/login | /api/logout         admin session (cookie camwall_admin)
  GET    /api/auth                        {"open_mode", "logged_in", "admin"}
  GET    /api/settings                    settings.json, secrets redacted
  PUT    /api/settings                    partial update by section; field errors [{path, message}]
  GET    /api/settings/status             streamer's applied/restart_required/errors
  POST   /api/cameras/probe               {"url", "id"?} test a camera through the streamer
  POST   /api/restart                     restart the streaming service (and container)
  GET|PUT /api/access                     {"trigger_key_required", "trigger_key"} (+ "regenerate")
  GET    /api/access/check                (open) 200 {"ok", "key_required"} if ?key= / X-Camwall-Key is
                                          valid or no key is required, else 401
  GET    /api/sounds                      sound library; POST (raw body, ?name=&volume=), PUT/DELETE /api/sounds/<id>
  GET    /sounds/<file>                   sound files (Range supported)
  GET    /api/audio/players               {"players": [...]}; GET /api/audio/events (SSE)
  POST   /api/audio/players/<id|all>/play|stop|pause|resume|volume   (GET form too)
  POST   /api/audio/players/<id>/report   screens report their audio state

Access: admin pages and APIs need a login (route_access()); wall screens,
Home Assistant reads and triggers stay open (triggers may require a key).

Pages: / (admin, or /device for a registered screen), /admin, /login, /device,
/d/<name> (permanent link, ?rotate=90|180|270, ?demo=1, ?stats=1),
/edit/<name>, /popups, /cameras, /sounds, /settings.

Show state is in memory only: after a restart every display is back to
"default", which is the safe state. Popup on/off state is persisted.
"""
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import select
import socket
from http.cookies import CookieError, SimpleCookie
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audio as audio_mod        # noqa: E402  (stdlib-only sibling modules)
import auth as auth_mod          # noqa: E402
import idlecheck                 # noqa: E402
import screenstats               # noqa: E402
import settings as settings_mod  # noqa: E402
import verdict                   # noqa: E402
# camwall_config.py sits next to entrypoint.py (/app in the image), shared by all three processes.
sys.path.append(str(Path(__file__).resolve().parent.parent))
import camwall_config            # noqa: E402

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
CONFIG = Path(os.environ.get("CAMWALL_CONFIG", ROOT.parent / "config" / "config.toml"))
DATA = Path(os.environ.get("CAMWALL_DATA", ROOT.parent / "data"))
DISPLAYS = DATA / "displays"
POPUPS_FILE = DATA / "popups.json"
POPUP_STATE_FILE = DATA / "popup_state.json"
DEVICES_FILE = DATA / "devices.json"
REPORTS_FILE = DATA / "device_reports.json"
SHAPES_FILE = DATA / "camera_shapes.json"
IDLE_CHECKS_FILE = DATA / "idle_checks.json"
SETUP_FILE = DATA / "setup.json"
COOKIE = "camwall_device"
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
CAMERA_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
SHOW = re.compile(r"^(default|cameras|idle|camera:[A-Za-z0-9_-]{1,40})$")
COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
IDLE_URL = re.compile(r"^https?://[^\s]{1,2040}$", re.I)   # never javascript:/data: in an iframe
RESERVED = {"all"}
MAX_BODY = 256 * 1024
MAX_HINT = 16 * 1024
MAX_SECONDS = 86400
PING_EVERY = 15.0

ICONS = ["garage", "door", "window", "lock", "bell", "person", "car", "package",
         "warning", "water", "fire", "smoke", "thermometer", "light", "mail"]
POSITIONS = ["top-left", "top", "top-right", "left", "center", "right",
             "bottom-left", "bottom", "bottom-right"]
SIZES = ["small", "medium", "large"]

PAGES = {"": "index.html", "admin": "index.html", "d": "view.html", "edit": "edit.html",
         "popups": "popups.html", "device": "device.html", "cameras": "cameras.html",
         "settings": "settings.html", "login": "login.html", "sounds": "sounds.html", "health": "health.html"}
OPEN_PAGES = {"d", "device", "login", "static"}   # wall screens and the login page
RING_ACTIONS = {"login": ("email", "password"), "2fa": ("code",), "logout": ()}
VERSION = "2026.12"
SERVER_ID = ""   # set in main (persisted in the data dir)
WEB_PORT = 8080  # set in main


def load_server_id():
    """Random id generated once and kept in DATA/server_id."""
    path = DATA / "server_id"
    try:
        sid = path.read_text().strip()
        if re.match(r"^[A-Za-z0-9_-]{8,64}$", sid):
            return sid
    except OSError:
        pass
    sid = secrets.token_hex(12)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(sid)
    return sid


_SECRET_URL = re.compile(r"\b([a-z][a-z0-9+.-]{1,9}://)[^/\s@]+@", re.I)
_SECRET_KV = re.compile(r"(?i)\b(password|passwd|token|secret|key|ticket)(\s*[=:]\s*)([^\s&\"',;}]+)")
WEB_LOG = []          # last 400 lines of this process's own log (redacted), for /api/logs
WEB_LOG_LOCK = threading.Lock()


def redact_text(s):
    s = _SECRET_URL.sub(r"***@", "" if s is None else str(s))
    return _SECRET_KV.sub(lambda m: m.group(1) + m.group(2) + "***", s)


def log(msg, level="INFO"):
    print(msg, file=sys.stderr, flush=True)
    with WEB_LOG_LOCK:
        WEB_LOG.append({"t": round(time.time(), 3), "src": "web",
                        "level": "WARNING" if re.search(r"(?i)\b(error|fail|cannot|unreadable)", str(msg)) else level,
                        "msg": redact_text(msg)[:2000]})
        del WEB_LOG[:-400]


def load_config():
    """config.toml (optional) with the CAMWALL_* environment variables applied;
    see camwall_config.py. Raises camwall_config.ConfigError if the file is not
    valid TOML or a port is invalid."""
    return camwall_config.load(CONFIG)[0]


def hint_url():
    url = os.environ.get("CAMWALL_HINT_URL")
    if url:
        return url
    port = 8445
    try:
        port = camwall_config.validated_server(load_config())["hint_port"]
    except (OSError, ValueError, TypeError):
        pass
    return f"http://127.0.0.1:{port}/hint"


def streamer_url(path):
    """URL of another endpoint on the streamer's internal HTTP server."""
    base = hint_url()
    base = base[:-len("/hint")] if base.endswith("/hint") else base.rstrip("/")
    return base + path


class CameraShapes:
    """Real picture size per camera (camera_shapes.json), learned from the
    streamer and from playing videos; known even while a camera is offline."""

    def __init__(self):
        self.lock = threading.Lock()
        self.shapes = {}

    def load(self):
        try:
            raw = json.loads(SHAPES_FILE.read_text(encoding="utf-8"))
            self.shapes = {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log(f"{SHAPES_FILE.name} unreadable, ignoring: {e}")

    def put(self, cid, width, height):
        if not (isinstance(cid, str) and CAMERA_ID.match(cid)):
            raise ValueError("bad camera id")
        try:
            w, h = int(width), int(height)
        except (TypeError, ValueError):
            raise ValueError("width/height must be numbers")
        if not (16 <= w <= 16384 and 16 <= h <= 16384):
            raise ValueError("width/height out of range")
        with self.lock:
            old = self.shapes.get(cid) or {}
            if old.get("width") == w and old.get("height") == h:
                return False
            self.shapes[cid] = {"width": w, "height": h, "ts": round(time.time())}
            write_json_atomic(SHAPES_FILE, self.shapes)
            return True

    def get(self, cid):
        with self.lock:
            s = self.shapes.get(cid)
            return (s["width"], s["height"]) if s else (None, None)


SHAPES = CameraShapes()
_streamer_cache = {"at": 0.0, "cams": None}
_streamer_lock = threading.Lock()


def streamer_cameras():
    """Camera list from the streamer's /cameras (cached 10 s), or None."""
    with _streamer_lock:
        if time.monotonic() - _streamer_cache["at"] < 3:
            return _streamer_cache["cams"]
        cams = None
        try:
            with urllib.request.urlopen(streamer_url("/cameras"), timeout=1) as res:
                raw = json.loads(res.read(512 * 1024))
            if isinstance(raw, dict):
                raw = raw.get("cameras")
            if isinstance(raw, list):
                cams = [c for c in raw if isinstance(c, dict) and isinstance(c.get("id"), str)
                        and CAMERA_ID.match(c["id"])]
        except (OSError, ValueError, urllib.error.URLError):
            cams = None
        _streamer_cache.update(at=time.monotonic(), cams=cams)
        return cams


def merged_cameras(cfg):
    """Streamer cameras (when reachable) merged with the config's cameras.
    Only whitelisted fields; never URLs or credentials."""
    out, seen = [], set()
    for c in streamer_cameras() or []:
        if c.get("width") and c.get("height"):
            try:
                SHAPES.put(c["id"], c["width"], c["height"])
            except ValueError:
                pass
        entry = {"id": c["id"], "name": str(c.get("name") or c["id"])}
        for k in ("kind", "on_demand", "has_snapshot", "state", "battery", "fps",
                  "error", "failures", "last_error_at", "retry_in", "stage", "still_at", "still_source"):
            if k in c:
                entry[k] = c[k]
        if isinstance(entry.get("error"), str):
            entry["error"] = redact_text(entry["error"])[:300]
        r = c.get("ring")
        if isinstance(r, dict):
            entry["ring"] = {k: r.get(k) for k in ("device_id", "sources", "source", "always_on", "battery_level",
                                                    "wifi_rssi", "model", "fallback")}
        out.append(entry)
        seen.add(c["id"])
    for c in SETTINGS.get()["cameras"]:  # the streamer may be down: still list our own cameras
        if c.get("id") not in seen:
            out.append({"id": c["id"], "name": c.get("name", c["id"]), "kind": "rtsp",
                        "on_demand": bool(c.get("on_demand"))})
            seen.add(c["id"])
    for entry in out:
        entry["width"], entry["height"] = SHAPES.get(entry["id"])
    # Discovered cameras (Ring) come and go: let MQTT republish its options.
    ids = tuple(e["id"] for e in out)
    if ids != _streamer_cache.get("ids"):
        _streamer_cache["ids"] = ids
        emit()
    return out


def public_config():
    """Config for browsers. Camera URLs hold passwords, so they stay server-side.
    Only whitelisted keys are copied; settings secrets never leave the server."""
    cfg = load_config()
    server = cfg.get("server", {})
    return {
        "signalling_port": server.get("signalling_port", 8443),
        "signalling_url": server.get("signalling_url", ""),
        "cameras": merged_cameras(cfg),
    }


def cameras():
    """[{id, name, ...}] or [] if nothing can be read."""
    try:
        return public_config()["cameras"]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def write_json_atomic(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    tmp.replace(path)


def saved_displays():
    return sorted(f.stem for f in DISPLAYS.glob("*.json") if NAME.match(f.stem) and f.is_file())


def read_layout(name):
    """Parsed layout dict, or None if missing, unreadable or corrupt."""
    try:
        layout = json.loads((DISPLAYS / f"{name}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return layout if isinstance(layout, dict) else None


def effective_show(show, layout):
    """What a viewer actually shows for `show` (mirrors view.js)."""
    layout = layout or {}
    if show == "default":
        show = "idle" if layout.get("default") == "idle" else "cameras"
    if show == "idle" and not str(layout.get("idle_url") or "").strip():
        show = "cameras"
    return show


# ------------------------------------------------------------ change hooks
# Called (with no arguments, possibly under a lock: must not block) whenever
# anything observable changes. The MQTT bridge registers one.
HOOKS = []


def emit():
    for hook in list(HOOKS):
        try:
            hook()
        except Exception as e:  # never let an integration break the API
            log(f"hook failed: {e}")


# ---------------------------------------------------------------- show state

class DisplayState:
    """What one display should show. Viewer pages follow it over SSE."""

    def __init__(self):
        self.cond = threading.Condition()
        self.show = "default"
        self.until = None        # time.monotonic() deadline of a timed override
        self.layout_rev = 0
        self.version = 0         # bumped on every change listeners must see
        self.viewers = 0         # connected SSE clients

    # All *_locked methods expect self.cond to be held.
    def expire_locked(self):
        if self.until is not None and time.monotonic() >= self.until:
            self.show, self.until = "default", None
            self.changed_locked()

    def changed_locked(self):
        self.version += 1
        self.cond.notify_all()
        emit()

    def snapshot_locked(self):
        self.expire_locked()
        return {"show": self.show, "layout_rev": self.layout_rev}

    def snapshot(self, detail=False):
        with self.cond:
            snap = self.snapshot_locked()
            if detail:
                left = 0 if self.until is None else max(0, round(self.until - time.monotonic(), 1))
                snap["seconds_left"] = left
                snap["viewers"] = self.viewers
            return snap

    def set_show(self, show, seconds):
        with self.cond:
            self.show = show
            self.until = time.monotonic() + seconds if seconds and show != "default" else None
            self.changed_locked()

    def bump(self):
        with self.cond:
            self.changed_locked()

    def bump_layout(self):
        with self.cond:
            self.layout_rev += 1
            self.changed_locked()

    def add_viewer(self, n):
        with self.cond:
            self.viewers += n
        emit()


_states = {}
_states_lock = threading.Lock()


def state(name):
    with _states_lock:
        st = _states.get(name)
        if st is None:
            st = _states[name] = DisplayState()
        return st


def all_states():
    with _states_lock:
        return list(_states.values())


def parse_seconds(value):
    """0..MAX_SECONDS from int/float/str, else ValueError."""
    if value is None:
        return 0
    if isinstance(value, str):
        value = float(value) if value.strip() else 0
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or value != value or not 0 <= value <= MAX_SECONDS:
        raise ValueError(f"seconds must be 0..{MAX_SECONDS}")
    return int(value) if float(value).is_integer() else value


def apply_show(name, show="cameras", seconds=0):
    """Switch one display (or "all"). Shared by REST and MQTT.
    Raises ValueError (bad input) or LookupError (no such display)."""
    if show is None:
        show = "cameras"
    if not isinstance(show, str) or not SHOW.match(show):
        raise ValueError("show must be default, cameras, idle or camera:<id>")
    if show.startswith("camera:"):
        # Discovered (Ring) cameras exist only in the streamer's list. If the
        # streamer cannot be asked, accept any syntactically valid id.
        if streamer_cameras() is not None:
            ids = {c["id"] for c in cameras()}
            if ids and show[7:] not in ids:
                raise ValueError(f"unknown camera {show[7:]}")
    try:
        seconds = parse_seconds(seconds)
    except ValueError:
        raise ValueError(f"seconds must be 0..{MAX_SECONDS}")
    if show == "default":
        seconds = 0
    if name == "all":
        names = saved_displays()
    elif not NAME.match(name):
        raise ValueError("bad display name")
    elif not (DISPLAYS / f"{name}.json").is_file():
        raise LookupError(f"no display {name}")
    else:
        names = [name]
    for n in names:
        state(n).set_show(show, seconds)
    return {"ok": True, "displays": names, "show": show, "seconds": seconds or None}


# -------------------------------------------------------------------- popups

class PopupStore:
    """Popup definitions (popups.json) and which are on (popup_state.json)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.defs = {}     # id -> definition
        self.active = {}   # id -> {"until": epoch seconds or None, "display": name or None}

    def load(self):
        with self.lock:
            self.defs, self.active = {}, {}
            try:
                raw = json.loads(POPUPS_FILE.read_text(encoding="utf-8"))
                for d in raw if isinstance(raw, list) else []:
                    try:
                        p = self.validate(d.get("id"), d, None)
                        self.defs[p["id"]] = p
                    except (ValueError, AttributeError) as e:
                        log(f"popups.json: skipping entry: {e}")
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as e:
                log(f"popups.json unreadable, starting with no popups: {e}")
            try:
                raw = json.loads(POPUP_STATE_FILE.read_text(encoding="utf-8"))
                now = time.time()
                for pid, a in (raw.items() if isinstance(raw, dict) else []):
                    if pid not in self.defs or not isinstance(a, dict):
                        continue
                    until = a.get("until")
                    if isinstance(until, (int, float)) and until <= now:
                        continue  # expired while we were down
                    disp = a.get("display")
                    self.active[pid] = {
                        "until": until if isinstance(until, (int, float)) else None,
                        "display": disp if isinstance(disp, str) and NAME.match(disp) else None,
                    }
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as e:
                log(f"popup_state.json unreadable, all popups off: {e}")

    @staticmethod
    def validate(pid, data, existing):
        if not isinstance(pid, str) or not NAME.match(pid):
            raise ValueError("popup id must match [a-z0-9][a-z0-9_-]{0,39}")
        if not isinstance(data, dict):
            raise ValueError("popup must be a JSON object")
        p = dict(existing or {
            "name": pid, "icon": "warning", "text": "", "color": "#ffcc00", "flash": False,
            "position": "top-right", "size": "medium", "displays": "all", "seconds": 0,
            "sound": "", "sound_repeat_seconds": 0,
        })
        p.setdefault("sound", "")
        p.setdefault("sound_repeat_seconds", 0)
        for key in ("name", "icon", "text", "color", "flash", "position", "size", "displays", "seconds",
                    "sound", "sound_repeat_seconds"):
            if key in data:
                p[key] = data[key]
        p["id"] = pid
        if not isinstance(p["name"], str) or len(p["name"]) > 60:
            raise ValueError("name must be text (max 60)")
        p["name"] = p["name"].strip() or pid
        if p["icon"] not in ICONS and p["icon"] != "":
            raise ValueError("icon must be one of: " + ", ".join(ICONS) + " (or empty)")
        if not isinstance(p["text"], str) or len(p["text"]) > 40:
            raise ValueError("text must be text (max 40)")
        if not p["icon"] and not p["text"].strip():
            raise ValueError("a popup needs an icon or text")
        if not isinstance(p["color"], str) or not COLOR.match(p["color"]):
            raise ValueError("color must be #rrggbb")
        if not isinstance(p["flash"], bool):
            raise ValueError("flash must be true or false")
        if p["position"] not in POSITIONS:
            raise ValueError("position must be one of: " + ", ".join(POSITIONS))
        if p["size"] not in SIZES:
            raise ValueError("size must be small, medium or large")
        d = p["displays"]
        if d != "all":
            if not isinstance(d, list) or not all(isinstance(n, str) and NAME.match(n) for n in d):
                raise ValueError('displays must be "all" or a list of display names')
            p["displays"] = sorted(set(d))
        p["seconds"] = parse_seconds(p["seconds"])
        if p["sound"] in (None,):
            p["sound"] = ""
        if not isinstance(p["sound"], str) or (p["sound"] and not audio_mod.SOUND_ID.match(p["sound"])):
            raise ValueError("sound must be a sound id from the library (or empty)")
        try:
            rep = int(p["sound_repeat_seconds"] or 0)
        except (TypeError, ValueError):
            rep = -1
        if not 0 <= rep <= 3600:
            raise ValueError("sound_repeat_seconds must be 0..3600")
        p["sound_repeat_seconds"] = rep
        return p

    def _save_locked(self):
        write_json_atomic(POPUPS_FILE, list(self.defs.values()))
        write_json_atomic(POPUP_STATE_FILE, self.active)

    def _info_locked(self, p):
        a = self.active.get(p["id"])
        left = 0
        if a and a["until"] is not None:
            left = max(0, round(a["until"] - time.time(), 1))
        return dict(p, on=bool(a), seconds_left=left, active_display=a["display"] if a else None)

    def listing(self):
        with self.lock:
            return [self._info_locked(p) for p in self.defs.values()]

    def get(self, pid):
        with self.lock:
            p = self.defs.get(pid)
            return self._info_locked(p) if p else None

    def put(self, pid, data):
        with self.lock:
            created = pid not in self.defs
            p = self.validate(pid, data, self.defs.get(pid))
            self.defs[pid] = p
            self._save_locked()
        changed()
        return p, created

    def delete(self, pid):
        with self.lock:
            if pid not in self.defs:
                return False
            del self.defs[pid]
            self.active.pop(pid, None)
            self._save_locked()
        changed()
        return True

    def command(self, pid, action, seconds=None, display=None):
        """action on|off|toggle. Raises LookupError / ValueError."""
        if action not in ("on", "off", "toggle"):
            raise ValueError("action must be on, off or toggle")
        if display in ("", "all"):
            display = None
        if display is not None and (not isinstance(display, str) or not NAME.match(display)):
            raise ValueError("bad display name")
        secs = None if seconds in (None, "") else parse_seconds(seconds)
        with self.lock:
            p = self.defs.get(pid)
            if not p:
                raise LookupError(f"no popup {pid}")
            if action == "toggle":
                action = "off" if pid in self.active else "on"
            if action == "on":
                secs = p["seconds"] if secs is None else secs
                self.active[pid] = {"until": time.time() + secs if secs else None, "display": display}
            else:
                self.active.pop(pid, None)
            self._save_locked()
            info = self._info_locked(p)
        changed()
        if action == "on":
            popup_sound(pid)
        return {"ok": True, "id": pid, "on": info["on"], "seconds_left": info["seconds_left"],
                "display": info["active_display"]}

    def expire(self):
        now = time.time()
        with self.lock:
            gone = [k for k, a in self.active.items() if a["until"] is not None and a["until"] <= now]
            for k in gone:
                del self.active[k]
            if gone:
                self._save_locked()
        if gone:
            changed()

    def for_display(self, name):
        """Render data of the popups currently on for a display."""
        out = []
        with self.lock:
            for pid, a in self.active.items():
                p = self.defs.get(pid)
                if not p:
                    continue
                if a["display"] is not None:
                    if a["display"] != name:
                        continue
                elif p["displays"] != "all" and name not in p["displays"]:
                    continue
                out.append({k: p[k] for k in ("id", "name", "icon", "text", "color", "flash", "position", "size")})
        return out


POPUPS = PopupStore()
_popup_sound_at = {}


def popup_sound(pid):
    """Play a popup's sound on the screens it shows on."""
    p = POPUPS.get(pid)
    if not p or not p["on"] or not p.get("sound") or "AUDIO" not in globals():
        return 0
    _popup_sound_at[pid] = time.time()
    names = [p["active_display"]] if p.get("active_display") else (
        saved_displays() if p["displays"] == "all" else [n for n in p["displays"] if n in saved_displays()])
    return sum(AUDIO.play_on_display(n, {"sound": p["sound"]}, SOUNDS) for n in names)


def popup_sound_repeats():
    """Called by the ticker: repeat sounds of popups that are still on."""
    now = time.time()
    for p in POPUPS.listing():
        rep = p.get("sound_repeat_seconds") or 0
        if p["on"] and p.get("sound") and rep > 0 and now - _popup_sound_at.get(p["id"], now) >= rep:
            popup_sound(p["id"])
        if not p["on"]:
            _popup_sound_at.pop(p["id"], None)


# ------------------------------------------------------------- size reports

class SizeReports:
    """Last viewport reported by /d/<name> viewers (device_reports.json).
    Informational only: never changes a layout."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reports = {}

    def load(self):
        try:
            raw = json.loads(REPORTS_FILE.read_text(encoding="utf-8"))
            self.reports = raw if isinstance(raw, dict) else {}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log(f"{REPORTS_FILE.name} unreadable, ignoring: {e}")

    def put(self, name, rep):
        with self.lock:
            old = self.reports.get(name) or {}
            self.reports[name] = rep
            # Avoid rewriting the file for identical reports (every page load).
            keys = ("w", "h", "dpr", "ua", "rotation")
            if {k: old.get(k) for k in keys} != {k: rep.get(k) for k in keys} \
                    or rep["ts"] - old.get("ts", 0) > 3600:
                write_json_atomic(REPORTS_FILE, self.reports)

    def get(self, name):
        with self.lock:
            r = self.reports.get(name)
            return dict(r) if r else None


REPORTS = SizeReports()


ROTATIONS = (0, 90, 180, 270)


def parse_rotation(value):
    """0/90/180/270 (int or numeric string), else ValueError."""
    try:
        r = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError("rotation must be 0, 90, 180 or 270")
    if r not in ROTATIONS or isinstance(value, bool):
        raise ValueError("rotation must be 0, 90, 180 or 270")
    return r


def effective_size(w, h, rotation):
    """The size a person sees on a screen rotated by `rotation` degrees."""
    if w is None or h is None:
        return w, h
    return (h, w) if rotation in (90, 270) else (w, h)


def parse_size_report(data):
    """{w, h, dpr, ua, rotation} (raw viewport) from a client; ValueError otherwise."""
    if not isinstance(data, dict):
        raise ValueError("body must be a JSON object")
    try:
        w, h = int(data.get("w")), int(data.get("h"))
        dpr = round(float(data.get("dpr") or 1), 3)
    except (TypeError, ValueError):
        raise ValueError("w, h must be numbers")
    if not (50 <= w <= 16384 and 50 <= h <= 16384 and 0.25 <= dpr <= 8):
        raise ValueError("size out of range")
    ua = str(data.get("ua") or "")[:300]
    rotation = parse_rotation(data.get("rotation", 0))
    return {"w": w, "h": h, "dpr": dpr, "ua": ua, "rotation": rotation}


# ------------------------------------------------------------------ devices

MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")


def lookup_mac(ip):
    """MAC for a client IP from the host's neighbour table (Linux, host
    networking). None if unknown, incomplete or not on Linux. Never shells
    out; tests replace this function."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        with open("/proc/net/arp", encoding="ascii", errors="replace") as f:
            next(f, None)  # header
            for line in f:
                cols = line.split()
                if len(cols) >= 4 and cols[0] == ip:
                    flags, mac = cols[2], cols[3].lower()
                    if flags == "0x0" or mac == "00:00:00:00:00:00" or not MAC_RE.match(mac):
                        return None
                    return mac
    except OSError:
        pass
    return None


CODE_CHARS = "ACDEFHJKLMNPRTUVWXY"
CODE_DIGITS = "345679"


class DeviceRegistry:
    """Screens opened at /device (devices.json). A device's identity is a
    server-issued random id kept in a cookie and localStorage on the device."""

    def __init__(self):
        self.cond = threading.Condition()
        self.devices = {}   # id -> device dict
        self.online = {}    # id -> open event streams
        self.version = 0

    def load(self):
        try:
            raw = json.loads(DEVICES_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.devices = {k: v for k, v in raw.items() if isinstance(v, dict) and v.get("id") == k}
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            log(f"{DEVICES_FILE.name} unreadable, starting with no devices: {e}")

    def _save_locked(self):
        write_json_atomic(DEVICES_FILE, self.devices)

    def _changed_locked(self):
        self.version += 1
        self.cond.notify_all()
        emit()

    def _public_locked(self, d):
        ew, eh = effective_size(d.get("w"), d.get("h"), d.get("rotation", 0))
        return dict(d, online=self.online.get(d["id"], 0) > 0, ew=ew, eh=eh, rotation=d.get("rotation", 0))

    def _new_code_locked(self):
        used = {d.get("code") for d in self.devices.values()}
        for _ in range(500):
            code = secrets.choice(CODE_CHARS) + secrets.choice(CODE_DIGITS)
            if len(used) > 80:
                code += secrets.choice(CODE_DIGITS)
            if code not in used:
                return code
        return secrets.token_hex(3).upper()

    def hello(self, ids, rep, ip, mac=None, direct=True):
        """Register or re-identify. Returns (device, how) with how in
        known | mac | recovered | new.

        Order: (1) stored id (cookie / localStorage); (2) MAC matching exactly
        one device, even one still marked online; (3) without a MAC, a unique
        offline IP + user agent + screen size match; (4) a new device.
        direct=False (proxied or loopback) skips (2) and (3) entirely."""
        now = time.time()
        if not direct:
            mac = None
        with self.cond:
            dev, how = None, "known"
            for cand in ids:
                if isinstance(cand, str) and cand in self.devices:
                    dev = self.devices[cand]
                    break
            if dev is None and mac:
                matches = [d for d in self.devices.values() if d.get("mac") == mac]
                if len(matches) == 1:
                    dev, how = matches[0], "mac"
            if dev is None and direct and not mac:
                matches = [d for d in self.devices.values()
                           if not self.online.get(d["id"]) and d.get("ip") == ip
                           and d.get("ua") == rep["ua"] and d.get("w") == rep["w"] and d.get("h") == rep["h"]]
                if len(matches) == 1:
                    dev, how = matches[0], "recovered"
            if dev is None:
                did = secrets.token_urlsafe(12)
                dev = self.devices[did] = {"id": did, "code": self._new_code_locked(), "name": "", "rotation": 0,
                                           "display": None, "first_seen": now, "mac": None, "mac_history": []}
                how = "new"
            if mac and dev.get("mac") != mac:
                if dev.get("mac"):
                    dev["mac_history"] = ([{"mac": dev["mac"], "until": now}] + list(dev.get("mac_history") or []))[:5]
                dev["mac"] = mac
            rep = {k: v for k, v in rep.items() if k != "rotation"}  # rotation is set from the admin panel
            dev.setdefault("rotation", 0)
            dev.update(rep, ip=ip, last_seen=now, via_proxy=not direct)
            if dev.get("display") and not (DISPLAYS / f"{dev['display']}.json").is_file():
                dev["display"] = None
            self._save_locked()
            self._changed_locked()
            return self._public_locked(dev), how

    def listing(self):
        with self.cond:
            out = [self._public_locked(d) for d in self.devices.values()]
        return sorted(out, key=lambda d: (d["display"] is not None, -(d.get("first_seen") or 0)))

    def get(self, did):
        with self.cond:
            d = self.devices.get(did)
            return self._public_locked(d) if d else None

    def update(self, did, data):
        with self.cond:
            d = self.devices.get(did)
            if not d:
                raise LookupError("no such device")
            if "name" in data:
                if not isinstance(data["name"], str) or len(data["name"]) > 60:
                    raise ValueError("name must be text (max 60)")
                d["name"] = data["name"].strip()
            if "display" in data:
                disp = data["display"] or None
                if disp is not None and (not isinstance(disp, str) or not NAME.match(disp)
                                         or not (DISPLAYS / f"{disp}.json").is_file()):
                    raise ValueError("no such dashboard")
                d["display"] = disp
            if "rotation" in data:
                d["rotation"] = parse_rotation(data["rotation"])
            self._save_locked()
            self._changed_locked()
            return self._public_locked(d)

    def delete(self, did):
        with self.cond:
            if self.devices.pop(did, None) is None:
                return False
            self._save_locked()
            self._changed_locked()
            return True

    def clear_display(self, name):
        with self.cond:
            hit = [d for d in self.devices.values() if d.get("display") == name]
            for d in hit:
                d["display"] = None
            if hit:
                self._save_locked()
                self._changed_locked()

    def add_online(self, did, n):
        with self.cond:
            self.online[did] = self.online.get(did, 0) + n
            if self.online[did] <= 0:
                self.online.pop(did, None)
            self._changed_locked()

    def sizes_for(self, name):
        """Effective (rotation applied) sizes of the devices bound to a profile."""
        out = []
        with self.cond:
            for d in self.devices.values():
                if d.get("display") != name or not d.get("w"):
                    continue
                rot = d.get("rotation", 0)
                w, h = effective_size(d["w"], d["h"], rot)
                out.append({"device": d["id"], "label": d.get("name") or d.get("code"), "w": w, "h": h,
                            "raw_w": d["w"], "raw_h": d["h"], "rotation": rot, "dpr": d.get("dpr"),
                            "online": self.online.get(d["id"], 0) > 0})
        return out


DEVICES = DeviceRegistry()


LIVE_MODES = ("off", "dot", "text")              # per-tile live indicator (mirrors common.js)
LIVE_CORNERS = ("top-left", "top-right", "bottom-left", "bottom-right")


def new_layout(w=1280, h=800):
    return {"width": w, "height": h, "fit": "letterbox", "background": "#000000",
            "idle_url": "", "default": "cameras", "gap": 0,
            "live_indicator": "text", "live_corner": "bottom-right", "tiles": []}


def live_indicator_error(layout):
    """Why a profile's live indicator settings are invalid, or None. Missing keys
    (older profiles) mean the defaults; a tile's own live_indicator is optional."""
    mode, corner = layout.get("live_indicator"), layout.get("live_corner")
    if mode is not None and mode not in LIVE_MODES:
        return "the live indicator (live_indicator) must be one of: " + ", ".join(LIVE_MODES)
    if corner is not None and corner not in LIVE_CORNERS:
        return "the live indicator corner (live_corner) must be one of: " + ", ".join(LIVE_CORNERS)
    for t in layout.get("tiles") or []:
        if isinstance(t, dict) and t.get("live_indicator") not in (None, "") + LIVE_MODES:
            return "a camera's live indicator (live_indicator) must be empty or one of: " + ", ".join(LIVE_MODES)
    return None


def duplicate_display(src, new, width=None, height=None):
    """Independent deep copy of a profile, tiles scaled to a new canvas size.
    Raises LookupError (no source), ValueError (bad name), FileExistsError."""
    if not isinstance(new, str) or not NAME.match(new) or new in RESERVED:
        raise ValueError("bad profile name")
    layout = read_layout(src) if NAME.match(src) else None
    if layout is None:
        raise LookupError(f"no profile {src}")
    path = DISPLAYS / f"{new}.json"
    if path.exists():
        raise FileExistsError(f"profile {new} already exists")
    copy = json.loads(json.dumps(layout))
    ow, oh = int(copy.get("width") or 1280), int(copy.get("height") or 800)
    try:
        nw = int(width) if width not in (None, "") else ow
        nh = int(height) if height not in (None, "") else oh
    except (TypeError, ValueError):
        raise ValueError("width/height must be numbers")
    if not (100 <= nw <= 16384 and 100 <= nh <= 16384):
        raise ValueError("width/height out of range")
    fx, fy = nw / ow, nh / oh
    tiles = []
    for i, t in enumerate(copy.get("tiles") or []):
        if not isinstance(t, dict):
            continue
        t = dict(t, id=f"t{secrets.token_hex(4)}{i}")
        for k, f in (("x", fx), ("w", fx), ("y", fy), ("h", fy)):
            if isinstance(t.get(k), (int, float)):
                t[k] = round(t[k] * f)
        tiles.append(t)
    copy.update(width=nw, height=nh, tiles=tiles)
    write_json_atomic(path, copy)
    state(new).bump_layout()
    return copy


def changed():
    """Something every display may render changed: wake all SSE streams."""
    for st in all_states():
        st.bump()
    emit()


def display_status(name):
    snap = state(name).snapshot(detail=True)
    snap["effective"] = effective_show(snap["show"], read_layout(name))
    snap["popups"] = [p["id"] for p in POPUPS.for_display(name)]
    rep = REPORTS.get(name)                     # last /d/<name> viewer report
    if rep:
        rep["ew"], rep["eh"] = effective_size(rep.get("w"), rep.get("h"), rep.get("rotation", 0))
    snap["device"] = rep
    snap["devices"] = DEVICES.sizes_for(name)   # registered screens assigned to it
    chk = IDLE_CHECKS.get(name)
    snap["idle_check"] = dict(chk["result"], url=chk["url"]) if chk else None
    return snap


# ------------------------------------------------------------ idle page checks
class IdleChecks:
    """Last idlecheck result per profile (idle_checks.json): {name: {"url", "result", "ts"}}.
    The viewer uses it to say "Idle page cannot be shown here" instead of a silent black screen."""

    def __init__(self):
        self.lock = threading.Lock()
        self.data = {}

    def load(self):
        try:
            raw = json.loads(IDLE_CHECKS_FILE.read_text(encoding="utf-8"))
            self.data = {k: v for k, v in raw.items() if isinstance(v, dict)} if isinstance(raw, dict) else {}
        except (OSError, ValueError):
            self.data = {}

    def embeddable(self, name, url):
        """True/False/None for the profile's current idle URL (None = unknown or not checked)."""
        with self.lock:
            e = self.data.get(name)
        if not e or e.get("url") != url:
            return None
        res = e.get("result") or {}
        if res.get("reachable") is False and res.get("final_url") is None and urllib.parse.urlsplit(url).scheme in ("http", "https"):
            # Unreachable from camwall (which runs with host networking): the wall's browser would show its
            # own error page inside the frame, and that error page still fires "load", so say so instead.
            return False
        return res.get("embeddable")

    def get(self, name):
        with self.lock:
            e = self.data.get(name)
            return dict(e) if e else None

    def run(self, name, url, origin, self_hosts):
        """Check in the background (saving a profile never waits for it), then wake the viewers."""
        def go():
            res = idlecheck.check(url, origin, self_hosts)
            with self.lock:
                self.data[name] = {"url": url, "result": res, "ts": round(time.time())}
                try:
                    write_json_atomic(IDLE_CHECKS_FILE, self.data)
                except OSError as e:
                    log(f"{IDLE_CHECKS_FILE.name}: {e}")
            state(name).bump()
        threading.Thread(target=go, daemon=True).start()

    def forget(self, name):
        with self.lock:
            if self.data.pop(name, None) is not None:
                try:
                    write_json_atomic(IDLE_CHECKS_FILE, self.data)
                except OSError:
                    pass


IDLE_CHECKS = IdleChecks()


def lan_addresses():
    """This machine's non-loopback IPv4 addresses (for "open http://<address>:8080 on the screen")."""
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:   # the address of the default route; a UDP connect sends no packet
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))
            ips.add(s.getsockname()[0])
        finally:
            s.close()
    except OSError:
        pass
    out = []
    for ip in ips:
        try:
            a = ipaddress.ip_address(ip)
        except ValueError:
            continue
        if not (a.is_loopback or a.is_link_local or a.is_unspecified):
            out.append(ip)
    return sorted(out, key=lambda x: (not ipaddress.ip_address(x).is_private, x))


def is_local_host(host):
    h = (host or "").strip("[]").lower()
    if h in ("localhost", "") or h.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def streamer_available():
    try:
        # Same host: an up streamer answers in milliseconds. A short timeout keeps the checklist quick
        # where a closed local port is not refused at once (Windows retries for about 2 s).
        with urllib.request.urlopen(streamer_url("/settings/status"), timeout=0.8) as res:
            res.read(1024)
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def admin_password_line():
    """(line number, text) of the [admin] password line in the config file, or (None, None)."""
    try:
        lines = CONFIG.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return None, None
    section = ""
    for i, line in enumerate(lines, 1):
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s.strip("[] ").lower()
        elif section == "admin" and re.match(r"^password\s*=", s):
            if re.match(r'^password\s*=\s*("(change-me)?"|\'(change-me)?\')\s*(#.*)?$', s):   # the placeholders
                return i, s
            return i, 'password = "…"'     # never echo a set password into a web page
    return None, None


def load_setup():
    try:
        d = json.loads(SETUP_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def setup_state(host_header, web_port):
    """The admin home page's "Get started" checklist."""
    cams = cameras()
    st = SETTINGS.get()
    mq = mqtt_status()
    devs = DEVICES.listing()
    layouts = {n: (read_layout(n) or {}) for n in saved_displays()}

    def has_camera_tile(name):
        tiles = layouts.get(name, {}).get("tiles")
        return isinstance(tiles, list) and any(isinstance(t, dict) and t.get("camera") for t in tiles)
    try:
        hp = urllib.parse.urlsplit("//" + (host_header or ""))
        host, port = hp.hostname or "localhost", str(hp.port or web_port)
    except ValueError:
        host, port = "localhost", str(web_port)
    if is_local_host(host):
        screen_urls = [f"http://{ip}:{port}/" for ip in lan_addresses()]
    else:
        screen_urls = [f"http://{host_header}/"]
    via = camwall_config.password_source(CONFIG)
    if via == "file":
        line_no, line = admin_password_line()
        pw_step = {"via": "file", "config": str(CONFIG), "line": line_no, "line_text": line}
    else:   # set (or to be set) as CAMWALL_ADMIN_PASSWORD; the value itself is never sent
        pw_step = {"via": "env", "variable": camwall_config.ADMIN_ENV["password"]}
    default_ids = {t[0] for t in audio_mod.DEFAULT_TONES}
    steps = [
        dict(pw_step, id="password", done=not AUTH.open_mode),
        {"id": "cameras", "done": bool(cams), "count": len(cams)},
        {"id": "mqtt", "done": bool(mq.get("enabled") and mq.get("connected")), "enabled": bool(mq.get("enabled")),
         "error": mq.get("last_error") or ""},
        {"id": "screen", "done": bool(devs), "count": len(devs), "urls": screen_urls},
        {"id": "profile", "done": any(d.get("display") and has_camera_tile(d["display"]) for d in devs),
         "profiles": len(layouts)},
    ]
    optional = [
        {"id": "ring", "done": bool(st["ring"]["mqtt"] or st["ring"]["direct"])},
        {"id": "sounds", "done": any(s["id"] not in default_ids for s in SOUNDS.listing())},
        {"id": "popups", "done": bool(POPUPS.listing())},
        {"id": "idle", "done": any(str(l.get("idle_url") or "").strip() for l in layouts.values())},
    ]
    complete = all(s["done"] for s in steps)
    return {"steps": steps, "optional": optional, "complete": complete,
            "dismissed": bool(load_setup().get("dismissed")), "video": streamer_available()}


def overview():
    """Everything the admin panel shows, in one poll."""
    dashboards = []
    for n in saved_displays():
        lay = read_layout(n) or {}
        tiles = lay.get("tiles") if isinstance(lay.get("tiles"), list) else []
        dashboards.append({
            "name": n, "state": display_status(n), "damaged": not lay,
            "thumb": {"width": lay.get("width", 1280), "height": lay.get("height", 800),
                      "background": lay.get("background", "#000000"),
                      "tiles": [dict({k: t.get(k, 0) for k in ("x", "y", "w", "h")}, camera=t.get("camera"))
                                for t in tiles if isinstance(t, dict)]},
        })
    return {"dashboards": dashboards, "devices": DEVICES.listing(), "mqtt": mqtt_status()}


def ticker():
    """Applies expiries even when nobody is listening, so MQTT state and
    /state stay true."""
    while True:
        time.sleep(1)
        try:
            for st in all_states():
                with st.cond:
                    st.expire_locked()
            POPUPS.expire()
            popup_sound_repeats()
        except Exception as e:
            log(f"ticker: {e}")


# MQTT bridge status; replaced in main by the live bridge manager.
def mqtt_status():
    return {"enabled": False, "connected": False, "last_error": ""}


# ------------------------------------------------------------------ error shape
# Every JSON error answer carries {"error", "code", "message", "hint"}: "error"
# (= message) for older clients, a stable machine "code", a full sentence and,
# when there is one, what to do about it. Never null/undefined/bare "error".
STATUS_CODES = {400: "bad_request", 401: "login_required", 403: "forbidden", 404: "not_found",
                409: "conflict", 413: "too_large", 429: "rate_limited", 500: "server_error",
                502: "streamer_unavailable", 503: "unavailable", 504: "timeout"}
ERROR_HINTS = [
    (re.compile(r"streaming service (is not running|not running)|streamer.*(not running|unavailable)", re.I),
     "streamer_unavailable", "It restarts on its own within a few seconds. If this keeps happening, "
                             "check Settings > Diagnostics."),
    (re.compile(r"did not answer in time|timed? ?out", re.I), "timeout",
     "The device or service is slow or unreachable; try again in a moment."),
    (re.compile(r"does not support that yet", re.I), "not_supported",
     "Restart camwall so the streaming service runs the same version as the web service."),
    (re.compile(r"login required|sign in", re.I), "login_required", "Sign in again."),
    (re.compile(r"too large|larger than", re.I), "too_large", "Use a smaller file or shorter text."),
    (re.compile(r"bad json|must be (a )?JSON", re.I), "bad_request",
     "Reload the page; the request was malformed."),
    (re.compile(r"wrong username or password|401|unauthori[sz]ed", re.I), "auth_failed",
     "Check the user name and password."),
]


def api_error(message, code=None, hint=None, status=400, **extra):
    """An error answer body; send with Handler.send_json(api_error(...), status)."""
    message = str(message or "").strip() or f"The request failed (HTTP {status})."
    out = dict(extra, error=message, message=message, code=code or STATUS_CODES.get(status, "failed"))
    if hint:
        out["hint"] = hint
    return error_shape(out, status)


def error_shape(obj, status=200):
    """Fill in code/message/hint for any answer that is an error. Leaves other
    answers untouched."""
    if not isinstance(obj, dict) or (status < 400 and not obj.get("error")):
        return obj
    raw = obj.get("message") or obj.get("error")
    if not isinstance(raw, str) or not raw.strip() or raw.strip().lower() in ("error", "null", "none", "undefined",
                                                                              "failed"):
        raw = f"The request failed (HTTP {status})." if status >= 400 else "The action failed."
    msg = raw.strip()
    msg = msg[0].upper() + msg[1:]
    out = dict(obj, error=msg, message=msg)
    code, hint = obj.get("code"), obj.get("hint")
    for rx, c, h in ERROR_HINTS:
        if rx.search(msg):
            code = code or c
            hint = hint or h
            break
    out["code"] = code or STATUS_CODES.get(status, "failed")
    if hint:
        out["hint"] = hint
    return out


# ------------------------------------------------------------------ static files
# Text assets are kept compressed in memory with a content ETag; HTML pages get
# their /static/ references stamped with ?v=<hash> so assets can be cached for
# good (a changed file gets a new URL), while pages themselves revalidate.
_static_cache = {}
_static_lock = threading.Lock()
_STATIC_REF = re.compile(r'((?:src|href)="/static/)([A-Za-z0-9_.-]+)(")')
COMPRESSIBLE = ("text/", "application/javascript", "application/json", "image/svg+xml")


def static_entry(path):
    """(body, gzip_body_or_None, etag, ctype) for a file, cached by mtime/size."""
    import gzip
    import hashlib
    st = path.stat()
    key = str(path)
    with _static_lock:
        hit = _static_cache.get(key)
    if hit and hit[0] == (st.st_mtime_ns, st.st_size):
        if path.suffix != ".html" or hit[2] == _html_stamp():
            return hit[1]
    body = path.read_bytes()
    ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if path.suffix == ".js":
        ctype = "application/javascript"
    stamp = None
    if path.suffix == ".html":
        stamp = _html_stamp()
        body = _STATIC_REF.sub(lambda m: f"{m.group(1)}{m.group(2)}?v={_asset_version(m.group(2))}{m.group(3)}",
                               body.decode("utf-8")).encode("utf-8")
    if ctype.startswith("text/") or ctype.endswith("javascript"):
        ctype += "; charset=utf-8"
    etag = '"' + hashlib.sha1(body).hexdigest()[:16] + '"'
    gz = None
    if len(body) > 1024 and ctype.startswith(COMPRESSIBLE):
        gz = gzip.compress(body, 6, mtime=0)
    entry = (body, gz, etag, ctype)
    with _static_lock:
        _static_cache[key] = ((st.st_mtime_ns, st.st_size), entry, stamp)
    return entry


def _asset_version(name):
    p = STATIC / name
    try:
        return static_entry(p)[2].strip('"')[:10] if p.is_file() else "0"
    except OSError:
        return "0"


def _html_stamp():
    """Changes when any non-HTML static file changes (pages then re-stamp)."""
    try:
        return max((f.stat().st_mtime_ns for f in STATIC.iterdir() if f.suffix != ".html"), default=0)
    except OSError:
        return 0


# ------------------------------------------------------------------ access rules
def route_access(method, p):
    """'open' (wall screens, Home Assistant), 'trigger' (open unless the
    trigger key is required) or 'admin' (needs a login)."""
    if not p:
        return "admin"
    if p[0] != "api":
        if p[0] == "sounds":   # /sounds/<file> is fetched by screens; /sounds is the admin page
            return "open" if len(p) == 2 else "admin"
        return "open" if p[0] in OPEN_PAGES else "admin"
    r = p[1:]
    if method in ("GET", "POST"):
        if len(r) == 3 and r[0] == "displays" and r[2] == "show":
            return "trigger"
        if len(r) == 3 and r[0] == "popups" and r[2] in ("on", "off", "toggle"):
            return "trigger"
        if len(r) >= 3 and r[0] == "audio" and r[1] == "players" and (
                r[-1] in ("play", "stop", "pause", "resume", "volume")):
            return "trigger"
    if method == "GET":
        if r in (["config"], ["status"], ["auth"], ["info"], ["sounds"], ["audio", "players"], ["audio", "events"],
                 ["access", "check"]):
            return "open"
        if len(r) == 2 and r[0] in ("displays", "devices"):
            return "open"          # layout read / "am I registered?" (details admin-only)
        if len(r) == 3 and r[0] in ("displays", "devices") and r[2] in ("events", "state"):
            return "open"
        if len(r) == 3 and r[0] == "cameras" and r[2] == "snapshot":
            return "open"
    if method == "POST":
        if r in (["devices", "hello"], ["hint"], ["login"], ["logout"]):
            return "open"
        if len(r) == 3 and r[0] == "displays" and r[2] == "device":
            return "open"
        if len(r) == 3 and r[0] == "cameras" and r[2] == "aspect":
            return "open"
        if r == ["health", "screen"]:
            return "open"          # wall screens report their playback statistics
        if len(r) == 4 and r[0] == "audio" and r[1] == "players" and r[3] == "report":
            return "open"
    return "admin"


# ------------------------------------------------------------------ settings
SETTINGS = settings_mod.Store(DATA / "settings.json", log=log)
AUTH = None  # created in main (needs the data dir)
_login_fail_lock = threading.Lock()


def notify_streamer_reload():
    """Tell the streamer settings.json changed (it also polls the file)."""
    def go():
        try:
            req = urllib.request.Request(streamer_url("/reload"), data=b"", method="POST")
            urllib.request.urlopen(req, timeout=3).close()
        except (urllib.error.URLError, OSError, ValueError):
            pass
    threading.Thread(target=go, daemon=True).start()


# ------------------------------------------------------------------ diagnostics
SCREENS = screenstats.ScreenStats()
CAM_ACTIONS = {"retry", "stop", "wake", "test", "snapshot", "control", "device"}
_health_cache = {"at": 0.0, "data": None}
_health_lock = threading.Lock()
_selftest_lock = threading.Lock()
NOT_SUPPORTED = "this streaming service version does not support that yet"


def streamer_call(method, path, body=None, timeout=5.0, limit=1024 * 1024):
    """(status, dict) from the streamer's internal API; never raises."""
    data = None if body is None else json.dumps(body).encode()
    hdrs = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(streamer_url(path), data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            status, raw = res.status, res.read(limit)
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read(limit)
        e.close()
    except socket.timeout:
        return 504, {"error": "the streaming service did not answer in time"}
    except (urllib.error.URLError, OSError, ValueError):
        return 502, {"error": "the streaming service is not running (it may be restarting)"}
    try:
        out = json.loads(raw or b"{}")
    except ValueError:
        return (404, {"error": NOT_SUPPORTED}) if status == 404 else \
            (502, {"error": "unexpected answer from the streaming service"})
    if not isinstance(out, dict):
        out = {"data": out}
    if status == 404 and out.get("error") == "not found":
        out = {"error": NOT_SUPPORTED}
    return status, out


def camera_action(cam_id, action, body=None):
    """retry | stop | wake | test | snapshot | control | device (admin UI and Home Assistant)."""
    if not CAMERA_ID.match(str(cam_id)) or action not in CAM_ACTIONS:
        return {"error": "unknown camera or action"}
    slow = action in ("snapshot", "control", "device")
    _, out = streamer_call("POST", f"/cameras/{cam_id}/{action}", body if body is not None else {},
                           timeout=60 if slow else 8)
    _streamer_cache["at"] = 0.0     # the next /api/config shows the new state
    if "error" not in out:
        log(f"camera {cam_id}: {action} requested")
    return out


def compose_health():
    """GET /api/health: the streamer's numbers + wall screens + verdicts (cached 2 s)."""
    with _health_lock:
        if _health_cache["data"] is not None and time.monotonic() - _health_cache["at"] < 2:
            return _health_cache["data"]
    status, h = streamer_call("GET", "/health", timeout=3, limit=4 * 1024 * 1024)
    available = status == 200 and isinstance(h.get("system"), dict)
    err = h.get("error")
    if not available:
        h = {}
    server = {"uptime_s": h.get("uptime_s"), "versions": dict(h.get("versions") or {}, web=VERSION),
              "system": h.get("system") or {}, "encoder": h.get("encoder") or {},
              "history": h.get("history") or {}, "video": h.get("video"), "why": h.get("why")}
    cams = h.get("cameras") if isinstance(h.get("cameras"), dict) else {}
    listed = streamer_cameras() or []
    for c in listed:                        # age and source of each camera's still
        if isinstance(cams.get(c["id"]), dict):
            cams[c["id"]]["still_at"], cams[c["id"]]["still_source"] = c.get("still_at"), c.get("still_source")
    screens = SCREENS.snapshot()
    try:
        verdicts = list(verdict.diagnose(server, cams, screens))
    except Exception as e:  # a rule bug must never break the page
        log(f"health: verdict rules failed: {type(e).__name__}: {e}", "ERROR")
        verdicts = []
    if not available:
        verdicts.insert(0, {"camera": None, "screen": None, "side": "server", "severity": "bad",
                            "text": "The streaming service is not answering: " + str(err or "is it restarting?"),
                            "evidence": []})
    for c in listed:      # no ingest numbers (video not running): still list the camera and its still
        if c["id"] not in cams:
            cams[c["id"]] = {k: c.get(k) for k in ("id", "name", "kind", "state", "error", "still_at", "still_source")}
    data = {"generated_at": time.time(), "available": available, "server": server, "cameras": cams,
            "screens": screens, "verdicts": verdicts}
    with _health_lock:
        _health_cache.update(at=time.monotonic(), data=data)
    return data


def health_brief():
    """{"cpu_pct", "gpu_pct"} for the Home Assistant sensors, or None."""
    try:
        sysd = compose_health()["server"]["system"]
    except Exception:
        return None
    if not sysd:
        return None
    return {"cpu_pct": (sysd.get("host") or {}).get("cpu_pct"),
            "gpu_pct": (sysd.get("gpu") or {}).get("busy_pct")}


def recent_logs(camera=None, n=400, source="all"):
    lines = []
    if source in ("all", "streamer"):
        q = f"/logs?n={int(n)}" + (f"&camera={camera}" if camera else "")
        status, out = streamer_call("GET", q, timeout=3, limit=4 * 1024 * 1024)
        if status == 200 and isinstance(out.get("lines"), list):
            lines += out["lines"]
        else:
            lines.append({"t": time.time(), "src": "web", "level": "WARNING",
                          "msg": "streamer log unavailable: " + str(out.get("error") or status)})
    if source in ("all", "web"):
        with WEB_LOG_LOCK:
            own = list(WEB_LOG)
        if camera:
            own = [x for x in own if camera in x["msg"]]
        lines += own
    lines.sort(key=lambda x: x.get("t") or 0)
    return lines[-int(n):]


def run_selftest():
    """streamer.py --selftest --no-e2e in a separate process: it builds and
    frees its own test pipelines and does not touch the running cameras."""
    if not _selftest_lock.acquire(blocking=False):
        return {"error": "a self-test is already running"}
    try:
        import subprocess
        script = ROOT.parent / "streamer" / "streamer.py"
        if not script.exists():
            return {"error": "the streamer is not installed next to the web service"}
        try:
            res = subprocess.run([sys.executable, str(script), "--selftest", "--no-e2e"], capture_output=True,
                                 text=True, timeout=180, env=dict(os.environ, CAMWALL_DEBUG=""))
        except subprocess.TimeoutExpired:
            return {"error": "the self-test did not finish within 3 minutes"}
        except OSError as e:
            return {"error": f"cannot run the self-test: {e.strerror or e}"}
        out = redact_text((res.stdout or "") + ("\n" + res.stderr if res.stderr else ""))
        return {"rc": res.returncode, "ok": res.returncode == 0, "output": out[-64000:]}
    finally:
        _selftest_lock.release()


def mqtt_test(params):
    """POST /api/mqtt/test: try the values typed in the form (not yet saved).
    An empty or masked password with an unchanged host/user means the saved one."""
    import ha_mqtt
    saved = SETTINGS.get().get("mqtt") or {}
    host = str(params.get("host") or "").strip()
    user = str(params.get("username") or "").strip()
    pw = params.get("password")
    if not isinstance(pw, str) or pw in ("", settings_mod.MASK):
        same = host == str(saved.get("host") or "").strip() and user == str(saved.get("username") or "").strip()
        pw = saved.get("password") or "" if same else ""
    if len(host) > 253 or len(user) > 200 or len(pw) > 500:
        return {"ok": False, "stage": "input", "code": "too_long", "error": "A field is too long."}
    res = ha_mqtt.test_connection(host, params.get("port") or 1883, user, pw, timeout=5.0)
    log(f"mqtt: test connection to {host or '?'}: {res['code']}")
    return res


def debug_report():
    """Everything useful for remote help, secrets masked."""
    _, st = streamer_call("GET", "/settings/status", timeout=3)
    return {"generated_at": time.time(), "versions": {"web": VERSION, "python": sys.version.split()[0]},
            "health": compose_health(), "logs": recent_logs(n=400),
            "settings": settings_mod.redact(SETTINGS.get()), "settings_status": st,
            "ring": streamer_call("GET", "/ring/status", timeout=3)[1]}


SETTINGS.hooks.append(notify_streamer_reload)
SETTINGS.hooks.append(lambda: (_streamer_cache.update(at=0.0), emit()))


# ------------------------------------------------------------------ handler

class Handler(BaseHTTPRequestHandler):
    server_version = "camwall"

    def log_message(self, fmt, *args):
        if os.environ.get("CAMWALL_QUIET"):
            return
        super().log_message(fmt, *args)

    def send_json(self, obj, status=200):
        body = json.dumps(error_shape(obj, status)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_file(self, path):
        """Static file or page: ETag + 304, gzip when accepted, and long-lived
        caching for versioned (?v=) asset URLs."""
        try:
            body, gz, etag, ctype = static_entry(path)
        except OSError:
            return self.send_json({"error": "not found"}, 404)
        versioned = "v=" in (self.path.split("?", 1)[1] if "?" in self.path else "")
        cache = "public, max-age=31536000, immutable" if versioned and path.suffix != ".html" else "no-cache"
        inm = self.headers.get("If-None-Match") or ""
        if etag in [t.strip().removeprefix("W/") for t in inm.split(",")]:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return
        use_gz = gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        out = gz if use_gz else body
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Cache-Control", cache)
        self.send_header("ETag", etag)
        if gz is not None:
            self.send_header("Vary", "Accept-Encoding")
        if use_gz:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(out)

    def parts(self):
        return [p for p in self.path.split("?", 1)[0].split("/") if p]

    def query(self):
        q = self.path.split("?", 1)[1] if "?" in self.path else ""
        return {k: v[-1] for k, v in urllib.parse.parse_qs(q).items()}

    def display_path(self, name):
        if not NAME.match(name):
            return None
        return DISPLAYS / f"{name}.json"

    def read_body(self, limit):
        """Returns bytes, or None after sending an error response."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self.send_json({"error": "bad size"}, 400)
            return None
        if length > limit:
            # Read (a bounded amount of) the body first: closing with unread
            # data makes the client see a connection reset, not this answer.
            self.close_connection = True
            left = min(length, 4 * 1024 * 1024)
            while left > 0:
                chunk = self.rfile.read(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
            self.send_json({"error": "request too large"}, 413)
            return None
        return self.rfile.read(length) if length else b""

    def params(self):
        """Query string merged with an optional JSON object body (body wins).
        Returns None after sending an error response."""
        body = self.read_body(16 * 1024)
        if body is None:
            return None
        params = self.query()
        if body.strip():
            try:
                data = json.loads(body)
            except ValueError:
                self.send_json({"error": "bad json"}, 400)
                return None
            if not isinstance(data, dict):
                self.send_json({"error": "body must be a JSON object"}, 400)
                return None
            params.update(data)
        return params

    # ------------------------------------------------------------- access
    def redirect(self, location):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def cookie(self, name):
        try:
            c = SimpleCookie(self.headers.get("Cookie") or "")
        except CookieError:
            return None
        return c[name].value if name in c else None

    def gate(self, method):
        """True if the request may proceed; otherwise the 401/redirect is sent."""
        p = self.parts()
        kind = route_access(method, p)
        self.admin = AUTH.valid(self.cookie(auth_mod.COOKIE))
        if kind == "open" or self.admin:
            return True
        if kind == "trigger":
            if AUTH.trigger_ok(self.query().get("key") or self.headers.get("X-Camwall-Key")):
                return True
            self.send_json({"error": "trigger key required"}, 401)
            return False
        if p[:1] == ["api"]:
            self.send_json({"error": "login required"}, 401)
        else:
            self.redirect("/login?next=" + urllib.parse.quote(self.path.split("?", 1)[0] or "/"))
        return False

    # ------------------------------------------------------------- GET
    def do_GET(self):
        p = self.parts()
        if not p and DEVICES.get(self.cookie_id() or "") is not None:
            # A registered wall screen whose start URL is just the server address.
            return self.redirect("/device")
        if not self.gate("GET"):
            return
        if p[:1] == ["api"]:
            return self.api_get(p)
        if p[:1] == ["static"] and len(p) == 2:
            path = (STATIC / p[1]).resolve()
            if path.parent == STATIC and path.is_file():
                return self.send_file(path)
            return self.send_json({"error": "not found"}, 404)
        if p[:1] == ["sounds"] and len(p) == 2:
            return self.send_sound(p[1])
        page = PAGES.get(p[0] if p else "")
        if page and len(p) <= 2:
            return self.send_file(STATIC / page)
        self.send_json({"error": "not found"}, 404)

    def cookie_id(self):
        return self.cookie(COOKIE)

    def api_get(self, p):
        if p == ["api", "sounds"]:
            return self.send_json({"sounds": SOUNDS.listing()})
        if p == ["api", "audio", "players"]:
            return self.send_json({"players": AUDIO.listing()})
        if p == ["api", "audio", "events"]:
            return self.audio_events()
        if len(p) == 5 and p[:3] == ["api", "audio", "players"] and p[4] in audio_mod.CMDS:
            return self.audio_command(urllib.parse.unquote(p[3]), p[4])  # GET form for URL-only callers
        if p == ["api", "info"]:
            return self.send_json({"server_id": SERVER_ID, "name": "Camwall", "version": VERSION})
        if p == ["api", "auth"]:
            a = {"open_mode": AUTH.open_mode, "logged_in": self.admin and not AUTH.open_mode, "admin": self.admin}
            if AUTH.open_mode:   # for the warning bar: set it as CAMWALL_ADMIN_PASSWORD ("env") or in the file
                a["password_via"] = camwall_config.password_source(CONFIG)
            return self.send_json(a)
        if p == ["api", "settings"]:
            return self.send_json(dict(settings_mod.redact(SETTINGS.get()), mtime=SETTINGS.mtime()))
        if p == ["api", "settings", "status"]:
            return self.settings_status()
        if p == ["api", "access"]:
            return self.send_json(AUTH.access)
        if p == ["api", "access", "check"]:
            # Lets clients (the Home Assistant integration) validate a trigger key without side effects.
            # Mirrors gate(): with the admin open (no password) everyone passes, key or not.
            required = bool(AUTH.access.get("trigger_key_required")) and not AUTH.open_mode
            if self.admin or AUTH.trigger_ok(self.query().get("key") or self.headers.get("X-Camwall-Key")):
                return self.send_json({"ok": True, "key_required": required})
            return self.send_json({"ok": False, "key_required": required, "error": "trigger key required"}, 401)
        if p == ["api", "overview"]:
            return self.send_json(overview())
        if p == ["api", "setup"]:
            return self.send_json(setup_state(self.headers.get("Host"), WEB_PORT))
        if p == ["api", "devices"]:
            return self.send_json(DEVICES.listing())
        if len(p) == 3 and p[1] == "devices":
            d = DEVICES.get(p[2])
            if not d:
                return self.send_json({"error": "no such device"}, 404)
            # Wall screens may ask whether they are registered; details are admin-only.
            return self.send_json(d if self.admin else {"id": d["id"]})
        if len(p) == 4 and p[1] == "devices" and p[3] == "events":
            return self.device_events(p[2])
        if p == ["api", "config"]:
            try:
                return self.send_json(public_config())
            except (OSError, ValueError, KeyError) as e:
                return self.send_json({"error": f"config: {e}"}, 500)
        if p == ["api", "displays"]:
            return self.send_json(saved_displays())
        if p == ["api", "status"]:
            return self.send_json({
                "displays": {n: display_status(n) for n in saved_displays()},
                "popups": [{"id": x["id"], "on": x["on"], "seconds_left": x["seconds_left"]}
                           for x in POPUPS.listing()],
                "mqtt": mqtt_status(),
            })
        if p == ["api", "mqtt"]:
            return self.send_json(mqtt_status())
        if len(p) == 4 and p[:2] == ["api", "cameras"] and p[3] == "snapshot":
            return self.snapshot(p[2])
        if p == ["api", "ring", "status"]:
            return self.ring_status()
        if p == ["api", "ring", "discovered"]:
            status, out = streamer_call("GET", "/ring/discovered", timeout=3)
            return self.send_json(out, 200 if status == 200 else 502)
        if len(p) == 4 and p[:2] == ["api", "cameras"] and p[3] in ("stats", "test", "device"):
            if not CAMERA_ID.match(p[2]):
                return self.send_json({"error": "bad camera id"}, 400)
            status, out = streamer_call("GET", f"/cameras/{p[2]}/{p[3]}", timeout=45 if p[3] == "device" else 4)
            return self.send_json(out, 200 if status == 200 else 502)
        if p == ["api", "logs"]:
            q = self.query()
            cam = q.get("camera") or None
            if cam and not CAMERA_ID.match(cam):
                return self.send_json({"error": "bad camera id"}, 400)
            try:
                n = max(1, min(int(q.get("n") or 400), 2000))
            except ValueError:
                n = 400
            src = q.get("source") if q.get("source") in ("all", "web", "streamer") else "all"
            return self.send_json({"lines": recent_logs(cam, n, src)})
        if p == ["api", "health"]:
            return self.send_json(compose_health())
        if p == ["api", "debug-report"]:
            return self.send_json(debug_report())
        if p == ["api", "popups"]:
            return self.send_json(POPUPS.listing())
        if len(p) == 3 and p[1] == "popups":
            info = POPUPS.get(p[2])
            return self.send_json(info) if info else self.send_json({"error": "not found"}, 404)
        if len(p) == 4 and p[1] == "popups":
            return self.popup_command(p[2], p[3])  # GET equivalent for URL-only callers
        if len(p) == 4 and p[1] == "displays" and p[3] == "show":
            return self.show(p[2])  # GET equivalent for URL-only callers
        if len(p) >= 3 and p[1] == "displays":
            path = self.display_path(p[2])
            if not path:
                return self.send_json({"error": "bad display name"}, 400)
            if len(p) == 3 and path.is_file():
                layout = read_layout(p[2])
                if layout is None:
                    return self.send_json({"error": "layout file is damaged"}, 500)
                return self.send_json(layout)
            if p[3:] == ["events"]:
                return self.events(p[2])
            if p[3:] == ["state"]:
                if not path.is_file():
                    return self.send_json({"error": f"no display {p[2]}"}, 404)
                return self.send_json(display_status(p[2]))
        return self.send_json({"error": "not found"}, 404)

    def events(self, name):
        """SSE stream of the display's state. One (daemon) thread per client."""
        st = state(name)
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        st.add_viewer(1)
        # Permanent-link viewers are the profile's audio player; a /device
        # page (?via=device) gets its audio on the device stream instead.
        sub = None if self.query().get("via") == "device" else AUDIO.subscribe("profile", name, st.cond)
        try:
            with st.cond:
                snap, ver = st.snapshot_locked(), st.version
            self.wfile.write(b"retry: 3000\n\n")
            self.write_event(snap, name)
            last = time.monotonic()
            while True:
                with st.cond:
                    while True:
                        st.expire_locked()
                        if st.version != ver or (sub and sub.queue):
                            break
                        now = time.monotonic()
                        timeout = PING_EVERY - (now - last)
                        if st.until is not None:
                            timeout = min(timeout, st.until - now + 0.01)
                        if timeout <= 0:
                            break
                        st.cond.wait(min(timeout, 2.0))
                        if self.client_gone():
                            return
                    changed_ = st.version != ver
                    snap, ver = st.snapshot_locked(), st.version
                if sub and sub.queue:
                    self.write_audio(sub)
                if changed_:
                    self.write_event(snap, name)
                elif time.monotonic() - last >= PING_EVERY - 0.05:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                last = time.monotonic()
        except (OSError, ValueError):
            pass  # client went away (BrokenPipe/ConnectionReset) or socket closed
        finally:
            st.add_viewer(-1)
            if sub:
                AUDIO.unsubscribe(sub)

    def write_audio(self, sub):
        """Audio commands for this screen: delivered once, never replayed."""
        while sub.queue:
            cmd = sub.queue.popleft()
            self.wfile.write(b"event: audio\ndata: " + json.dumps(cmd).encode() + b"\n\n")
        self.wfile.flush()

    def device_events(self, did):
        """SSE for a /device page: {"device": {id, code, name, display}} on
        connect and whenever it changes; {"device": null} if it is forgotten."""
        if DEVICES.get(did) is None:
            return self.send_json({"error": "no such device"}, 404)
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        DEVICES.add_online(did, 1)
        cond = DEVICES.cond
        sub = AUDIO.subscribe("device", did, cond)
        try:
            self.wfile.write(b"retry: 3000\n\n")
            sent, last = None, time.monotonic()
            while True:
                with cond:
                    d = DEVICES.devices.get(did)
                    ver = DEVICES.version
                payload = {"device": dict({k: d.get(k) for k in ("id", "code", "name", "display", "w", "h")},
                                          rotation=d.get("rotation", 0)) if d else None}
                if payload != sent:
                    self.wfile.write(b"data: " + json.dumps(payload).encode() + b"\n\n")
                    self.wfile.flush()
                    sent, last = payload, time.monotonic()
                    if d is None:
                        return
                with cond:
                    while DEVICES.version == ver and not sub.queue:
                        timeout = PING_EVERY - (time.monotonic() - last)
                        if timeout <= 0:
                            break
                        cond.wait(min(timeout, 2.0))
                        if self.client_gone():
                            return
                if sub.queue:
                    self.write_audio(sub)
                    last = time.monotonic()
                if time.monotonic() - last >= PING_EVERY:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last = time.monotonic()
        except (OSError, ValueError):
            pass
        finally:
            AUDIO.unsubscribe(sub)
            DEVICES.add_online(did, -1)

    def device_hello(self):
        params = self.params()
        if params is None:
            return
        try:
            rep = parse_size_report(params)
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        ip = self.client_address[0]
        try:
            loopback = ipaddress.ip_address(ip).is_loopback
        except ValueError:
            loopback = True
        proxied = any(self.headers.get(h) for h in ("X-Forwarded-For", "Forwarded", "X-Real-IP"))
        direct = not loopback and not proxied
        mac = lookup_mac(ip) if direct else None
        dev, how = DEVICES.hello([params.get("id"), self.cookie_id()], rep, ip, mac, direct)
        body = json.dumps({k: dev.get(k) for k in ("id", "code", "name", "display", "w", "h", "mac")}
                          | {"how": how}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Set-Cookie", f"{COOKIE}={dev['id']}; Max-Age=315360000; Path=/; SameSite=Lax")
        self.end_headers()
        self.wfile.write(body)

    def device_put(self, did):
        body = self.read_body(16 * 1024)
        if body is None:
            return
        try:
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            dev = DEVICES.get(did)
            if dev is None:
                return self.send_json({"error": "no such device"}, 404)
            new = data.pop("new_display", None)
            source = data.pop("duplicate_from", None)
            if new is not None:
                # Bind to a NEW profile at the device's reported size: blank,
                # or a scaled copy of `duplicate_from`.
                w, h = dev.get("ew") or 1280, dev.get("eh") or 800  # effective (rotated) size
                if source:
                    duplicate_display(source, new, w, h)
                else:
                    if not isinstance(new, str) or not NAME.match(new) or new in RESERVED:
                        raise ValueError("bad profile name")
                    path = DISPLAYS / f"{new}.json"
                    if path.exists():
                        raise FileExistsError(f"profile {new} already exists")
                    write_json_atomic(path, new_layout(w, h))
                    state(new).bump_layout()
                data["display"] = new
            self.send_json(DEVICES.update(did, data))
        except FileExistsError as e:
            self.send_json({"error": str(e)}, 409)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except LookupError as e:
            self.send_json({"error": str(e)}, 404)

    def display_duplicate(self, name):
        params = self.params()
        if params is None:
            return
        try:
            self.send_json(duplicate_display(name, params.get("name"), params.get("width"), params.get("height")), 201)
        except FileExistsError as e:
            self.send_json({"error": str(e)}, 409)
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except LookupError as e:
            self.send_json({"error": str(e)}, 404)

    def display_report(self, name):
        params = self.params()
        if params is None:
            return
        if not NAME.match(name) or not (DISPLAYS / f"{name}.json").is_file():
            return self.send_json({"error": f"no display {name}"}, 404)
        try:
            rep = parse_size_report(params)
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        rep["ts"] = round(time.time())
        REPORTS.put(name, rep)
        emit()
        self.send_json({"ok": True})

    def client_gone(self):
        """True once the SSE client has closed its end (EOF is readable)."""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return not self.connection.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    def write_event(self, snap, name):
        idle = str((read_layout(name) or {}).get("idle_url") or "").strip()
        snap = dict(snap, popups=POPUPS.for_display(name),
                    idle_embeddable=IDLE_CHECKS.embeddable(name, idle) if idle else None)
        self.wfile.write(b"data: " + json.dumps(snap).encode() + b"\n\n")
        self.wfile.flush()

    # ------------------------------------------------------------- PUT / DELETE
    def do_PUT(self):
        if not self.gate("PUT"):
            return
        p = self.parts()
        if p == ["api", "settings"]:
            return self.settings_put()
        if p == ["api", "access"]:
            params = self.params()
            if params is None:
                return
            return self.send_json(AUTH.set_access(params.get("trigger_key_required"), bool(params.get("regenerate"))))
        if p == ["api", "setup"]:
            params = self.params()
            if params is None:
                return
            if not isinstance(params.get("dismissed"), bool):
                return self.send_json({"error": "dismissed must be true or false"}, 400)
            write_json_atomic(SETUP_FILE, dict(load_setup(), dismissed=params["dismissed"]))
            return self.send_json(setup_state(self.headers.get("Host"), WEB_PORT))
        if len(p) == 3 and p[:2] == ["api", "sounds"]:
            params = self.params()
            if params is None:
                return
            try:
                return self.send_json(SOUNDS.update(p[2], params))
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
            except LookupError as e:
                return self.send_json({"error": str(e)}, 404)
        if len(p) == 3 and p[:2] == ["api", "popups"]:
            return self.popup_put(p[2])
        if len(p) == 3 and p[:2] == ["api", "devices"]:
            return self.device_put(p[2])
        path = self.display_path(p[2]) if len(p) == 3 and p[:2] == ["api", "displays"] else None
        if not path:
            return self.send_json({"error": "bad display name"}, 400)
        if p[2] in RESERVED:
            return self.send_json({"error": f'"{p[2]}" is reserved'}, 400)
        body = self.read_body(MAX_BODY)
        if body is None:
            return
        try:
            layout = json.loads(body)
        except ValueError:
            return self.send_json({"error": "bad json"}, 400)
        if not isinstance(layout, dict) or not isinstance(layout.get("tiles"), list):
            return self.send_json({"error": "bad layout"}, 400)
        idle = layout.get("idle_url")
        if idle not in (None, "") and not (isinstance(idle, str) and IDLE_URL.match(idle.strip())):
            return self.send_json({"error": "the idle page must be an http:// or https:// address"}, 400)
        bad = live_indicator_error(layout)
        if bad:
            return self.send_json({"error": bad}, 400)
        write_json_atomic(path, layout)
        state(p[2]).bump_layout()
        idle = (idle or "").strip()
        if not idle:
            IDLE_CHECKS.forget(p[2])
        elif (IDLE_CHECKS.get(p[2]) or {}).get("url") != idle:
            IDLE_CHECKS.run(p[2], idle, self.origin(), self.self_hosts())   # never blocks saving
        self.send_json({"ok": True})

    def origin(self):
        """camwall's address as this browser sees it (wall screens use the same one)."""
        proto = "https" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else "http"
        return f"{proto}://{self.headers.get('Host') or '127.0.0.1:%d' % WEB_PORT}"

    def self_hosts(self):
        hosts = {"localhost", "127.0.0.1", "::1"} | set(lan_addresses())
        try:
            h = urllib.parse.urlsplit("//" + (self.headers.get("Host") or "")).hostname
            if h:
                hosts.add(h)
        except ValueError:
            pass
        return hosts

    def do_DELETE(self):
        if not self.gate("DELETE"):
            return
        p = self.parts()
        if len(p) == 3 and p[:2] == ["api", "sounds"]:
            if not SOUNDS.delete(p[2]):
                return self.send_json({"error": "not found"}, 404)
            emit()
            return self.send_json({"ok": True})
        if len(p) == 3 and p[:2] == ["api", "popups"]:
            if not POPUPS.delete(p[2]):
                return self.send_json({"error": "not found"}, 404)
            return self.send_json({"ok": True})
        if len(p) == 3 and p[:2] == ["api", "devices"]:
            if not DEVICES.delete(p[2]):
                return self.send_json({"error": "not found"}, 404)
            return self.send_json({"ok": True})
        path = self.display_path(p[2]) if len(p) == 3 and p[:2] == ["api", "displays"] else None
        if not path or not path.is_file():
            return self.send_json({"error": "not found"}, 404)
        path.unlink()
        IDLE_CHECKS.forget(p[2])
        DEVICES.clear_display(p[2])  # bound devices fall back to the waiting page
        st = state(p[2])
        st.set_show("default", 0)
        st.bump_layout()
        self.send_json({"ok": True})

    # ------------------------------------------------------------- POST
    def do_POST(self):
        if not self.gate("POST"):
            return
        p = self.parts()
        if p == ["api", "hint"]:
            return self.hint()
        if p == ["api", "login"]:
            return self.login()
        if p == ["api", "logout"]:
            AUTH.logout(self.cookie(auth_mod.COOKIE))
            self.send_response(200)
            self.send_header("Set-Cookie", AUTH.cookie_header("", clear=True))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return
        if p == ["api", "cameras", "probe"]:
            return self.camera_probe()
        if p == ["api", "cameras", "snapshot-test"]:
            return self.snapshot_test()
        if p == ["api", "health", "screen"]:
            body = self.read_body(16 * 1024)
            if body is None:
                return
            try:
                data = json.loads(body or b"{}")
                if not isinstance(data, dict):
                    raise ValueError("body must be a JSON object")
                return self.send_json(SCREENS.report(data, self.client_address[0]))
            except ValueError as e:
                return self.send_json({"error": str(e)[:200]}, 400)
        if p == ["api", "selftest"]:
            return self.send_json(run_selftest())
        if p == ["api", "mqtt", "test"]:
            params = self.params()
            if params is None:
                return
            res = mqtt_test(params)
            return self.send_json(res, 200 if res.get("ok") or res.get("stage") != "input" else 400)
        if len(p) == 4 and p[:2] == ["api", "cameras"] and p[3] in CAM_ACTIONS:
            if not CAMERA_ID.match(p[2]):
                return self.send_json({"error": "bad camera id"}, 400)
            params = self.params()
            if params is None:
                return
            body = None
            if p[3] == "control":
                body = {"what": params.get("what"), "on": params.get("on")}
            return self.send_json(camera_action(p[2], p[3], body))
        if p == ["api", "idle-check"]:
            # Admin only (route_access): the server fetches a user-supplied URL. By design an
            # admin-only LAN tool; private addresses stay allowed (idle pages live on the LAN).
            params = self.params()
            if params is None:
                return
            url = params.get("url")
            if not isinstance(url, str) or len(url) > 2048:
                return self.send_json({"error": "url is required"}, 400)
            return self.send_json(idlecheck.check(url, self.origin(), self.self_hosts()))
        if p == ["api", "restart"]:
            # The streaming service exits and the container (web included) restarts.
            try:
                req = urllib.request.Request(streamer_url("/restart"), data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=5) as res:
                    res.read()
                return self.send_json({"ok": True})
            except urllib.error.HTTPError as e:
                e.close()
                return self.send_json({"error": f"restart refused ({e.code})"}, 502)
            except (urllib.error.URLError, OSError, ValueError):
                return self.send_json({"error": "streaming service not running"}, 502)
        if p == ["api", "sounds"]:
            return self.sound_upload()
        if len(p) == 5 and p[:3] == ["api", "audio", "players"] and p[4] in audio_mod.CMDS:
            return self.audio_command(urllib.parse.unquote(p[3]), p[4])
        if len(p) == 5 and p[:3] == ["api", "audio", "players"] and p[4] == "report":
            params = self.params()
            if params is None:
                return
            pid = urllib.parse.unquote(p[3])
            if not AUDIO.exists(pid) or pid == "all":
                return self.send_json({"error": "no such player"}, 404)
            try:
                return self.send_json(AUDIO.report(pid, params))
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
        if len(p) == 4 and p[:2] == ["api", "displays"] and p[3] == "show":
            return self.show(p[2])
        if len(p) == 4 and p[:2] == ["api", "popups"]:
            return self.popup_command(p[2], p[3])
        if p == ["api", "devices", "hello"]:
            return self.device_hello()
        if len(p) == 3 and p[:2] == ["api", "ring"] and p[2] in RING_ACTIONS:
            return self.ring_action(p[2])
        if len(p) == 4 and p[:2] == ["api", "cameras"] and p[3] == "aspect":
            params = self.params()
            if params is None:
                return
            try:
                changed_ = SHAPES.put(p[2], params.get("width"), params.get("height"))
            except ValueError as e:
                return self.send_json({"error": str(e)}, 400)
            return self.send_json({"ok": True, "changed": changed_})
        if len(p) == 4 and p[:2] == ["api", "displays"] and p[3] == "duplicate":
            return self.display_duplicate(p[2])
        if len(p) == 4 and p[:2] == ["api", "displays"] and p[3] == "device":
            return self.display_report(p[2])
        self.send_json({"error": "not found"}, 404)

    def show(self, name):
        params = self.params()
        if params is None:
            return
        try:
            self.send_json(apply_show(name, params.get("show", "cameras"), params.get("seconds", 0)))
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except LookupError as e:
            self.send_json({"error": str(e)}, 404)

    def popup_put(self, pid):
        body = self.read_body(16 * 1024)
        if body is None:
            return
        try:
            data = json.loads(body or b"{}")
            p, created = POPUPS.put(pid, data)
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        self.send_json(p, 201 if created else 200)

    def popup_command(self, pid, action):
        if action not in ("on", "off", "toggle"):
            return self.send_json({"error": "not found"}, 404)
        params = self.params()
        if params is None:
            return
        try:
            self.send_json(POPUPS.command(pid, action, params.get("seconds"), params.get("display")))
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except LookupError as e:
            self.send_json({"error": str(e)}, 404)

    def send_sound(self, fname):
        return SOUNDS.serve(self, fname) if "SOUNDS" in globals() else self.send_json({"error": "not found"}, 404)

    # ------------------------------------------------------------- audio
    def audio_command(self, pid, cmd):
        params = self.params()
        if params is None:
            return
        try:
            self.send_json(AUDIO.command(pid, cmd, params, SOUNDS))
        except ValueError as e:
            self.send_json({"error": str(e)}, 400)
        except LookupError as e:
            self.send_json({"error": str(e)}, 404)

    def sound_upload(self):
        """POST /api/sounds?name=Doorbell&volume=0.8 with the raw file as body."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0:
            return self.send_json({"error": "empty upload"}, 400)
        if length > audio_mod.MAX_SOUND:
            self.close_connection = True  # do not read 10+ MB just to refuse it
            return self.send_json({"error": "file is larger than 10 MB"}, 413)
        data = self.rfile.read(length)
        q = self.query()
        try:
            snd = SOUNDS.add(q.get("name", ""), data, q.get("volume"))
        except ValueError as e:
            return self.send_json({"error": str(e)}, 400)
        emit()
        self.send_json(snd, 201)

    def audio_events(self):
        """SSE: the full player object whenever any player changes."""
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        sent = {}
        try:
            self.wfile.write(b"retry: 3000\n\n")
            last = time.monotonic()
            ver = None
            while True:
                if ver is not None:
                    with AUDIO.cond:
                        while AUDIO.version == ver:
                            timeout = PING_EVERY - (time.monotonic() - last)
                            if timeout <= 0:
                                break
                            AUDIO.cond.wait(min(timeout, 2.0))
                            if self.client_gone():
                                return
                with AUDIO.cond:
                    ver = AUDIO.version
                wrote = False
                players = AUDIO.listing()
                for pl in players:
                    if sent.get(pl["id"]) != pl:
                        sent[pl["id"]] = pl
                        self.wfile.write(b"data: " + json.dumps(pl).encode() + b"\n\n")
                        wrote = True
                for gone in set(sent) - {pl["id"] for pl in players}:
                    del sent[gone]
                    self.wfile.write(b"data: " + json.dumps({"id": gone, "removed": True}).encode() + b"\n\n")
                    wrote = True
                if not wrote and time.monotonic() - last >= PING_EVERY - 0.05:
                    self.wfile.write(b": ping\n\n")
                    wrote = True
                if wrote:
                    self.wfile.flush()
                    last = time.monotonic()
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------- login / settings
    def login(self):
        params = self.params()
        if params is None:
            return
        if AUTH.open_mode:
            return self.send_json({"ok": True, "open_mode": True})
        value = AUTH.check_login(params.get("username"), params.get("password"))
        if not value:
            with _login_fail_lock:   # slow down guessing: one wrong answer per second overall
                time.sleep(1.0)
            return self.send_json({"error": "wrong username or password"}, 401)
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("Set-Cookie", AUTH.cookie_header(value))
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def settings_put(self):
        """Partial update of whole sections; never logs or echoes secrets."""
        body = self.read_body(MAX_BODY)
        if body is None:
            return
        try:
            patch = json.loads(body)
        except ValueError:
            return self.send_json({"error": "bad json"}, 400)
        data, errs = SETTINGS.update(patch)
        if errs:
            return self.send_json({"error": "invalid settings", "errors": errs}, 400)
        self.send_json({"ok": True, "settings": dict(settings_mod.redact(data), mtime=SETTINGS.mtime())})

    def settings_status(self):
        """The streamer's view of the settings (applied, restart needed, errors)."""
        try:
            with urllib.request.urlopen(streamer_url("/settings/status"), timeout=3) as res:
                data = json.loads(res.read(256 * 1024))
            if not isinstance(data, dict):
                raise ValueError
            data["available"] = True
        except (urllib.error.URLError, OSError, ValueError):
            data = {"available": False}
        data["mtime"] = SETTINGS.mtime()
        self.send_json(data)

    def camera_probe(self):
        """Ask the streamer to open a camera URL. A *** password is filled in
        from the stored camera with the given id."""
        params = self.params()
        if params is None:
            return
        url, cid = params.get("url"), params.get("id")
        if not isinstance(url, str) or not settings_mod.split_url(url.strip()):
            return self.send_json({"ok": False, "error": "not an rtsp:// address"}, 400)
        url = url.strip()
        parts = settings_mod.split_url(url)
        if parts[2] == settings_mod.MASK:
            prev = next((c for c in SETTINGS.get()["cameras"] if c["id"] == cid), None)
            url = settings_mod.with_password(url, settings_mod.stored_password(prev["url"]) if prev else "")
        req = urllib.request.Request(streamer_url("/probe"), data=json.dumps({"url": url}).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        url = None
        try:
            with urllib.request.urlopen(req, timeout=20) as res:
                data = json.loads(res.read(64 * 1024))
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 404:
                return self.send_json({"ok": False, "unavailable": True, "error": "streaming service has no camera test"})
            return self.send_json({"ok": False, "error": f"camera test failed ({e.code})"})
        except (urllib.error.URLError, OSError, ValueError):
            return self.send_json({"ok": False, "unavailable": True, "error": "streaming service not running"})
        out = {k: data.get(k) for k in ("ok", "codec", "width", "height", "fps", "error") if isinstance(data, dict) and k in data}
        if isinstance(out.get("error"), str) and parts[2] and parts[2] != settings_mod.MASK:
            out["error"] = out["error"].replace(parts[2], "***")
        if out.get("ok") and isinstance(cid, str) and out.get("width") and out.get("height"):
            try:   # the editor knows the picture shape before any video has played
                SHAPES.put(cid, out["width"], out["height"])
            except ValueError:
                pass
        self.send_json(out)

    # ------------------------------------------------------------- streamer proxies
    def snapshot_test(self):
        """Admin "Test" for a camera's HTTP snapshot address. Stored
        passwords (*** in the form) are filled in here; nothing secret goes
        back to the browser."""
        params = self.params()
        if params is None:
            return
        cid = params.get("id") if isinstance(params.get("id"), str) else ""
        url = params.get("url") if isinstance(params.get("url"), str) else ""
        snap = settings_mod.normalize_snapshot_url(params.get("snapshot_url") or "")
        if not isinstance(snap, str) or not snap or not settings_mod.valid_snapshot_url(snap):
            return self.send_json({"ok": False, "error": 'enter an http:// snapshot address, or "reolink"'})
        prev = next((c for c in SETTINGS.get()["cameras"] if c["id"] == cid), None) or {}
        merged = settings_mod.merge_secrets({"cameras": [{"id": cid, "url": url or prev.get("url", ""),
                                                          "snapshot_url": snap}]}, SETTINGS.get())
        c = merged["cameras"][0]
        c["url"] = settings_mod.normalize_url(c.get("url") or "")
        status, out = streamer_call("POST", "/stills/test", {"id": cid, "url": c["url"],
                                                              "snapshot_url": c["snapshot_url"]}, timeout=20)
        res = {k: out.get(k) for k in ("ok", "bytes", "width", "height", "ms", "error") if k in out}
        if status == 404:
            res = {"ok": False, "error": "the streaming service does not support snapshot tests yet"}
        if isinstance(res.get("error"), str):
            res["error"] = redact_text(res["error"])[:300]
        res.setdefault("ok", False)
        if res["ok"]:
            _streamer_cache["at"] = 0.0
        self.send_json(res)

    def snapshot(self, cid):
        """Latest still of a camera (shown under its video, and instead of
        it whenever video is not playing). Cheap to revalidate (ETag)."""
        if not CAMERA_ID.match(cid):
            return self.send_json({"error": "bad camera id"}, 400)
        headers = {}
        for h in ("If-Modified-Since", "If-None-Match"):
            if self.headers.get(h):
                headers[h] = self.headers[h][:200]
        q = self.query()
        path = "/snapshot/" + cid
        if (q.get("w") or "").isdigit():
            path += "?w=" + str(min(int(q["w"]), 4096))
        req = urllib.request.Request(streamer_url(path), headers=headers)
        try:
            res = urllib.request.urlopen(req, timeout=4)
        except urllib.error.HTTPError as e:
            if e.code == 304:
                self.send_response(304)
                for h in ("ETag", "Last-Modified", "X-Still-At", "X-Still-Source"):
                    if e.headers.get(h):
                        self.send_header(h, e.headers[h])
                self.send_header("Cache-Control", "private, max-age=5")
                self.end_headers()
                e.close()
                return
            e.close()
            return self.send_json({"error": "no snapshot"}, 404)
        except (urllib.error.URLError, OSError, ValueError):
            return self.send_json({"error": "streamer unreachable"}, 502)
        with res:
            ctype = res.headers.get("Content-Type") or "image/jpeg"
            if not ctype.startswith("image/"):
                return self.send_json({"error": "no snapshot"}, 404)
            body = res.read(8 * 1024 * 1024)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=5")
            for h in ("Last-Modified", "ETag", "X-Still-At", "X-Still-Source", "X-Still-Scaled"):
                if res.headers.get(h):
                    self.send_header(h, res.headers[h])
            self.send_header("Access-Control-Expose-Headers", "X-Still-At, X-Still-Source")
            self.end_headers()
            self.wfile.write(body)

    def ring_status(self):
        try:
            with urllib.request.urlopen(streamer_url("/ring/status"), timeout=3) as res:
                data = json.loads(res.read(64 * 1024))
        except urllib.error.HTTPError as e:
            e.close()
            if e.code == 404:  # older streamer without Ring support
                return self.send_json({"available": False})
            return self.send_json({"error": "streamer error"}, 502)
        except (urllib.error.URLError, OSError, ValueError):
            return self.send_json({"error": "streamer unreachable"}, 502)
        if not isinstance(data, dict):
            return self.send_json({"error": "streamer error"}, 502)
        data["available"] = True
        self.send_json(data)

    def ring_action(self, action):
        """Ring sign-in / 2FA / sign-out, forwarded to the streamer. The body
        holds the Ring password: forward only the expected fields; never log,
        store or echo it."""
        body = self.read_body(4096)
        if body is None:
            return
        try:
            data = json.loads(body) if body.strip() else {}
        except ValueError:
            return self.send_json({"error": "bad request"}, 400)
        if not isinstance(data, dict):
            return self.send_json({"error": "bad request"}, 400)
        fields = RING_ACTIONS[action]
        fwd = {}
        for k in fields:
            v = data.get(k)
            if not isinstance(v, str) or not v or len(v) > 512:
                return self.send_json({"error": f"{k} is required"}, 400)
            fwd[k] = v
        secrets_ = [v for v in fwd.values() if len(v) >= 3]
        req = urllib.request.Request(streamer_url("/ring/" + action), data=json.dumps(fwd).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            # Ring sign-in can take up to 90 s inside the streamer.
            with urllib.request.urlopen(req, timeout=110 if action in ("login", "2fa") else 20) as res:
                status, raw = res.status, res.read(64 * 1024)
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read(64 * 1024)
            e.close()
        except (urllib.error.URLError, OSError, ValueError):
            return self.send_json({"error": "streamer unreachable"}, 502)
        finally:
            fwd.clear()
        try:
            res_data = json.loads(raw)
        except ValueError:
            res_data = {}
        out = {}
        if isinstance(res_data, dict):
            for k in ("ok", "needs_2fa", "logged_in", "error"):
                if k in res_data:
                    out[k] = res_data[k]
        if isinstance(out.get("error"), str):
            msg = out["error"][:300]
            for s in secrets_:
                msg = msg.replace(s, "***")
            out["error"] = msg
        if status == 404:  # an older streamer without the Ring endpoints
            out = {"error": "this streamer has no Ring support"}
        elif status == 409:  # [ring] direct is off
            out = {"error": "camwall's own Ring sign-in is off: switch it on in Settings > Ring first"}
        elif status >= 400 and "error" not in out:
            out["error"] = f"Ring {action} failed"
        self.send_json(out, status if 200 <= status < 600 else 502)

    def hint(self):
        body = self.read_body(MAX_HINT)
        if body is None:
            return
        try:
            json.loads(body)
        except ValueError:
            return self.send_json({"error": "bad json"}, 400)
        req = urllib.request.Request(hint_url(), data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=2) as res:
                status, ctype, out = res.status, res.headers.get("Content-Type"), res.read(MAX_HINT)
        except urllib.error.HTTPError as e:
            status, ctype, out = e.code, e.headers.get("Content-Type"), e.read(MAX_HINT)
        except (urllib.error.URLError, OSError, ValueError):
            return self.send_json({"error": "streamer unreachable"}, 502)
        self.send_response(status)
        self.send_header("Content-Type", ctype or "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(out)


class Server(ThreadingHTTPServer):
    daemon_threads = True       # SSE threads must not keep the process alive
    # On Windows SO_REUSEADDR lets a second server bind a port that is already
    # in use (and silently steal its requests); only use it elsewhere.
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address):
        # A screen or browser that goes away mid-response is normal; keep the
        # log for real errors only.
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def start_mqtt():
    """Start the Home Assistant MQTT bridge manager; it follows the MQTT
    settings live (no restart). Never fatal."""
    global mqtt_status
    import ha_mqtt
    mgr = ha_mqtt.Manager(sys.modules[__name__])
    mqtt_status = mgr.status
    apply = lambda: mgr.apply(SETTINGS.get()["mqtt"])
    SETTINGS.hooks.append(lambda: threading.Thread(target=apply, daemon=True).start())
    apply()


if __name__ == "__main__":
    DISPLAYS.mkdir(parents=True, exist_ok=True)
    try:
        CFG, exists = camwall_config.load(CONFIG)
        port = WEB_PORT = camwall_config.validated_server(CFG)["web_port"]
    except camwall_config.ConfigError as e:
        # Never fall back to an open admin because of a typo in the file.
        log(f"config: {e}; fix it and restart")
        sys.exit(2)
    if not exists:
        log(f"config: no config file at {CONFIG}; using environment variables and defaults")
    AUTH = auth_mod.Auth(DATA, log=log)
    AUTH.configure(CFG, via=camwall_config.password_source(CONFIG))
    SETTINGS.load(CFG)
    SERVER_ID = load_server_id()
    SOUNDS = audio_mod.SoundLibrary(DATA, log=log)
    SOUNDS.load()
    AUDIO = audio_mod.AudioHub(sys.modules[__name__], log=log)
    AUDIO.load()
    HOOKS.append(AUDIO.poke)
    POPUPS.load()
    DEVICES.load()
    REPORTS.load()
    SHAPES.load()
    IDLE_CHECKS.load()
    threading.Thread(target=ticker, name="ticker", daemon=True).start()
    start_mqtt()
    print(f"camwall web on :{port}  config={CONFIG}  data={DATA}", flush=True)
    Server(("0.0.0.0", port), Handler).serve_forever()
