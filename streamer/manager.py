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
import re
import threading
from dataclasses import replace

from catalog import CameraInfoStore, Entry, Registry, jpeg_size
import stills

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
    # read the still Ring's cloud already holds (no camera wake-up); 0 = off
    "passive_snapshot_seconds": 120.0,
    "device_refresh_seconds": 600.0,
    # Ring's own clients (ring-client-api, python-ring-doorbell's ICE_SERVERS)
    # use Amazon Kinesis Video STUN on UDP 443.
    "stun_server": "stun://stun.kinesisvideo.us-east-1.amazonaws.com:443",
    # direct live view: offer Ring receiver feedback (NACK retransmission
    # requests, transport-wide congestion feedback) like go2rtc does
    "webrtc_feedback": True,
    "exclude": [],
    "fallback": True,
    "fallback_after": 3,
    "wake_min_gap_seconds": 30,
    "battery_max_live_seconds_per_hour": 900,
    "cameras": {},
}
RING_CAMERA_KEYS = ("name", "always_on", "source", "snapshot_seconds", "wake_min_gap_seconds",
                    "max_live_seconds_per_hour")
RING_CAM_ID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")


def parse_ring_camera(cid, c) -> dict:
    """One ring.cameras entry -> normalised dict; RingConfigError if invalid."""
    if not isinstance(cid, str) or not RING_CAM_ID.match(cid):
        raise RingConfigError("[ring] cameras: camera ids use 1-40 letters, digits, - or _")
    if not isinstance(c, dict):
        raise RingConfigError(f"[ring] cameras: {cid} must be an object")
    unknown = set(c) - set(RING_CAMERA_KEYS)
    if unknown:
        raise RingConfigError(f"[ring] cameras: {cid}: unknown key(s) {', '.join(sorted(unknown))}")
    out = {"name": "", "always_on": False, "source": "auto", "snapshot_seconds": None,
           "wake_min_gap_seconds": None, "max_live_seconds_per_hour": None}
    name = c.get("name")
    if name is not None:
        if not isinstance(name, str) or len(name.strip()) > 60:
            raise RingConfigError(f"[ring] cameras: {cid}: name must be text (max 60 characters)")
        out["name"] = name.strip()
    if c.get("always_on") is not None:
        if not isinstance(c["always_on"], bool):
            raise RingConfigError(f"[ring] cameras: {cid}: always_on must be true or false")
        out["always_on"] = c["always_on"]
    src = c.get("source")
    if src not in (None, "", "auto", "direct", "mqtt"):
        raise RingConfigError(f'[ring] cameras: {cid}: source must be "auto", "direct" or "mqtt"')
    out["source"] = src or "auto"
    for k, hi in (("snapshot_seconds", 86400), ("wake_min_gap_seconds", 3600), ("max_live_seconds_per_hour", 3600)):
        v = c.get(k)
        if v is None or v == "":
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not (0 <= v <= hi):
            raise RingConfigError(f"[ring] cameras: {cid}: {k} must be a number from 0 to {hi}")
        if k == "snapshot_seconds" and 0 < v < 30:
            raise RingConfigError(f"[ring] cameras: {cid}: snapshot_seconds must be 0 (off) or at least 30")
        out[k] = int(v)
    return out


def parse_ring_config(raw: dict) -> dict:
    """[ring] table -> normalised dict (all features off when absent)."""
    r = raw.get("ring")
    out = dict(RING_DEFAULTS)
    out["exclude"] = []
    out["cameras"] = {}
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
                  ("device_refresh_seconds", 60), ("passive_snapshot_seconds", 0)):
        if k in r:
            v = r[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v < lo:
                raise RingConfigError(f"[ring] {k} must be a number >= {lo}")
            out[k] = float(v)
    if 0 < out["snapshot_seconds"] < 30:
        raise RingConfigError("[ring] snapshot_seconds below 30 hammers Ring's servers; use 30 or more (0 = off)")
    if 0 < out["passive_snapshot_seconds"] < 60:
        raise RingConfigError("[ring] passive_snapshot_seconds must be 0 (off) or at least 60")
    if 0 < out["battery_snapshot_seconds"] < 600:
        raise RingConfigError("[ring] battery_snapshot_seconds below 600 drains batteries; use 600 or more "
                              "(0 = never wake the camera for a picture)")
    ex = r.get("exclude", [])
    if not isinstance(ex, list) or not all(isinstance(x, str) for x in ex):
        raise RingConfigError("[ring] exclude must be a list of camera ids or names")
    out["exclude"] = list(ex)
    for k in ("fallback", "webrtc_feedback"):
        if k in r:
            if not isinstance(r[k], bool):
                raise RingConfigError(f"[ring] {k} must be true or false")
            out[k] = r[k]
    for k, lo, hi in (("fallback_after", 1, 20), ("wake_min_gap_seconds", 0, 3600),
                      ("battery_max_live_seconds_per_hour", 0, 3600)):
        if k in r:
            v = r[k]
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not (lo <= v <= hi):
                raise RingConfigError(f"[ring] {k} must be a number from {lo} to {hi}")
            out[k] = int(v)
    cams = r.get("cameras", {})
    if not isinstance(cams, dict) or len(cams) > 64:
        raise RingConfigError("[ring] cameras must be an object of camera id -> options (at most 64)")
    out["cameras"] = {cid: parse_ring_camera(cid, c) for cid, c in cams.items()}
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
        self.snapshots = stills.StillStore(self._path("snapshots"))
        self.still_sched = stills.StillSchedule()
        self.still_errors: dict[str, str] = {}      # camera id -> last still fetch problem (redacted)
        self._stills_thread = None
        self.state_fn = lambda cam_id: "idle"
        self.detail_fn = lambda cam_id: {}       # streamer: error/failures/retry_in/stage per camera
        r = self.ring_cfg
        self.registry = Registry(config_entries(cfg["cameras"]), prefer=r["prefer"],
                                 exclude=r["exclude"], on_change=self._changed,
                                 log=lambda m: log.warning("%s", m))
        self.registry.set_overrides(r.get("cameras") or {})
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
        if self._stills_thread is None and self.data_dir is not None:
            self._stills_thread = threading.Thread(target=self._stills_loop, name="stills", daemon=True)
            self._stills_thread.start()

    @property
    def stills_cfg(self) -> dict:
        return self.cfg.get("stills") or dict(stills.STILL_DEFAULTS)

    # -- HTTP snapshot URLs of RTSP cameras (while they are not live)
    def _stills_loop(self):
        import time as _t
        while self.started:
            try:
                self.stills_tick(_t.time())
            except Exception:
                log.exception("stills")
            _t.sleep(5)

    def stills_tick(self, now, fetch=None):
        """One pass: fetch at most one due HTTP snapshot (keeps the cameras
        and this thread unhurried)."""
        fetch = fetch or stills.fetch_http_snapshot
        for c in list(self.cfg.get("cameras") or []):
            live = self.state_fn(c["id"]) == "live"
            plan = stills.rtsp_plan(c, self.stills_cfg, live)
            if not plan["http"] or not self.still_sched.due(c["id"], now, plan["http"],
                                                            self.snapshots.age(c["id"])):
                continue
            try:
                data = fetch(plan["url"])
            except ValueError as e:
                delay = self.still_sched.fail(c["id"], now, plan["http"])
                msg = str(e)
                if self.still_errors.get(c["id"]) != msg:
                    log.warning("[cam:%s] snapshot address: %s (next try in %d s)", c["id"], msg, delay)
                self.still_errors[c["id"]] = msg
                return
            self.still_sched.ok(c["id"], now, plan["http"])
            self.still_errors.pop(c["id"], None)
            self.on_snapshot(c["id"], data, now, source="http")
            return

    def test_snapshot_url(self, cam_id=None, url=None, snapshot_url=None, fetch=None) -> dict:
        """Admin "Test" for a camera's snapshot address. url/snapshot_url
        come from the web service (stored credentials already filled in)."""
        fetch = fetch or stills.fetch_http_snapshot
        cam = {"url": url or "", "snapshot_url": snapshot_url or ""}
        if not url and cam_id:
            cam = next((dict(c) for c in self.cfg.get("cameras") or [] if c["id"] == cam_id), cam)
            if snapshot_url:
                cam["snapshot_url"] = snapshot_url
        target = stills.snapshot_url_for(cam)
        if not target:
            return {"ok": False, "error": 'enter an http:// snapshot address, or "reolink"'}
        import time as _t
        t0 = _t.monotonic()
        try:
            data = fetch(target)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        size = jpeg_size(data)
        if cam_id and any(c["id"] == cam_id for c in self.cfg.get("cameras") or []):
            self.on_snapshot(cam_id, data, None, source="http")
        return {"ok": True, "bytes": len(data), "width": size[0] if size else None,
                "height": size[1] if size else None, "ms": int((_t.monotonic() - t0) * 1000)}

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
            self.registry.set_overrides(r.get("cameras") or {})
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
    def on_snapshot(self, cam_id, data, ts=None, source="ring-mqtt"):
        if self.snapshots.put(cam_id, data, ts, source=source):
            size = jpeg_size(data)
            if size:
                self.info.update(cam_id, size[0], size[1], None, source="snapshot")

    # -- API backend
    def cameras(self) -> list[dict]:
        out = []
        overrides = self.ring_cfg.get("cameras") or {}
        for e in self.registry.entries():
            i = self.info.get(e.id)
            c = {"id": e.id, "name": e.name, "kind": e.kind, "on_demand": e.on_demand,
                 "has_snapshot": self.snapshots.has(e.id), "state": self.state_fn(e.id),
                 "battery": e.battery if e.kind != "rtsp" else None,
                 "width": i["width"], "height": i["height"], "fps": i["fps"],
                 "error": None, "failures": 0, "last_error_at": None, "retry_in": None, "stage": None,
                 "still_at": None, "still_source": None}
            m = self.snapshots.meta(e.id)
            if m:
                c["still_at"], c["still_source"] = round(m["at"], 1), m["source"]
            try:
                c.update(self.detail_fn(e.id) or {})
            except Exception:
                log.exception("camera details")
            if e.kind != "rtsp":
                o = overrides.get(e.id) or {}
                dev = self.direct.device_brief(e.id) if self.direct is not None and hasattr(
                    self.direct, "device_brief") else {}
                fb = self.registry.fallback.get(e.id)
                c["ring"] = {"device_id": e.device_id, "sources": self.registry.sources_of(e.id),
                             "source": o.get("source") or "auto", "always_on": bool(o.get("always_on")),
                             "battery_level": dev.get("battery_level"), "wifi_rssi": dev.get("wifi_rssi"),
                             "model": dev.get("model"),
                             "fallback": (f"using {'ring-mqtt' if fb == 'mqtt' else 'direct Ring'} after "
                                          f"{self.ring_cfg.get('fallback_after', 3)} failed starts") if fb else None}
            out.append(c)
        return out

    def discovered(self) -> list[dict]:
        return [{k: d[k] for k in ("id", "name", "sources", "battery", "excluded")}
                for d in self.registry.discovered()]

    def other_source(self, cam_id: str, kind: str) -> str | None:
        """For a failing Ring camera: the other source ("mqtt"/"direct") if it knows the camera."""
        want = "ring-mqtt" if kind == "ring" else "ring"
        if want in self.registry.sources_of(cam_id):
            return "mqtt" if want == "ring-mqtt" else "direct"
        return None

    def snapshot(self, cam_id):
        return self.snapshots.get(cam_id)

    def still(self, cam_id, width=None):
        """-> (jpeg, ts, source, etag, scaled_to) or None."""
        return self.snapshots.scaled(cam_id, width)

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

    # -- per-camera Ring extras (direct sign-in only)
    def _direct_for(self, cam_id):
        if self.direct is None:
            return None, {"error": "built-in Ring sign-in is off: device details and controls need it "
                                   "(ring-mqtt cameras: use Home Assistant for these)"}
        if "ring" not in self.registry.sources_of(cam_id):
            return None, {"error": "this camera is not in the signed-in Ring account"}
        return self.direct, None

    def ring_device(self, cam_id, refresh=False):
        d, err = self._direct_for(cam_id)
        return err or d.device_info(cam_id, refresh=refresh)

    def ring_control(self, cam_id, what, on):
        d, err = self._direct_for(cam_id)
        return err or d.control(cam_id, what, on)

    def snapshot_now(self, cam_id):
        d, err = self._direct_for(cam_id)
        return err or d.snapshot_now(cam_id)
