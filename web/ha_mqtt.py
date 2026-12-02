"""Home Assistant link over MQTT, with MQTT discovery. Settings come from the
settings store (admin UI); Manager.apply() reconnects live when they change.
paho-mqtt is needed only when MQTT is enabled.

Entities (one HA device "Camwall"):
  select         <name> view    state  <base>/display/<name>/show
                                command <base>/display/<name>/show/set
                                options default, cameras, idle, camera:<id>...
  binary_sensor  <name> online  state  <base>/display/<name>/online  (ON/OFF, connectivity)
  switch         <popup name>   state  <base>/popup/<id>/state       (ON/OFF)
                                command <base>/popup/<id>/set
Other topics:
  <base>/status                  online/offline (availability, last will), retained
  <base>/display/<name>/state    JSON {"show","effective","viewers","popups"}, retained
  <base>/display/all/show/set    switch every display
Commands:
  .../show/set   "cameras"  or  {"show": "camera:driveway", "seconds": 90}
  .../popup/<id>/set   "ON" | "OFF" | "TOGGLE"  or  {"state": "ON", "seconds": 30, "display": "kitchen"}
Retained command messages are ignored, so an old command is never replayed
at startup; state topics are published (retained) from camwall's own state.
"""
import json
import threading
import time

try:
    import paho.mqtt.client as mqtt
except ImportError:  # only needed when MQTT is enabled
    mqtt = None


def _log(msg):
    print(f"mqtt: {msg}", flush=True)


class Bridge:
    def __init__(self, cfg, core):
        if mqtt is None:
            raise ImportError("paho-mqtt not installed")
        self.core = core
        self.stopped = False
        self.host = str(cfg.get("host") or "").strip()
        if not self.host:
            raise ValueError("the MQTT broker host is missing (Settings > Home Assistant)")
        self.port = int(cfg.get("port", 1883))
        self.username = cfg.get("username") or None
        self.password = cfg.get("password") or None
        self.disc = str(cfg.get("discovery_prefix", "homeassistant")).strip("/")
        self.base = str(cfg.get("base_topic", "camwall")).strip("/")
        self.avail = f"{self.base}/status"
        self.connected = False
        self.last_error = ""
        self.client = None
        self.lock = threading.Lock()
        self.cache = {}            # topic -> payload last published (retained)
        self.cam_options = []      # camera:<id> options last published
        self.kick_ev = threading.Event()
        self.known_file = core.DATA / "mqtt_entities.json"
        try:
            self.known = set(json.loads(self.known_file.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            self.known = set()     # discovery topics published by an earlier run

    # ---------------------------------------------------------- public
    def status(self):
        return {"enabled": True, "connected": self.connected, "last_error": self.last_error}

    def kick(self):
        self.kick_ev.set()

    def stop(self):
        """Disconnect cleanly (settings changed or MQTT disabled)."""
        self.stopped = True
        try:
            self.core.HOOKS.remove(self.kick)
        except ValueError:
            pass
        self.kick_ev.set()
        c = self.client
        if c is not None:
            try:
                if self.connected:
                    c.publish(self.avail, "offline", qos=1, retain=True)
                c.disconnect()
            except Exception:
                pass
            try:
                c.loop_stop()
            except Exception:
                pass
        self.connected = False

    def start(self, client=None):
        if client is None:
            cid = f"camwall-{self.base.replace('/', '-')}"
            if hasattr(mqtt, "CallbackAPIVersion"):  # paho-mqtt >= 2
                client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=cid)
            else:
                client = mqtt.Client(client_id=cid)
        self.client = client
        client.will_set(self.avail, "offline", qos=1, retain=True)
        if self.username:
            client.username_pw_set(self.username, self.password)
        client.reconnect_delay_set(min_delay=1, max_delay=30)
        client.on_connect = self.on_connect
        client.on_disconnect = self.on_disconnect
        client.on_message = self.on_message
        client.on_connect_fail = self.on_connect_fail
        self.core.HOOKS.append(self.kick)
        threading.Thread(target=self.worker, name="mqtt-sync", daemon=True).start()
        _log(f"connecting to {self.host}:{self.port} (base topic {self.base})")
        client.connect_async(self.host, self.port, keepalive=30)
        client.loop_start()  # retries the first connection and reconnects forever
        return self

    # ---------------------------------------------------------- callbacks
    def _error(self, msg):
        if msg != self.last_error:
            _log(msg)
        self.last_error = msg

    def on_connect(self, client, userdata, flags, rc, properties=None):
        failed = rc.is_failure if hasattr(rc, "is_failure") else rc != 0
        if failed:
            text = str(rc) if not isinstance(rc, int) else mqtt.connack_string(rc)
            self.connected = False
            self._error(f"connection to {self.host}:{self.port} refused: {text}")
            return
        self.connected = True
        self.last_error = ""
        _log(f"connected to {self.host}:{self.port}")
        client.publish(self.avail, "online", qos=1, retain=True)
        client.subscribe([(f"{self.base}/display/+/show/set", 1), (f"{self.base}/popup/+/set", 1),
                          (f"{self.base}/audio/+/set", 1), (f"{self.base}/audio/+/+/set", 1)])
        with self.lock:
            self.cache = {}  # the broker may have lost retained state: publish it all
        self.kick()

    def on_disconnect(self, client, userdata, *args):
        # paho 1.x: (rc); paho 2.x: (flags, reason_code, properties)
        rc = args[1] if len(args) >= 2 else (args[0] if args else None)
        was = self.connected
        self.connected = False
        if was:  # a refused connect also ends here; keep its error message
            _log(f"disconnected ({rc}); reconnecting")
            self.last_error = f"disconnected: {rc}"

    def on_connect_fail(self, client, userdata):
        self.connected = False
        self._error(f"cannot reach broker {self.host}:{self.port}; retrying")

    def on_message(self, client, userdata, msg):
        if msg.retain:
            return  # a stale retained command: never act on it
        try:
            self.handle(msg.topic, msg.payload)
        except Exception as e:  # a bad message must not kill the network thread
            _log(f"command on {msg.topic} failed: {e}")

    # ---------------------------------------------------------- commands
    def handle(self, topic, payload):
        if not topic.startswith(self.base + "/"):
            return
        parts = topic[len(self.base) + 1:].split("/")
        text = payload.decode("utf-8", "replace").strip() if isinstance(payload, bytes) else str(payload).strip()
        try:
            data = json.loads(text)
        except ValueError:
            data = text
        if len(parts) == 4 and parts[0] == "display" and parts[2:] == ["show", "set"]:
            if isinstance(data, dict):
                show, seconds = data.get("show", "cameras"), data.get("seconds", 0)
            elif isinstance(data, str):
                show, seconds = data, 0
            else:
                raise ValueError(f"bad payload {text!r}")
            try:
                self.core.apply_show(parts[1], show, seconds)
            except (ValueError, LookupError) as e:
                _log(f"{topic}: {e}")
        elif len(parts) == 3 and parts[0] == "popup" and parts[2] == "set":
            seconds = display = None
            if isinstance(data, dict):
                st = data.get("state", "ON")
                seconds, display = data.get("seconds"), data.get("display")
            else:
                st = data
            action = {"ON": "on", "OFF": "off", "TOGGLE": "toggle"}.get(str(st).upper())
            if not action:
                raise ValueError(f"bad payload {text!r}")
            try:
                self.core.POPUPS.command(parts[1], action, seconds, display)
            except (ValueError, LookupError) as e:
                _log(f"{topic}: {e}")
            self.kick()  # re-assert the state even if nothing changed
        elif parts[0] == "audio" and len(parts) in (3, 4) and parts[-1] == "set":
            self.handle_audio(topic, parts[1], parts[2] if len(parts) == 4 else None, data, text)

    def handle_audio(self, topic, pid, sub, data, text):
        """Audio commands. sub: None (JSON command topic), sound, stop, volume, url."""
        audio, sounds = getattr(self.core, "AUDIO", None), getattr(self.core, "SOUNDS", None)
        if audio is None:
            return
        try:
            if sub is None:
                if isinstance(data, dict):
                    cmd = data.get("cmd") or ("play" if ("sound" in data or "url" in data) else None)
                    if not cmd:
                        raise ValueError(f"bad payload {text!r}")
                    audio.command(pid, cmd, data, sounds)
                elif isinstance(data, str) and data.lower() in ("stop", "pause", "resume"):
                    audio.command(pid, data.lower(), {}, sounds)
                else:
                    raise ValueError(f"bad payload {text!r}")
            elif sub == "sound":
                if text and text != "none":
                    audio.command(pid, "play", {"sound": text}, sounds)
                self.reset(f"{self.base}/audio/{pid}/sound")   # the select returns to "none"
            elif sub == "stop":
                audio.command(pid, "stop", {}, sounds)
            elif sub == "volume":
                audio.command(pid, "volume", {"volume": max(0.0, min(100.0, float(text))) / 100}, sounds)
            elif sub == "url":
                if text:
                    audio.command(pid, "play", {"url": text}, sounds)
                self.reset(f"{self.base}/audio/{pid}/url")
        except (ValueError, LookupError) as e:
            _log(f"{topic}: {e}")

    def reset(self, topic):
        """Forget a cached state topic so the next sync republishes it."""
        with self.lock:
            self.cache.pop(topic, None)
        self.kick()

    # ---------------------------------------------------------- state
    def build(self):
        """Every retained topic camwall should currently have: {topic: payload}."""
        core, base, disc = self.core, self.base, self.disc
        version = str(getattr(core, "VERSION", ""))
        # A second camwall on the same broker (another base topic) must be its own device.
        ident, dname = ("camwall", "Camwall") if base == "camwall" else \
            ("camwall_" + base.replace("/", "_"), f"Camwall ({base})")
        device = {"identifiers": [ident], "name": dname, "manufacturer": "camwall",
                  "model": "Camera wall", "sw_version": version}
        # origin: recommended by Home Assistant's MQTT discovery (shown in its logs).
        common = {"availability_topic": self.avail, "device": device,
                  "origin": {"name": "camwall", "sw_version": version}}
        cams = [f"camera:{c['id']}" for c in core.cameras()]
        if getattr(core, "streamer_cameras", lambda: [])() is None:
            # Streamer briefly unreachable: keep discovered (Ring) cameras so
            # HA's select options do not flap.
            cams = list(dict.fromkeys(cams + self.cam_options))
        self.cam_options = cams
        options = ["default", "cameras", "idle"] + cams
        out = {}
        for name in core.saved_displays():
            st = core.display_status(name)
            t = f"{base}/display/{name}"
            out[f"{disc}/select/{base}/display_{name}_view/config"] = json.dumps(dict(
                common, name=f"{name} view", unique_id=f"{base}_display_{name}_view",
                state_topic=f"{t}/show", command_topic=f"{t}/show/set",
                options=options, icon="mdi:monitor-dashboard"))
            out[f"{disc}/binary_sensor/{base}/display_{name}_online/config"] = json.dumps(dict(
                common, name=f"{name} online", unique_id=f"{base}_display_{name}_online",
                state_topic=f"{t}/online", device_class="connectivity",
                payload_on="ON", payload_off="OFF"))
            out[f"{t}/show"] = st["show"]
            out[f"{t}/online"] = "ON" if st["viewers"] > 0 else "OFF"
            out[f"{t}/state"] = json.dumps({k: st[k] for k in ("show", "effective", "viewers", "popups")})
        audio, sounds = getattr(core, "AUDIO", None), getattr(core, "SOUNDS", None)
        if audio is not None and sounds is not None:
            sound_opts = ["none"] + [x["id"] for x in sounds.listing()]
            for pl in audio.listing():
                if pl["kind"] != "device":
                    continue
                pid, nm, t = pl["id"], pl["name"], f"{base}/audio/{pl['id']}"
                ent = lambda comp, suffix: f"{disc}/{comp}/{base}/audio_{pid}_{suffix}/config"
                uid = f"{base}_audio_{pid}"
                out[ent("select", "sound")] = json.dumps(dict(common, name=f"{nm} play sound", unique_id=uid + "_sound",
                    state_topic=f"{t}/sound", command_topic=f"{t}/sound/set", options=sound_opts, icon="mdi:music-note"))
                out[ent("button", "stop")] = json.dumps(dict(common, name=f"{nm} stop sound", unique_id=uid + "_stop",
                    command_topic=f"{t}/stop/set", payload_press="PRESS", icon="mdi:stop"))
                out[ent("number", "volume")] = json.dumps(dict(common, name=f"{nm} volume", unique_id=uid + "_volume",
                    state_topic=f"{t}/volume", command_topic=f"{t}/volume/set", min=0, max=100, step=1, mode="slider",
                    unit_of_measurement="%", icon="mdi:volume-high"))
                out[ent("text", "url")] = json.dumps(dict(common, name=f"{nm} play URL", unique_id=uid + "_url",
                    state_topic=f"{t}/url", command_topic=f"{t}/url/set", max=255, icon="mdi:link"))
                out[ent("sensor", "state")] = json.dumps(dict(common, name=f"{nm} audio", unique_id=uid + "_state",
                    state_topic=f"{t}/state", icon="mdi:speaker"))
                out[f"{t}/sound"] = "none"
                out[f"{t}/url"] = ""
                out[f"{t}/volume"] = str(round((0 if pl["muted"] else pl["volume"]) * 100))
                out[f"{t}/state"] = pl["state"]
        for p in core.POPUPS.listing():
            t = f"{base}/popup/{p['id']}"
            out[f"{disc}/switch/{base}/popup_{p['id']}/config"] = json.dumps(dict(
                common, name=p["name"], unique_id=f"{base}_popup_{p['id']}",
                state_topic=f"{t}/state", command_topic=f"{t}/set",
                payload_on="ON", payload_off="OFF", state_on="ON", state_off="OFF",
                icon="mdi:alert-circle-outline"))
            out[f"{t}/state"] = "ON" if p["on"] else "OFF"
        return out

    def _publish(self, topic, payload):
        info = self.client.publish(topic, payload, qos=1, retain=True)
        return getattr(info, "rc", 0) == 0

    def sync(self):
        desired = self.build()
        with self.lock:
            for topic, payload in desired.items():
                if self.cache.get(topic) != payload and self._publish(topic, payload):
                    self.cache[topic] = payload
            # Entities that no longer exist: an empty retained message removes them.
            stale = [t for t in self.cache if t not in desired]
            stale += [t for t in self.known if t not in desired and t not in self.cache]
            for topic in stale:
                if self._publish(topic, ""):
                    self.cache.pop(topic, None)
            known = {t for t in desired if t.startswith(self.disc + "/")}
            if known != self.known:
                self.known = known
                try:
                    self.core.write_json_atomic(self.known_file, sorted(known))
                except OSError as e:
                    _log(f"cannot save {self.known_file.name}: {e}")

    def worker(self):
        while not self.stopped:
            self.kick_ev.wait(60)  # also a periodic resync (camera list changes)
            self.kick_ev.clear()
            if self.stopped:
                return
            time.sleep(0.1)        # coalesce bursts of changes
            if not self.connected:
                continue
            try:
                self.sync()
            except Exception as e:
                _log(f"sync failed: {e}")


def start(cfg, core):
    return Bridge(cfg, core).start()


class Manager:
    """Owns the bridge; apply() (re)connects when the MQTT settings change."""

    def __init__(self, core):
        self.core = core
        self.bridge = None
        self.key = None
        self.enabled = False
        self.error = ""
        self.lock = threading.Lock()

    def apply(self, cfg):
        cfg = dict(cfg or {})
        key = json.dumps(cfg, sort_keys=True)
        with self.lock:
            if key == self.key:
                return
            self.key = key
            if self.bridge:
                self.bridge.stop()
                self.bridge = None
            self.enabled = bool(cfg.get("enabled"))
            self.error = ""
            if not self.enabled:
                _log("disabled")
                return
            try:
                self.bridge = Bridge(cfg, self.core).start()
            except ImportError:
                self.error = "paho-mqtt not installed"
                _log("paho-mqtt not installed; Home Assistant MQTT link unavailable")
            except Exception as e:  # bad settings must not break the server
                self.error = str(e)
                _log(f"could not start: {e}")

    def status(self):
        b = self.bridge
        if b is not None:
            return b.status()
        return {"enabled": self.enabled, "connected": False, "last_error": self.error}
