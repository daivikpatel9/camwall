"""Camera / server health entities of the Home Assistant MQTT bridge.
python -m unittest discover -s web/tests   (paho-mqtt is not needed)"""
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import ha_mqtt  # noqa: E402


class FakePopups:
    def listing(self):
        return []


class FakeCore:
    def __init__(self, data_dir):
        self.DATA = Path(data_dir)
        self.HOOKS = []
        self.VERSION = "test"
        self.POPUPS = FakePopups()
        self.cams = [
            {"id": "door", "name": "Door", "kind": "rtsp", "state": "error", "error": "wrong username or password"},
            {"id": "ring_abc", "name": "Back", "kind": "ring", "on_demand": True, "state": "idle", "error": None,
             "ring": {"battery_level": 77, "wifi_rssi": -61}},
        ]
        self.brief = {"cpu_pct": 12.345, "gpu_pct": None}
        self.actions = []

    def cameras(self):
        return self.cams

    def saved_displays(self):
        return []

    def health_brief(self):
        return self.brief

    def camera_action(self, cid, action):
        self.actions.append((cid, action))
        return {"ok": True}

    def write_json_atomic(self, path, obj):
        Path(path).write_text(json.dumps(obj), encoding="utf-8")


class FakeInfo:
    rc = 0


class FakeClient:
    def __init__(self):
        self.pub = {}

    def publish(self, topic, payload, qos=0, retain=False):
        self.pub[topic] = payload
        return FakeInfo()


class HealthEntityTests(unittest.TestCase):
    def setUp(self):
        self._mqtt = ha_mqtt.mqtt
        ha_mqtt.mqtt = types.SimpleNamespace()       # pretend paho is installed
        self.tmp = tempfile.mkdtemp()
        self.core = FakeCore(self.tmp)
        self.bridge = ha_mqtt.Bridge({"host": "broker", "base_topic": "camwall"}, self.core)
        self.bridge.client = FakeClient()
        self.bridge.spawn = lambda fn: fn()

    def tearDown(self):
        ha_mqtt.mqtt = self._mqtt

    def test_entities(self):
        out = self.bridge.build()
        cfg = json.loads(out["homeassistant/sensor/camwall/camera_door_state/config"])
        self.assertEqual(cfg["state_topic"], "camwall/camera/door/state")
        self.assertEqual(cfg["unique_id"], "camwall_camera_door_state")
        self.assertEqual(out["camwall/camera/door/state"], "error")
        self.assertEqual(out["camwall/camera/door/error"], "wrong username or password")
        self.assertEqual(out["camwall/camera/ring_abc/error"], "none")
        self.assertIn("homeassistant/button/camwall/camera_door_retry/config", out)
        self.assertNotIn("homeassistant/button/camwall/camera_door_wake/config", out)
        self.assertIn("homeassistant/button/camwall/camera_ring_abc_wake/config", out)
        bat = json.loads(out["homeassistant/sensor/camwall/camera_ring_abc_battery/config"])
        self.assertEqual(bat["device_class"], "battery")
        self.assertEqual(out["camwall/camera/ring_abc/battery"], "77")
        self.assertEqual(out["camwall/camera/ring_abc/wifi"], "-61")
        self.assertNotIn("homeassistant/sensor/camwall/camera_door_battery/config", out)
        self.assertEqual(out["camwall/server/cpu"], "12.3")
        self.assertNotIn("camwall/server/gpu", out)

    def test_camera_removed_is_cleared(self):
        self.bridge.sync()
        topic = "homeassistant/sensor/camwall/camera_ring_abc_state/config"
        self.assertTrue(self.bridge.client.pub[topic])
        self.core.cams = self.core.cams[:1]
        self.bridge.sync()
        self.assertEqual(self.bridge.client.pub[topic], "")

    def test_buttons_call_core(self):
        self.bridge.handle("camwall/camera/ring_abc/wake/set", b"PRESS")
        self.bridge.handle("camwall/camera/door/retry/set", b"PRESS")
        self.bridge.handle("camwall/camera/bad id/retry/set", b"PRESS")
        self.bridge.handle("camwall/camera/door/explode/set", b"PRESS")
        self.assertEqual(self.core.actions, [("ring_abc", "wake"), ("door", "retry")])

    def test_brief_failure_is_harmless(self):
        def boom():
            raise RuntimeError("x")
        self.core.health_brief = boom
        out = self.bridge.build()
        self.assertNotIn("camwall/server/cpu", out)


if __name__ == "__main__":
    unittest.main()
