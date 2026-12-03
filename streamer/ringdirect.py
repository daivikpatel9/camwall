"""camwall's own Ring sign-in ("direct" Ring cameras), via python-ring-doorbell
(PyPI: ring-doorbell, the library Home Assistant's Ring integration uses).

Library facts this relies on (ring_doorbell 0.9.14, verified in its source):
  Auth(user_agent, token=None, token_updater=None, hardware_id=None)
  await Auth.async_fetch_token(username, password, otp_code=None)
      raises Requires2FAError when Ring wants a verification code (Ring then
      sends it by SMS/e-mail), AuthenticationError for any other OAuth error;
      token_updater(token_dict) is called with every new/refreshed token.
  Ring(auth); await ring.async_update_data(); await ring.async_update_devices()
  ring.devices().video_devices -> doorbells and cameras (RingDoorBell /
      RingStickUpCam), each with .name, .device_id (MAC-like), .id,
      .has_capability("battery"), .battery_life,
      await .async_get_snapshot() -> bytes | None,
      await .generate_async_webrtc_stream(sdp_offer, session_id, on_message,
            keep_alive_timeout=None)        (answer + ICE arrive via on_message)
      await .on_webrtc_candidate(session_id, candidate, m_line_index)
      await .close_webrtc_stream(session_id)
  RingWebRtcMessage(answer, candidate, sdp_m_line_index, error_code, error_message)

The library is asyncio based. It runs on its own event loop in its own thread
("ring-direct"); everything that crosses into the GStreamer/GLib side goes
through callbacks that the caller marshals (streamer.py uses GLib.idle_add).

Secrets: the password is held in memory only between the password step and
the 2FA step of one sign-in (at most 10 minutes) and is never written or
logged. The refresh token lives in <data>/ring_token.json, mode 0600, and is
never returned by any endpoint or logged.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import re
import threading
import time
import uuid

from catalog import Entry, read_json, ring_camera_id, write_json_atomic
from diag import fix_answer_directions, redact_text
import stills

log = logging.getLogger("camwall")

USER_AGENT = "camwall/1.0"
PENDING_2FA_SECONDS = 600
DEVICE_INFO_TTL = 300          # device details (health, history) are refreshed at most this often
DEVICE_INFO_MIN = 30           # ... and never more often than this, even on request
SIREN_SECONDS = 30
# Ring's cloud keeps the newest still of every camera (the camera's own
# "Snapshot Capture" pictures and its motion/ding pictures). Reading it does
# not wake a camera: python-ring-doorbell 0.9.14 doorbot.async_get_snapshot
# reads exactly these two endpoints (const.SNAPSHOT_TIMESTAMP_ENDPOINT,
# const.SNAPSHOT_ENDPOINT) and only waits for a newer timestamp.
SNAP_TIMESTAMPS = "/clients_api/snapshots/timestamps"
SNAP_IMAGE = "/clients_api/snapshots/image/{0}"
# Asking a camera for a NEW picture (ring-client-api's requestSnapshot, older
# versions): PUT snapshots/update_all {doorbot_ids, refresh: true}. This is
# what wakes a battery camera; only used when the admin set an interval.
SNAP_REQUEST = "/clients_api/snapshots/update_all"


def describe_error(e) -> str:
    """Exception -> short text with the underlying cause (RingError wraps
    aiohttp/websocket errors as its second argument), credentials redacted."""
    parts = [f"{type(e).__name__}: {e.args[0] if e.args else e}"]
    cause = e.__cause__ or (e.args[1] if len(getattr(e, "args", ())) > 1 and isinstance(e.args[1], BaseException)
                            else None)
    depth = 0
    while cause is not None and depth < 3:
        parts.append(f"{type(cause).__name__}: {cause}")
        cause, depth = cause.__cause__, depth + 1
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        parts = ["timed out waiting for Ring"]
    return redact_text("; ".join(p for p in parts if p))[:400]


def _dt(v):
    try:
        return v.timestamp()
    except Exception:
        return v if isinstance(v, (int, float)) else None


class TokenStore:
    """<data>/ring_token.json = {"hardware_id": ..., "token": {...}} (0600).

    The hardware id stays when signing out, so signing in again reuses the same
    entry in Ring's "Authorized Client Devices" list instead of adding one."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        if os.path.exists(path):
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    def _read(self) -> dict:
        d = read_json(self.path, {})
        return d if isinstance(d, dict) else {}

    def _write(self, d: dict) -> None:
        write_json_atomic(self.path, d, mode=0o600)

    def token(self) -> dict | None:
        with self._lock:
            t = self._read().get("token")
            return t if isinstance(t, dict) and t else None

    def hardware_id(self) -> str:
        with self._lock:
            d = self._read()
            hw = d.get("hardware_id")
            if not isinstance(hw, str) or not hw:
                hw = str(uuid.uuid4())
                d["hardware_id"] = hw
                self._write(d)
            return hw

    def save_token(self, token: dict) -> None:
        with self._lock:
            d = self._read()
            d["token"] = dict(token)
            d.setdefault("hardware_id", str(uuid.uuid4()))
            self._write(d)

    def clear_token(self) -> None:
        with self._lock:
            d = self._read()
            if "token" in d:
                d.pop("token", None)
                self._write(d)


class Backoff:
    def __init__(self, start: float = 10, cap: float = 600):
        self.start, self.cap, self.n = start, cap, 0

    def next(self) -> float:
        d = min(self.cap, self.start * (2 ** self.n))
        self.n = min(self.n + 1, 20)
        return d

    def reset(self):
        self.n = 0


# Mains-only Ring models (device "kind" values from python-ring-doorbell's
# const.py: floodlight, wired spotlight, stick-up elite/wired, indoor, wired
# and pro/elite doorbells). Ring still reports a battery_level for some of
# them (a Floodlight Cam Pro says 100), which must not make them "battery".
WIRED_KINDS = frozenset({
    "hp_cam_v1", "floodlight_v2", "floodlight_pro", "cocoa_floodlight",      # Floodlight Cam (Wired/Plus/Pro)
    "hp_cam_v2", "spotlightw_v2",                                            # Spotlight Cam Wired
    "stickup_cam_elite", "stickup_cam_wired",                                # Stick Up Cam Elite / Wired
    "stickup_cam_mini", "stickup_cam_mini_v2", "stickup_cam_mini_ptz_v1",    # Indoor Cam
    "lpd_v1", "lpd_v2", "lpd_v3", "lpd_v4", "jbox_v1",                       # Doorbell Pro / Pro 2 / Elite
    "doorbell_graham_cracker",                                               # Doorbell Wired
})
_WIRED_MODEL = re.compile(r"(?i)floodlight|wired|elite|indoor|plug-?\s?in|doorbell pro\b")


def _is_battery(dev) -> bool | None:
    try:
        if dev.has_capability("battery"):
            return True
    except Exception:
        pass
    try:
        kind = str(getattr(dev, "kind", "") or "").lower()
        model = str(getattr(dev, "model", "") or "")
    except Exception:
        kind, model = "", ""
    if kind in WIRED_KINDS or (_WIRED_MODEL.search(model) and "battery" not in model.lower()):
        return False
    try:
        return dev.battery_life is not None
    except Exception:
        return None


class RingDirect:
    def __init__(self, ring_cfg: dict, store: TokenStore, on_entries, on_snapshot,
                 snapshot_age=None, cache_path: str | None = None, lib=None,
                 clock=time.monotonic):
        self.cfg = ring_cfg
        self.store = store
        self.on_entries, self.on_snapshot = on_entries, on_snapshot
        self.snapshot_age = snapshot_age or (lambda cam_id: None)
        self.cache_path = cache_path
        self.lib = lib
        self.clock = clock
        self._lock = threading.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.thread = None
        self.logged_in = False
        self.needs_2fa = False
        self.error = ""
        self._auth = None
        self._ring = None
        self._devices: dict[str, object] = {}        # cam id -> library device
        self._known: dict[str, dict] = {}            # cam id -> {name, battery, device_id}
        self._pending = None                         # (email, password, expires)
        self._live: dict[str, int] = {}              # cam id -> open live sessions
        self._queues: dict[str, asyncio.Queue] = {}  # session id -> candidate queue
        self._still_sched = stills.StillSchedule()
        self._passive_next = 0.0
        self._passive_backoff = Backoff(60, 3600)
        self._request_ok = True                      # False once Ring says update_all does not exist
        self._info: dict[str, dict] = {}             # cam id -> cached device details
        self._retry_at = 0.0
        self._next_refresh = 0.0
        self._backoff = Backoff(10, 600)
        self._stopping = False
        if cache_path:
            data = read_json(cache_path, {})
            if isinstance(data, dict):
                self._known = {k: v for k, v in data.items() if isinstance(v, dict) and ring_camera_id(v.get("device_id"))}

    # ------------------------------------------------------------ logging
    def log(self, level, msg, *args):
        log.log(level, "ring: " + msg, *args)

    # ------------------------------------------------------------ lifecycle
    def start(self):
        if self.lib is None:
            try:
                self.lib = importlib.import_module("ring_doorbell")
            except Exception as e:
                self.error = ("the ring_doorbell Python package is missing from this image "
                              f"({type(e).__name__}); rebuild the image")
                self.log(logging.ERROR, "%s", self.error)
        self._publish()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, name="ring-direct", daemon=True)
        self.thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.create_task(self._main())
        try:
            self.loop.run_forever()
        finally:
            try:
                pending = [t for t in asyncio.all_tasks(self.loop) if not t.done()]
                for t in pending:
                    t.cancel()
                self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                self.loop.run_until_complete(self._close_auth())
            except Exception:
                pass

    def stop(self):
        self._stopping = True
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)

    def _call(self, coro, timeout: float):
        if self.loop is None or not self.loop.is_running():
            coro.close()
            return {"error": "Ring support is not running"}
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(timeout)
        except TimeoutError:
            fut.cancel()
            return {"error": "Ring did not answer in time; try again"}
        except Exception as e:
            fut.cancel()
            self.log(logging.WARNING, "request failed: %s", type(e).__name__)
            return {"error": f"internal error ({type(e).__name__})"}

    # ------------------------------------------------------------ public API (any thread)
    def update_cfg(self, ring_cfg: dict):
        """Settings reload: snapshot intervals, idle stop etc. apply at once."""
        if ring_cfg != self.cfg:
            self.cfg = ring_cfg
            self._still_sched.forget()
            self._passive_next = 0.0
            self._publish()

    def status(self) -> dict:
        with self._lock:
            n = len(self._known)
        return {"enabled": True, "logged_in": self.logged_in, "needs_2fa": self.needs_2fa,
                "error": self.error or None, "cameras": n}

    def login(self, email: str, password: str) -> dict:
        if not self.lib:
            return {"error": self.error or "ring_doorbell is not available"}
        return self._call(self._login(email, password, None), 90)

    def submit_2fa(self, code: str) -> dict:
        if not self.lib:
            return {"error": self.error or "ring_doorbell is not available"}
        return self._call(self._submit_2fa(code), 90)

    def logout(self) -> dict:
        return self._call(self._logout(), 30)

    def is_ready(self, cam_id: str) -> str | None:
        """None if a live view can be requested now, else the reason why not."""
        if not self.lib:
            return self.error or "ring_doorbell is not available"
        if not self.logged_in or self._ring is None:
            return self.error or "not signed in to Ring (admin panel > Cameras > Ring)"
        if cam_id not in self._devices:
            return "this camera is not in the Ring account (any more)"
        return None

    def webrtc_start(self, cam_id: str, offer_sdp: str, cb) -> str:
        """Ask Ring for a live view. cb(kind, data) is called from the Ring
        thread with kind "sent" (None: ticket fetched, offer sent on Ring's
        signalling websocket), "answer" (sdp str), "candidate" ((cand, mline)),
        "closed" (reason str) or "error" (message str). Returns a session id.

        The library (webrtcstream.RingWebRtcStream) does the rest of Ring's
        protocol itself: "activate_session" after the answer, a "ping" every
        5 s (keep_alive_timeout=None: for as long as the session is open) and
        "camera_options" on the camera_connected notification."""
        why = self.is_ready(cam_id)
        if why:
            raise RuntimeError(why)
        dev = self._devices[cam_id]
        sid = uuid.uuid4().hex
        q: asyncio.Queue = asyncio.Queue()

        def on_message(m):
            try:
                if getattr(m, "error_code", None) is not None or getattr(m, "error_message", None):
                    cb("closed", f"Ring closed the session: {m.error_message or 'no reason'} "
                                 f"(code {m.error_code})")
                elif getattr(m, "answer", None):
                    # the library fixes only the first m-line's direction
                    cb("answer", fix_answer_directions(offer_sdp, m.answer))
                elif getattr(m, "candidate", None):
                    cb("candidate", (m.candidate, int(m.sdp_m_line_index or 0)))
            except Exception:
                log.exception("ring: live view callback")

        async def run():
            try:
                await asyncio.wait_for(
                    dev.generate_async_webrtc_stream(offer_sdp, sid, on_message, keep_alive_timeout=None), 30)
            except Exception as e:
                cb("error", "live view request failed: " + describe_error(e))
                self._queues.pop(sid, None)
                return
            cb("sent", None)
            while True:          # our ICE candidates, strictly after the offer
                item = await q.get()
                if item is None:
                    break
                try:
                    await dev.on_webrtc_candidate(sid, item[0], item[1])
                except Exception as e:
                    self.log(logging.DEBUG, "candidate not accepted: %s", e)

        with self._lock:
            self._live[cam_id] = self._live.get(cam_id, 0) + 1
            # registered before any candidate can be queued (candidates wait in
            # the queue until the offer has gone out)
            self._queues[sid] = q
        self.loop.call_soon_threadsafe(lambda: self.loop.create_task(run()))
        return sid

    def webrtc_candidate(self, sid: str, candidate: str, mline: int) -> None:
        def put():
            q = self._queues.get(sid)
            if q is not None:
                q.put_nowait((candidate, mline))
        if self.loop:
            self.loop.call_soon_threadsafe(put)

    def webrtc_close(self, cam_id: str, sid: str) -> None:
        with self._lock:
            n = self._live.get(cam_id, 0) - 1
            if n <= 0:
                self._live.pop(cam_id, None)
            else:
                self._live[cam_id] = n
        dev = self._devices.get(cam_id)

        async def close():
            q = self._queues.pop(sid, None)
            if q is not None:
                q.put_nowait(None)
            if dev is not None:
                try:
                    await dev.close_webrtc_stream(sid)
                except Exception as e:
                    self.log(logging.DEBUG, "closing live view: %s", e)
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(lambda: self.loop.create_task(close()))

    # ------------------------------------------------------------ device details / controls
    def device_brief(self, cam_id: str) -> dict:
        """Cached, no network: {battery_level, wifi_rssi, model}."""
        i = self._info.get(cam_id, {}).get("info") or {}
        dev = self._devices.get(cam_id)
        bl = i.get("battery_level")
        if bl is None and dev is not None:
            try:
                bl = dev.battery_life
            except Exception:
                bl = None
        model = i.get("model")
        if model is None and dev is not None:
            try:
                model = dev.model
            except Exception:
                model = None
        return {"battery_level": bl, "wifi_rssi": i.get("wifi_rssi"), "model": model}

    def device_info(self, cam_id: str, refresh: bool = False) -> dict:
        why = self.is_ready(cam_id)
        if why:
            cached = self._info.get(cam_id)
            return dict(cached, stale=True, error=why) if cached else {"error": why}
        c = self._info.get(cam_id)
        age = self.clock() - c["mono"] if c else None
        if c is None or age > DEVICE_INFO_TTL or (refresh and age > DEVICE_INFO_MIN):
            res = self._call(self._fetch_info(cam_id), 40)
            if isinstance(res, dict) and res.get("error") and c is None:
                return res
        c = self._info.get(cam_id)
        return {k: c[k] for k in ("info", "controls", "updated_at")} if c else {"error": "no details yet"}

    async def _fetch_info(self, cam_id):
        dev = self._devices.get(cam_id)
        if dev is None:
            return {"error": "camera not found"}

        def g(name, default=None):
            try:
                v = getattr(dev, name)
                return v() if callable(v) else v
            except Exception:
                return default

        def cap(name):
            try:
                return bool(dev.has_capability(name))
            except Exception:
                return False
        try:
            await asyncio.wait_for(dev.async_update_health_data(), 20)
        except self.lib.AuthenticationError:
            await self._close_auth()
            self._auth_failed()
            return {"error": self.error}
        except Exception as e:
            self.log(logging.DEBUG, "health data of %s: %s", cam_id, describe_error(e))
        last = {}
        try:
            hist = await asyncio.wait_for(dev.async_history(limit=10), 20)
            for ev in hist or []:
                k = ev.get("kind")
                if k in ("motion", "ding") and k not in last:
                    last[k] = _dt(ev.get("created_at"))
        except Exception as e:
            self.log(logging.DEBUG, "history of %s: %s", cam_id, describe_error(e))
        attrs = g("_attrs", {}) or {}
        battery = _is_battery(dev)
        bl2 = attrs.get("battery_life_2") if isinstance(attrs, dict) else None
        has_light, has_siren = cap("light"), cap("siren")
        has_motion = cap("motion_detection") or hasattr(dev, "async_set_motion_detection")
        info = {"model": g("model"), "kind": g("kind"), "firmware": g("firmware"),
                "battery_level": g("battery_life"),
                "battery_level2": int(bl2) if isinstance(bl2, (int, str)) and str(bl2).isdigit() else None,
                "power": "battery" if battery else ("wired" if battery is False else None),
                "charging": None,
                "wifi_name": g("wifi_name"), "wifi_rssi": g("wifi_signal_strength"),
                "wifi_health": g("wifi_signal_category"), "connection": g("connection_status"),
                "last_motion_at": last.get("motion"), "last_ding_at": last.get("ding"),
                "subscribed": g("has_subscription"), "motion_detection": g("motion_detection"),
                "has_light": has_light, "has_siren": has_siren, "volume": g("volume"),
                "location": g("location_id")}
        if isinstance(attrs, dict):
            ext = attrs.get("external_connection")
            if isinstance(ext, bool) and battery:
                info["charging"] = ext
                info["power"] = "battery + external power" if ext else "battery"
        controls = {"light": g("light") if has_light else None,
                    "siren": (bool(g("siren", 0)) if has_siren else None),
                    "motion_detection": g("motion_detection") if has_motion else None}
        self._info[cam_id] = {"info": info, "controls": controls, "updated_at": time.time(), "mono": self.clock()}
        return {"ok": True}

    def control(self, cam_id: str, what: str, on: bool) -> dict:
        why = self.is_ready(cam_id)
        if why:
            return {"error": why}
        if what not in ("light", "siren", "motion_detection") or not isinstance(on, bool):
            return {"error": "unknown control"}
        return self._call(self._control(cam_id, what, on), 30)

    async def _control(self, cam_id, what, on):
        dev = self._devices.get(cam_id)
        try:
            if what == "light":
                if not dev.has_capability("light"):
                    return {"error": "this camera has no light"}
                await dev.async_set_light(on)
            elif what == "siren":
                if not dev.has_capability("siren"):
                    return {"error": "this camera has no siren"}
                await dev.async_set_siren(SIREN_SECONDS if on else 0)
            else:
                await dev.async_set_motion_detection(on)
        except self.lib.AuthenticationError:
            await self._close_auth()
            self._auth_failed()
            return {"error": self.error}
        except Exception as e:
            return {"error": "Ring did not accept it: " + describe_error(e)}
        self.log(logging.INFO, "%s: %s turned %s from the admin panel", cam_id, what, "on" if on else "off")
        c = self._info.get(cam_id)
        if c:
            c["controls"][what] = on
            if what == "motion_detection":
                c["info"]["motion_detection"] = on
        return {"ok": True}

    def snapshot_now(self, cam_id: str) -> dict:
        why = self.is_ready(cam_id)
        if why:
            return {"error": why}
        with self._lock:
            if self._live.get(cam_id) and self._known.get(cam_id, {}).get("battery"):
                return {"error": "a battery camera cannot take a snapshot while it is streaming"}
        return self._call(self._snap_once(cam_id), 60)

    async def _request_snapshot(self, dev):
        """A NEW picture: ask the camera (wakes battery cameras), then wait
        for it like python-ring-doorbell's async_get_snapshot does."""
        if self._request_ok and self._ring is not None and hasattr(self._ring, "async_query"):
            try:
                await asyncio.wait_for(self._ring.async_query(
                    SNAP_REQUEST, method="PUT", json={"doorbot_ids": [getattr(dev, "id", None)], "refresh": True}), 15)
            except self.lib.AuthenticationError:
                raise
            except Exception as e:
                if "404" in str(e) or "405" in str(e):
                    self._request_ok = False
                    self.log(logging.INFO, "Ring has no snapshot request endpoint; using its newest stored stills")
                else:
                    self.log(logging.DEBUG, "snapshot request: %s", describe_error(e))
        return await dev.async_get_snapshot(retries=8, delay=1)

    async def _passive(self, now_wall) -> int:
        """Newest stills Ring already has, for all cameras in one call; only
        downloads pictures newer than ours. -> number of new stills."""
        q = getattr(self._ring, "async_query", None)
        if q is None:
            return 0
        ids = {}
        with self._lock:
            live_battery = {c for c, n in self._live.items() if n and self._known.get(c, {}).get("battery")}
        for cid, dev in self._devices.items():
            did = getattr(dev, "id", None)
            if did is not None and cid not in live_battery:
                ids[did] = cid
        if not ids:
            return 0
        resp = await q(SNAP_TIMESTAMPS, method="POST", json={"doorbot_ids": list(ids)})
        got = 0
        for t in (resp.json() or {}).get("timestamps") or []:
            if not isinstance(t, dict):
                continue
            cid = ids.get(t.get("doorbot_id"))
            ts = t.get("timestamp")
            if cid is None or isinstance(ts, bool) or not isinstance(ts, (int, float)) or ts <= 0:
                continue
            ts = ts / 1000.0
            age = self.snapshot_age(cid)
            have = (now_wall - age) if age is not None else 0.0
            if ts <= have + 1:
                continue
            img = await q(SNAP_IMAGE.format(t.get("doorbot_id")))
            data = getattr(img, "content", None)
            if data and data[:2] == b"\xff\xd8":
                self.on_snapshot(cid, data, min(ts, now_wall), source="ring")
                got += 1
        return got

    async def _snap_once(self, cam_id):
        dev = self._devices.get(cam_id)
        try:
            data = await asyncio.wait_for(self._request_snapshot(dev), 45)
        except self.lib.AuthenticationError:
            await self._close_auth()
            self._auth_failed()
            return {"error": self.error}
        except Exception as e:
            return {"error": "snapshot failed: " + describe_error(e)}
        if not data:
            return {"error": "Ring did not deliver a new snapshot (camera asleep or busy; try Wake first)"}
        self.on_snapshot(cam_id, data, time.time(), source="ring-request")
        return {"ok": True}

    # ------------------------------------------------------------ sign-in
    async def _login(self, email, password, code):
        email = (email or "").strip()
        if not email or not password:
            return {"error": "email and password are required"}
        auth = self.lib.Auth(USER_AGENT, None, self._token_updated, hardware_id=self.store.hardware_id())
        try:
            await auth.async_fetch_token(email, password, code)
        except self.lib.Requires2FAError:
            await self._close(auth)
            self._pending = (email, password, self.clock() + PENDING_2FA_SECONDS)
            self.needs_2fa = True
            self.error = ""
            self.log(logging.INFO, "Ring asks for a verification code (sent by SMS, e-mail or app)")
            return {"needs_2fa": True}
        except self.lib.AuthenticationError:
            await self._close(auth)
            if code:
                self.error = "Ring did not accept the verification code"
                self.log(logging.WARNING, "%s", self.error)
                return {"error": self.error}
            self._pending = None
            self.needs_2fa = False
            self.error = "Ring did not accept the e-mail address or password"
            self.log(logging.WARNING, "sign-in failed: %s", self.error)
            return {"error": self.error}
        except Exception as e:
            await self._close(auth)
            msg = f"could not reach Ring ({type(e).__name__})"
            self.log(logging.WARNING, "sign-in failed: %s", msg)
            return {"error": msg}
        self._pending = None
        self.needs_2fa = False
        self.log(logging.INFO, "signed in to Ring; refresh token saved")
        await self._close_auth()
        ok = await self._connect(auth)
        return {"ok": True} if ok else {"error": self.error or "signed in, but listing the cameras failed"}

    async def _submit_2fa(self, code):
        code = str(code or "").strip()
        p = self._pending
        if not p or self.clock() > p[2]:
            self._pending = None
            self.needs_2fa = False
            return {"error": "no sign-in is waiting for a code (or it expired); enter e-mail and password again"}
        if not code:
            return {"error": "the verification code is required"}
        return await self._login(p[0], p[1], code)

    async def _logout(self):
        self._pending = None
        self.needs_2fa = False
        await self._close_auth()
        self.store.clear_token()
        self.logged_in = False
        self.error = ""
        with self._lock:
            self._devices = {}
            self._known = {}
        self._save_cache()
        self._publish()
        self.log(logging.INFO, "signed out; refresh token deleted. Also remove 'camwall' under Ring app "
                 "> Control Center > Authorized Client Devices if you no longer use it")
        return {"ok": True}

    def _token_updated(self, token):
        try:
            self.store.save_token(token)
        except OSError as e:
            self.log(logging.ERROR, "cannot save the refresh token to %s: %s", self.store.path, e)

    async def _close(self, auth):
        try:
            await auth.async_close()
        except Exception:
            pass

    async def _close_auth(self):
        auth, self._auth, self._ring = self._auth, None, None
        if auth is not None:
            await self._close(auth)

    # ------------------------------------------------------------ connection
    async def _connect(self, auth) -> bool:
        ring = self.lib.Ring(auth)
        try:
            await asyncio.wait_for(ring.async_update_data(), 60)
        except self.lib.AuthenticationError:
            await self._close(auth)
            self._auth_failed()
            return False
        except Exception as e:
            await self._close(auth)
            self.logged_in = False
            self.error = f"cannot reach Ring: {type(e).__name__}"
            delay = self._backoff.next()
            self._retry_at = self.clock() + delay
            self.log(logging.WARNING, "%s; retrying in %d s", self.error, delay)
            return False
        self._auth, self._ring = auth, ring
        self.error = ""
        self._backoff.reset()
        self._next_refresh = self.clock() + float(self.cfg.get("device_refresh_seconds", 600))
        self._load_devices()
        self.logged_in = True
        return True

    def _auth_failed(self):
        self.logged_in = False
        self.error = ("Ring no longer accepts camwall's saved sign-in (expired or revoked); "
                      "sign in again in the admin panel")
        self._retry_at = self.clock() + 3600
        self.log(logging.ERROR, "%s", self.error)

    def _load_devices(self):
        try:
            devs = list(self._ring.devices().video_devices)
        except Exception as e:
            self.log(logging.WARNING, "cannot list cameras: %s", e)
            return
        devices, known = {}, {}
        for d in devs:
            try:
                cid = ring_camera_id(d.device_id)
                if not cid:
                    continue
                devices[cid] = d
                known[cid] = {"name": str(d.name or cid), "battery": _is_battery(d), "device_id": str(d.device_id)}
            except Exception as e:
                self.log(logging.WARNING, "skipping a device: %s", e)
        with self._lock:
            added = sorted(set(known) - set(self._known))
            self._devices, self._known = devices, known
        for cid in added:
            k = known[cid]
            self.log(logging.INFO, "camera %s '%s'%s", cid, k["name"], " (battery)" if k["battery"] else "")
        self.log(logging.INFO, "%d camera(s) in the Ring account", len(known))
        self._save_cache()
        self._publish()

    def _save_cache(self):
        if not self.cache_path:
            return
        with self._lock:
            data = dict(self._known)
        try:
            write_json_atomic(self.cache_path, data)
        except OSError as e:
            self.log(logging.WARNING, "cannot save %s: %s", self.cache_path, e)

    def _publish(self):
        with self._lock:
            known = dict(self._known)
        idle = float(self.cfg.get("idle_stop_seconds", 20))
        self.on_entries([Entry(id=cid, name=k["name"], kind="ring", on_demand=True, battery=k.get("battery"),
                               idle_stop=idle, device_id=k["device_id"]) for cid, k in known.items()])

    # ------------------------------------------------------------ main loop
    async def _main(self):
        token = self.store.token() if self.lib else None
        if token:
            await self._connect_saved(token)
        elif self.lib:
            self.log(logging.INFO, "not signed in; sign in on the admin panel's Cameras page (Ring section)")
        while not self._stopping:
            await asyncio.sleep(5)
            try:
                await self._tick()
            except Exception:
                log.exception("ring: background task")

    async def _connect_saved(self, token):
        auth = self.lib.Auth(USER_AGENT, token, self._token_updated, hardware_id=self.store.hardware_id())
        await self._connect(auth)

    async def _tick(self):
        now = self.clock()
        if self._ring is None:
            token = self.store.token()
            if token and now >= self._retry_at and not self.needs_2fa:
                await self._connect_saved(token)
            return
        if now >= self._next_refresh:
            self._next_refresh = now + float(self.cfg.get("device_refresh_seconds", 600))
            try:
                await asyncio.wait_for(self._ring.async_update_devices(), 60)
                self._load_devices()
            except self.lib.AuthenticationError:
                await self._close_auth()
                self._auth_failed()
                return
            except Exception as e:
                self.log(logging.WARNING, "refreshing the camera list failed: %s", type(e).__name__)
        await self._snapshots(now)

    async def _snapshots(self, now):
        """Stills without hurting cameras (rules: stills.ring_intervals):
        1. every passive_snapshot_seconds, the stills Ring already holds (one
           call for all cameras, no wake-up);
        2. at most one NEW-picture request per tick, for cameras whose
           request interval is due (mains: snapshot_seconds; battery: only
           when battery_snapshot_seconds > 0), never during a live view;
           errors back off from 60 s to 1 h."""
        passive = float(self.cfg.get("passive_snapshot_seconds", 120) or 0)
        if passive > 0 and now >= self._passive_next and self._devices:
            self._passive_next = now + passive
            try:
                await asyncio.wait_for(self._passive(time.time()), 30)
                self._passive_backoff.reset()
            except self.lib.AuthenticationError:
                await self._close_auth()
                self._auth_failed()
                return
            except Exception as e:
                self._passive_next = now + max(passive, self._passive_backoff.next())
                self.log(logging.DEBUG, "reading Ring's stored stills failed: %s", describe_error(e))
        for cid, dev in list(self._devices.items()):
            with self._lock:
                if self._live.get(cid):
                    continue       # live frames are sampled instead; battery cameras cannot snapshot now
                info = self._known.get(cid, {})
            interval = stills.ring_intervals(self.cfg, cid, bool(info.get("battery")))["request"]
            if not self._still_sched.due(cid, now, interval, self.snapshot_age(cid)):
                continue
            try:
                data = await asyncio.wait_for(self._request_snapshot(dev), 45)
            except self.lib.AuthenticationError:
                await self._close_auth()
                self._auth_failed()
                return
            except Exception as e:
                data = None
                self.log(logging.DEBUG, "snapshot of %s failed: %s", cid, describe_error(e))
            if data:
                self._still_sched.ok(cid, now, interval)
                self.on_snapshot(cid, data, time.time(), source="ring-request")
            else:
                self._still_sched.fail(cid, now, interval)
            return                 # at most one snapshot request per tick
