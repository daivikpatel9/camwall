"""Ring cameras discovered from ring-mqtt (github.com/tsightler/ring-mqtt).

What ring-mqtt publishes for each camera (verified against its source,
devices/base-ring-device.js and devices/camera.js):

  homeassistant/camera/<location>/<device_id>_snapshot/config
        HA discovery for the snapshot camera entity, JSON. Carries
        "device": {"ids": [device_id], "name", "mf": "Ring", "mdl"} and
        "topic": "<ring>/<location>/camera/<device_id>/snapshot/image".
  <ring>/<location>/camera/<device_id>/info/state
        JSON attributes; includes "stream_Source" (rtsp://[user:pass@]host:8554/
        <device_id>_live), "still_Image_URL", and batteryLevel / wiredNetwork ...
  <ring>/<location>/camera/<device_id>/snapshot/image
        the latest still: raw JPEG bytes (not base64)
  <ring>/<location>/camera/<device_id>/snapshot/attributes   {"timestamp": s, "type": ...}
  <ring>/<location>/camera/<device_id>/status                online / offline
  <ring>/<location>/camera/<device_id>/stream/state          ON / OFF (live stream active)

None of these are retained (ring-mqtt publishes with qos 1, no retain flag).
ring-mqtt re-sends discovery and state when it starts and 15 s after Home
Assistant announces "online" on homeassistant/status; snapshots arrive on its
own schedule (wired cameras every 30 s by default). So camwall keeps what it
learnt in /data/ring_mqtt_cache.json and lists those cameras straight away
after a restart.

The live stream: ring-mqtt runs go2rtc with an RTSP server on port 8554 and
one path per camera, <device_id>_live. It starts the Ring live session when
the first RTSP client connects and stops it ~5-10 s after the last one leaves,
so camwall only has to open (and close) the RTSP URL.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import socket
import threading
import time
from urllib.parse import quote, urlsplit

from catalog import Entry, read_json, redact, ring_camera_id, write_json_atomic

log = logging.getLogger("camwall")

HA_DISCOVERY = "homeassistant"      # hard-coded in ring-mqtt (base-ring-device.js)
RTSP_PORT = 8554


def _txt(payload) -> str:
    if isinstance(payload, (bytes, bytearray)):
        return bytes(payload).decode("utf-8-sig", "replace").strip()
    return str(payload).strip()


def _is_loopback(host: str) -> bool:
    if host.lower() in ("localhost", "localhost.localdomain"):
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class RingMqttState:
    """Parses ring-mqtt traffic into a camera table. No I/O."""

    def __init__(self, ring_topic: str = "ring", clock=time.time):
        self.rt = ring_topic.strip("/")
        self.clock = clock
        self.devices: dict[str, dict] = {}     # device_id -> info

    def subscriptions(self) -> list[str]:
        rt = self.rt
        return [f"{HA_DISCOVERY}/camera/+/+/config",
                f"{rt}/+/camera/+/info/state",
                f"{rt}/+/camera/+/snapshot/image",
                f"{rt}/+/camera/+/snapshot/attributes",
                f"{rt}/+/camera/+/status",
                f"{rt}/+/camera/+/stream/state"]

    # -- cache
    def load(self, data) -> None:
        if not isinstance(data, dict):
            return
        for dev, info in (data.get("devices") or {}).items():
            if isinstance(info, dict) and ring_camera_id(dev):
                info = {k: info.get(k) for k in ("name", "location", "model", "stream_source",
                                                   "battery", "last_seen")}
                info["online"] = True
                self.devices[str(dev)] = info

    def dump(self) -> dict:
        return {"devices": {d: {k: i.get(k) for k in ("name", "location", "model", "stream_source",
                                                       "battery", "last_seen")}
                            for d, i in self.devices.items()}}

    def expire(self, max_age: float) -> bool:
        now = self.clock()
        old = [d for d, i in self.devices.items() if now - (i.get("last_seen") or 0) > max_age]
        for d in old:
            del self.devices[d]
        return bool(old)

    def _dev(self, dev: str, location: str | None) -> dict:
        info = self.devices.get(dev)
        if info is None:
            info = self.devices[dev] = {"name": None, "location": location, "model": None,
                                        "stream_source": None, "battery": None, "online": True,
                                        "last_seen": None}
        if location:
            info["location"] = location
        info["last_seen"] = int(self.clock())
        return info

    # -- messages
    def handle(self, topic: str, payload) -> tuple[bool, tuple | None]:
        """-> (camera table changed, snapshot or None). snapshot = (device_id, jpeg, ts)."""
        parts = topic.split("/")
        if len(parts) == 5 and parts[0] == HA_DISCOVERY and parts[1] == "camera" and parts[4] == "config":
            return self._discovery(parts[2], parts[3], payload), None
        rt = self.rt.split("/")
        n = len(rt)
        if parts[:n] != rt or len(parts) < n + 4 or parts[n + 1] != "camera":
            return False, None
        loc, dev, rest = parts[n], parts[n + 2], parts[n + 3:]
        if not ring_camera_id(dev):
            return False, None
        if rest == ["snapshot", "image"]:
            data = bytes(payload) if isinstance(payload, (bytes, bytearray)) else b""
            if data[:2] != b"\xff\xd8":
                return False, None
            new = dev not in self.devices
            self._dev(dev, loc)
            return new, (dev, data, self.clock())
        if rest == ["info", "state"]:
            return self._info(dev, loc, payload), None
        if rest == ["status"]:
            st = _txt(payload).lower()
            if st not in ("online", "offline"):
                return False, None
            new = dev not in self.devices
            info = self._dev(dev, loc)
            changed = new or info.get("online") != (st == "online")
            info["online"] = st == "online"
            return changed, None
        if rest in (["snapshot", "attributes"], ["stream", "state"]):
            new = dev not in self.devices
            self._dev(dev, loc)
            return new, None
        return False, None

    def _discovery(self, location: str, obj: str, payload) -> bool:
        if not obj.endswith("_snapshot"):
            return False
        try:
            cfg = json.loads(_txt(payload) or "null")
        except ValueError:
            return False
        if not isinstance(cfg, dict):
            return False          # an empty payload removes an HA entity; ignore
        device = cfg.get("device") or cfg.get("dev") or {}
        if not isinstance(device, dict):
            return False
        mf = str(device.get("mf") or device.get("manufacturer") or "")
        if mf.lower() != "ring":
            return False
        ids = device.get("ids") or device.get("identifiers") or []
        dev = str(ids[0] if isinstance(ids, list) and ids else ids or obj[:-len("_snapshot")])
        img = str(cfg.get("topic") or cfg.get("t") or "")
        if img and f"/camera/{dev}/" not in img:
            return False
        if not ring_camera_id(dev):
            return False
        new = dev not in self.devices
        info = self._dev(dev, location)
        name = str(device.get("name") or "").strip() or None
        model = device.get("mdl") or device.get("model")
        changed = new or (name and info.get("name") != name) or (model and info.get("model") != model)
        if name:
            info["name"] = name
        if model:
            info["model"] = str(model)
        return bool(changed)

    def _info(self, dev: str, location: str, payload) -> bool:
        try:
            attrs = json.loads(_txt(payload) or "null")
        except ValueError:
            return False
        if not isinstance(attrs, dict):
            return False
        new = dev not in self.devices
        info = self._dev(dev, location)
        changed = new
        src = attrs.get("stream_Source") or attrs.get("stream_source")
        if isinstance(src, str) and src.startswith(("rtsp://", "rtsps://")) and src != info.get("stream_source"):
            info["stream_source"] = src
            changed = True
        if any(k in attrs for k in ("batteryLevel", "batteryLife", "batteryLife2")):
            battery = True
        elif "wiredNetwork" in attrs or "wirelessNetwork" in attrs:
            battery = False
        else:
            battery = info.get("battery")
        if battery != info.get("battery"):
            info["battery"] = battery
            changed = True
        return changed


class HostCheck:
    """Can this machine resolve a host name? Cached; misses are retried hourly."""

    def __init__(self, resolver=None, clock=time.monotonic):
        self.resolver = resolver or (lambda h: bool(socket.getaddrinfo(h, None)))
        self.clock = clock
        self._cache: dict[str, tuple[bool, float]] = {}

    def __call__(self, host: str) -> bool:
        hit = self._cache.get(host)
        if hit and (hit[0] or self.clock() - hit[1] < 3600):
            return hit[0]
        try:
            ok = bool(self.resolver(host))
        except (OSError, UnicodeError, ValueError):
            ok = False
        self._cache[host] = (ok, self.clock())
        return ok


def resolve_rtsp_url(stream_source: str | None, device_id: str, rtsp_host: str = "",
                     rtsp_port: int | None = None, mqtt_host: str = "",
                     can_resolve=None, user: str = "", password: str = "") -> tuple[str, str]:
    """Work out the RTSP URL camwall should open for a ring-mqtt camera.

    -> (url, how). Host choice, in order:
      1. [ring] rtsp_host, if set;
      2. the host in ring-mqtt's published stream_Source, if this machine can
         resolve it and it is not a loopback address. (As a Home Assistant
         add-on, ring-mqtt publishes its container hostname, e.g.
         "03cabcc9-ring-mqtt", which only resolves inside Home Assistant's
         own Docker network, so this usually fails there);
      3. the MQTT broker's host: with the Mosquitto add-on that is the Home
         Assistant machine, where the ring-mqtt add-on's RTSP port is
         published once it is set in the add-on's Network settings.
    Port: [ring] rtsp_port, else the published one, else 8554. Path: the
    published one, else /<device_id>_live. Credentials: the published ones,
    else [ring] rtsp_user / rtsp_password."""
    pub = urlsplit(stream_source) if stream_source else None
    pub_host = pub.hostname if pub else None
    try:
        pub_port = pub.port if pub else None
    except ValueError:
        pub_port = None
    if rtsp_host:
        host, how = rtsp_host, "[ring] rtsp_host"
    elif pub_host and not _is_loopback(pub_host) and (can_resolve is None or can_resolve(pub_host)):
        host, how = pub_host, "published by ring-mqtt"
    elif mqtt_host:
        host = mqtt_host
        how = ("MQTT broker host (ring-mqtt published "
               + (f"'{pub_host}', which does not resolve here or is local to ring-mqtt)" if pub_host
                  else "no stream address yet)"))
    else:
        host, how = (pub_host or "127.0.0.1"), "fallback"
    port = rtsp_port or pub_port or RTSP_PORT
    path = (pub.path if pub and pub.path and pub.path != "/" else f"/{device_id}_live")
    u = (pub.username if pub and pub.username else None) or user or ""
    p = (pub.password if pub and pub.password else None) or password or ""
    cred = ""
    if u:
        # values from urlsplit are still percent-encoded; config values are not
        uu = u if (pub and pub.username) else quote(u, safe="")
        pp = p if (pub and pub.password) else quote(p, safe="")
        cred = f"{uu}:{pp}@" if p else f"{uu}@"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"rtsp://{cred}{host}:{port}{path}", how


def entries_from_state(state: RingMqttState, ring_cfg: dict, mqtt_host: str, can_resolve=None) -> list[Entry]:
    out = []
    for dev, info in state.devices.items():
        cid = ring_camera_id(dev)
        if not cid:
            continue
        url, how = resolve_rtsp_url(info.get("stream_source"), dev, ring_cfg.get("rtsp_host", ""),
                                    ring_cfg.get("rtsp_port"), mqtt_host, can_resolve,
                                    ring_cfg.get("rtsp_user", ""), ring_cfg.get("rtsp_password", ""))
        out.append(Entry(id=cid, name=info.get("name") or f"Ring {dev}", kind="ring-mqtt", on_demand=True,
                         battery=info.get("battery"), url=url, codec="auto",
                         idle_stop=ring_cfg.get("idle_stop_seconds", 20.0), device_id=dev,
                         available=info.get("online", True) is not False, note=how))
    return out


class RingMqttSource:
    """Subscribes to ring-mqtt's topics on the shared broker (own MQTT client,
    read-only: camwall never publishes to ring-mqtt topics)."""

    CACHE_MAX_AGE = 30 * 86400

    def __init__(self, mqtt_cfg: dict, ring_cfg: dict, on_entries, on_snapshot,
                 cache_path: str | None = None, client_factory=None, can_resolve=None):
        self.mqtt_cfg, self.ring_cfg = mqtt_cfg, ring_cfg
        self.on_entries, self.on_snapshot = on_entries, on_snapshot
        self.cache_path = cache_path
        self.client_factory = client_factory
        self.can_resolve = can_resolve or HostCheck()
        self.state = RingMqttState(ring_cfg.get("mqtt_topic", "ring"))
        self.lock = threading.Lock()
        self.connected = False
        self.last_error = ""
        self.last_message = None
        self.client = None
        self._logged_urls: dict[str, str] = {}
        self._saved_at = time.monotonic()
        if cache_path:
            self.state.load(read_json(cache_path, {}))
            self.state.expire(self.CACHE_MAX_AGE)

    def log(self, level, msg, *args):
        log.log(level, "ring-mqtt: " + msg, *args)

    # -- lifecycle
    def start(self):
        self._publish_entries()
        if self.state.devices:
            self.log(logging.INFO, "%d camera(s) remembered from the last run", len(self.state.devices))
        if self.client_factory:
            client = self.client_factory()
        else:
            try:
                import paho.mqtt.client as mqtt
            except ImportError:
                self._error("the paho-mqtt Python package is missing (Alpine: py3-paho-mqtt); "
                            "Ring via ring-mqtt cannot connect")
                return
            cid = ("camwall-ring-" + socket.gethostname())[:23]
            if hasattr(mqtt, "CallbackAPIVersion"):   # paho-mqtt >= 2
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid)
            else:
                client = mqtt.Client(client_id=cid)
        self.client = client
        if self.mqtt_cfg.get("username"):
            client.username_pw_set(self.mqtt_cfg["username"], self.mqtt_cfg.get("password"))
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        if hasattr(client, "on_connect_fail"):
            client.on_connect_fail = self._on_connect_fail
        host, port = self.mqtt_cfg["host"], int(self.mqtt_cfg.get("port", 1883))
        self.log(logging.INFO, "connecting to broker %s:%d, watching topic '%s/'", host, port, self.state.rt)
        client.connect_async(host, port, keepalive=30)
        client.loop_start()     # retries the first connection and reconnects forever

    def stop(self):
        if self.client is not None:
            try:
                self.client.loop_stop()
                self.client.disconnect()
            except Exception:
                pass
        self._save()

    def status(self) -> dict:
        with self.lock:
            n = len(self.state.devices)
        return {"enabled": True, "connected": self.connected, "cameras": n,
                "error": None if self.connected else (self.last_error or None)}

    def update_cfg(self, ring_cfg: dict):
        """Options that need no reconnect (RTSP host/port/credentials, idle stop)."""
        if ring_cfg != self.ring_cfg:
            self.ring_cfg = ring_cfg
            self._publish_entries()

    # -- paho callbacks (network thread)
    def _error(self, msg):
        if msg != self.last_error:
            self.log(logging.WARNING, "%s", msg)
        self.last_error = msg

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        failed = rc.is_failure if hasattr(rc, "is_failure") else rc != 0
        if failed:
            self.connected = False
            text = str(rc)
            try:
                if isinstance(rc, int):
                    import paho.mqtt.client as mqtt
                    text = mqtt.connack_string(rc)
            except Exception:
                pass
            self._error(f"connection to the broker refused: {text} (check the username/password in Settings > Home Assistant)")
            return
        self.connected = True
        self.last_error = ""
        self.log(logging.INFO, "connected to the broker")
        client.subscribe([(t, 0) for t in self.state.subscriptions()])
        if not self.state.devices:
            self.log(logging.INFO, "no Ring cameras known yet. ring-mqtt announces them when it starts "
                     "and after Home Assistant restarts; restart the ring-mqtt add-on once if none "
                     "appear within a minute")

    def _on_disconnect(self, client, userdata, *args):
        rc = args[1] if len(args) >= 2 else (args[0] if args else None)
        if self.connected:
            self._error(f"disconnected from the broker ({rc}); reconnecting")
        self.connected = False

    def _on_connect_fail(self, client, userdata):
        self.connected = False
        self._error(f"cannot reach broker {self.mqtt_cfg.get('host')}:{self.mqtt_cfg.get('port', 1883)}; "
                    "retrying")

    def _on_message(self, client, userdata, msg):
        try:
            self.handle(msg.topic, msg.payload)
        except Exception:
            log.exception("ring-mqtt: message on %s", getattr(msg, "topic", "?"))

    # -- core (also used by tests)
    def handle(self, topic, payload):
        self.last_message = time.time()
        with self.lock:
            changed, snap = self.state.handle(topic, payload)
        if snap is not None:
            dev, data, ts = snap
            cid = ring_camera_id(dev)
            try:
                self.on_snapshot(cid, data, ts)
            except Exception:
                log.exception("ring-mqtt: storing snapshot")
        if changed:
            self._publish_entries()
            self._save()
        elif time.monotonic() - self._saved_at > 3600:
            self._save()      # keep last_seen in the cache roughly current

    def _publish_entries(self):
        with self.lock:
            entries = entries_from_state(self.state, self.ring_cfg, self.mqtt_cfg.get("host", ""),
                                         self.can_resolve)
        for e in entries:
            shown = f"{redact(e.url)} ({e.note})"
            if self._logged_urls.get(e.id) != shown:
                self._logged_urls[e.id] = shown
                self.log(logging.INFO, "camera %s '%s': %s", e.id, e.name, shown)
        self.on_entries(entries)

    def _save(self):
        self._saved_at = time.monotonic()
        if not self.cache_path:
            return
        with self.lock:
            data = self.state.dump()
        try:
            write_json_atomic(self.cache_path, data)
        except OSError as e:
            self.log(logging.WARNING, "cannot save %s: %s", self.cache_path, e)
