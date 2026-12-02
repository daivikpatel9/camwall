"""Glue between the camera sources and the rest of the streamer, without
GStreamer: config parsing for [ring], the camera registry, snapshots, the
remembered picture sizes and the backend of the internal API (api.py).

streamer.py uses it in normal mode (with pipelines) and in --hints-only mode
(no GStreamer: the API, MQTT discovery, Ring sign-in and snapshots still work,
which is handy when developing the web side).
"""

from __future__ import annotations

import json
import logging
import os
import threading

from catalog import CameraInfoStore, Entry, Registry, SnapshotStore, jpeg_size

log = logging.getLogger("camwall")


class RingConfigError(ValueError):
    pass


RING_DEFAULTS = {
    "mqtt": False,
    "mqtt_topic": "ring",
    "rtsp_host": "",
    "rtsp_port": None,
    "rtsp_user": "",
    "rtsp_password": "",
    "direct": False,
    "prefer": "mqtt",
    "idle_stop_seconds": 20.0,
    "snapshot_seconds": 60.0,
    "battery_snapshot_seconds": 0.0,
    "device_refresh_seconds": 600.0,
    "stun_server": "stun://stun.l.google.com:19302",
    "exclude": [],
}


def parse_ring_config(raw: dict) -> dict:
    """[ring] table -> normalised dict (all features off when absent)."""
    r = raw.get("ring")
    out = dict(RING_DEFAULTS)
    out["exclude"] = []
    if r is None:
        return out
    if not isinstance(r, dict):
        raise RingConfigError("[ring] must be a table")
    unknown = set(r) - set(RING_DEFAULTS)
    if unknown:
        raise RingConfigError(f"[ring]: unknown key(s) {', '.join(sorted(unknown))}")
    for k in ("mqtt", "direct"):
        if k in r and not isinstance(r[k], bool):
            raise RingConfigError(f"[ring] {k} must be true or false")
        out[k] = bool(r.get(k, out[k]))
    for k in ("mqtt_topic", "rtsp_host", "rtsp_user", "rtsp_password", "stun_server"):
        if k in r:
            if not isinstance(r[k], str):
                raise RingConfigError(f"[ring] {k} must be a string")
            out[k] = r[k].strip()
    out["mqtt_topic"] = out["mqtt_topic"].strip("/") or "ring"
    if out["rtsp_host"] and ("/" in out["rtsp_host"] or "@" in out["rtsp_host"]):
        raise RingConfigError('[ring] rtsp_host is just a host name or IP address, e.g. "192.168.1.10"')
    if out["stun_server"] and not out["stun_server"].startswith("stun://"):
        raise RingConfigError('[ring] stun_server must look like "stun://host:port" (or "" for none)')
    if r.get("rtsp_port") is not None:
        p = r["rtsp_port"]
        if not isinstance(p, int) or not (0 < p < 65536):
            raise RingConfigError("[ring] rtsp_port must be a port number")
        out["rtsp_port"] = p
    prefer = r.get("prefer", "mqtt")
    if prefer not in ("mqtt", "direct"):
        raise RingConfigError('[ring] prefer must be "mqtt" or "direct"')
    out["prefer"] = prefer
    for k, lo in (("idle_stop_seconds", 0), ("snapshot_seconds", 0), ("battery_snapshot_seconds", 0),
                  ("device_refresh_seconds", 60)):
        if k in r:
            v = r[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < lo:
                raise RingConfigError(f"[ring] {k} must be a number >= {lo}")
            out[k] = float(v)
    if 0 < out["snapshot_seconds"] < 30:
        raise RingConfigError("[ring] snapshot_seconds below 30 hammers Ring's servers; use 30 or more (0 = off)")
    if 0 < out["battery_snapshot_seconds"] < 600:
        raise RingConfigError("[ring] battery_snapshot_seconds below 600 drains batteries; use 600 or more "
                              "(0 = only one still when there is none)")
    ex = r.get("exclude", [])
    if not isinstance(ex, list) or not all(isinstance(x, str) for x in ex):
        raise RingConfigError("[ring] exclude must be a list of camera ids or names")
    out["exclude"] = list(ex)
    return out


def parse_mqtt_config(raw: dict) -> dict | None:
    m = raw.get("mqtt")
    if not isinstance(m, dict) or not str(m.get("host") or "").strip():
        return None
    return {"host": str(m["host"]).strip(), "port": int(m.get("port", 1883)),
            "username": m.get("username") or None, "password": m.get("password") or None}


def config_entries(cameras) -> list[Entry]:
    return [Entry(id=c["id"], name=c["name"], kind="rtsp", on_demand=c.get("on_demand", False),
                  url=c["url"], codec=c["codec"], max_bitrate=c["max_bitrate"], fps=c["fps"],
                  idle_stop=c.get("idle_stop_seconds", 20.0)) for c in cameras]


class Manager:
    """Owns the registry, stores and Ring sources. ``apply(cfg)`` reconfigures
    everything live (settings reload): camera list, prefer/exclude, and the
    Ring sources (created, re-created on connection changes, or updated)."""

    def __init__(self, cfg: dict, data_dir: str | None, on_change=None,
                 mqtt_factory=None, direct_factory=None):
        self.cfg = cfg
        self.data_dir = data_dir
        self.on_change = on_change
        self._path = (lambda n: os.path.join(data_dir, n)) if data_dir else (lambda n: None)
        self.info = CameraInfoStore(self._path("camera_info.json"))
        self.snapshots = SnapshotStore(self._path("snapshots"))
        self.state_fn = lambda cam_id: "idle"
        r = self.ring_cfg
        self.registry = Registry(config_entries(cfg["cameras"]), prefer=r["prefer"],
                                 exclude=r["exclude"], on_change=self._changed,
                                 log=lambda m: log.warning("%s", m))
        self._mqtt_factory = mqtt_factory
        self._direct_factory = direct_factory
        self._store = None
        self.mqtt = None
        self.direct = None
        self._mqtt_key = None
        self.started = False
        self._lock = threading.RLock()

    @property
    def ring_cfg(self) -> dict:
        return self.cfg.get("ring") or dict(RING_DEFAULTS)

    # -- lifecycle
    def start(self):
        self.started = True
        self._reconcile()

    def stop(self):
        with self._lock:
            self.started = False
            for src in (self.mqtt, self.direct):
                if src is not None:
                    try:
                        src.stop()
                    except Exception:
                        pass
        self.snapshots.flush()

    def apply(self, cfg: dict):
        """New settings (cameras, mqtt, ring). Encoder changes are the caller's business."""
        with self._lock:
            self.cfg = cfg
            r = self.ring_cfg
            self.registry.set_policy(r["prefer"], r["exclude"])
            self.registry.set_config(config_entries(cfg["cameras"]))
            if self.started:
                self._reconcile()

    def _reconcile(self):
        with self._lock:
            r, conn = self.ring_cfg, self.cfg.get("mqtt")
            want = bool(r["mqtt"] and conn)
            key = json.dumps([conn, r["mqtt_topic"]], sort_keys=True) if want else None
            if key != self._mqtt_key:
                if self.mqtt is not None:
                    log.info("ring-mqtt: settings changed; reconnecting" if want else "ring-mqtt: turned off")
                    self._stop_src(self.mqtt)
                    self.mqtt = None
                    self.registry.set_source("ring-mqtt", [])
                self._mqtt_key = key
                if want:
                    self.mqtt = self._make_mqtt(conn, r)
                    self._start_src(self.mqtt, "ring-mqtt")
            elif self.mqtt is not None:
                self.mqtt.update_cfg(r)
            if self.cfg.get("ring_mqtt_inactive") and r["mqtt"]:
                log.warning("ring-mqtt: inactive: %s (Settings > Home Assistant)", self.cfg["ring_mqtt_inactive"])
            if r["direct"] and self.direct is None:
                self.direct = self._make_direct(r)
                self._start_src(self.direct, "ring")
            elif not r["direct"] and self.direct is not None:
                log.info("ring: direct sign-in turned off")
                self._stop_src(self.direct)
                self.direct = None
                self.registry.set_source("ring", [])
            elif self.direct is not None:
                self.direct.update_cfg(r)

    def _start_src(self, src, name):
        try:
            src.start()
        except Exception:
            log.exception("%s: could not start; Ring cameras from it are unavailable", name)

    def _stop_src(self, src):
        try:
            src.stop()
        except Exception:
            log.exception("stopping a Ring source")

    def _make_mqtt(self, conn, r):
        factory = self._mqtt_factory
        if factory is None:
            from ringmqtt import RingMqttSource
            factory = RingMqttSource
        holder = {}

        def entries(es):        # ignore late callbacks of a replaced source
            if self.mqtt is holder.get("src"):
                self.registry.set_source("ring-mqtt", es)
        src = factory(conn, r, entries, self.on_snapshot, cache_path=self._path("ring_mqtt_cache.json"))
        holder["src"] = src
        return src

    def _make_direct(self, r):
        factory = self._direct_factory
        if factory is None:
            from ringdirect import RingDirect, TokenStore
            if self._store is None:
                self._store = TokenStore(self._path("ring_token.json") or "ring_token.json")
            store = self._store
            factory = lambda *a, **k: RingDirect(self.ring_cfg, store, *a, **k)  # noqa: E731
        holder = {}

        def entries(es):
            if self.direct is holder.get("src"):
                self.registry.set_source("ring", es)
        src = factory(entries, self.on_snapshot, snapshot_age=self.snapshots.age,
                      cache_path=self._path("ring_direct_cache.json"))
        holder["src"] = src
        return src

    def _changed(self, entries):
        if self.on_change:
            self.on_change(entries)

    # -- data
    def on_snapshot(self, cam_id, data, ts=None):
        if self.snapshots.put(cam_id, data, ts):
            size = jpeg_size(data)
            if size:
                self.info.update(cam_id, size[0], size[1], None, source="snapshot")

    # -- API backend
    def cameras(self) -> list[dict]:
        out = []
        for e in self.registry.entries():
            i = self.info.get(e.id)
            out.append({"id": e.id, "name": e.name, "kind": e.kind, "on_demand": e.on_demand,
                        "has_snapshot": self.snapshots.has(e.id), "state": self.state_fn(e.id),
                        "battery": e.battery if e.kind != "rtsp" else None,
                        "width": i["width"], "height": i["height"], "fps": i["fps"]})
        return out

    def snapshot(self, cam_id):
        return self.snapshots.get(cam_id)

    def ring_status(self) -> dict:
        m = self.mqtt.status() if self.mqtt else {"enabled": False, "connected": False, "cameras": 0}
        d = (self.direct.status() if self.direct else
             {"enabled": False, "logged_in": False, "needs_2fa": False, "error": None, "cameras": 0})
        inactive = self.cfg.get("ring_mqtt_inactive") if self.ring_cfg["mqtt"] else None
        mq = {k: m.get(k) for k in ("enabled", "connected", "cameras")}
        # extra key: why Ring via MQTT is not running although it is switched on
        mq["error"] = (f"inactive: {inactive}" if inactive else (m.get("error") or None))
        return {"mqtt": mq,
                "direct": {k: d.get(k) for k in ("enabled", "logged_in", "needs_2fa", "error", "cameras")}}

    def ring_login(self, email, password):
        return self.direct.login(email, password) if self.direct else None

    def ring_2fa(self, code):
        return self.direct.submit_2fa(code) if self.direct else None

    def ring_logout(self):
        return self.direct.logout() if self.direct else None
