"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)

Payloads follow ring-mqtt's source (devices/base-ring-device.js publishDiscovery,
devices/camera.js publishAttributes / publishSnapshot)."""

import json
import os
import tempfile
import unittest

from catalog import read_json
from manager import RING_DEFAULTS
from ringmqtt import HostCheck, RingMqttSource, RingMqttState, entries_from_state, resolve_rtsp_url
from test_catalog import fake_jpeg

LOC = "5ab3c3e2-1234-4cde-9abc-0123456789ab"
DEV = "5c475e0a1b2c"
ADDON_SRC = f"rtsp://03cabcc9-ring-mqtt:8554/{DEV}_live"


def discovery(dev=DEV, name="Front Door", mf="Ring", loc=LOC):
    base = f"ring/{loc}/camera/{dev}"
    return f"homeassistant/camera/{loc}/{dev}_snapshot/config", json.dumps({
        "name": "Snapshot", "unique_id": f"{dev}_snapshot",
        "availability_topic": f"{base}/status", "payload_available": "online",
        "payload_not_available": "offline",
        "topic": f"{base}/snapshot/image", "json_attributes_topic": f"{base}/snapshot/attributes",
        "device": {"ids": [dev], "name": name, "mf": mf, "mdl": "Doorbell Pro"}}).encode()


def info(dev=DEV, src=ADDON_SRC, battery=False):
    attrs = {"firmwareStatus": "Up to Date", "lastUpdate": "2026-11-30T10:00:00Z",
             "stream_Source": src,
             "still_Image_URL": "https://homeassistant:8123{{ states.camera.front_door_snapshot.attributes.entity_picture }}"}
    if battery:
        attrs.update(batteryLevel=87, wirelessNetwork="MyWifi", wirelessSignal=-50)
    else:
        attrs.update(wiredNetwork="ethernet")
    return f"ring/{LOC}/camera/{dev}/info/state", json.dumps(attrs).encode()


class StateTests(unittest.TestCase):
    def test_full_camera(self):
        s = RingMqttState("ring", clock=lambda: 1000.0)
        self.assertEqual(s.handle(*discovery()), (True, None))
        self.assertEqual(s.devices[DEV]["name"], "Front Door")
        self.assertEqual(s.handle(*info(battery=True))[0], True)
        self.assertEqual(s.devices[DEV]["stream_source"], ADDON_SRC)
        self.assertTrue(s.devices[DEV]["battery"])
        self.assertEqual(s.handle(*info(battery=True)), (False, None))    # repeat: no change
        img = fake_jpeg(640, 360)
        changed, snap = s.handle(f"ring/{LOC}/camera/{DEV}/snapshot/image", img)
        self.assertFalse(changed)
        self.assertEqual(snap, (DEV, img, 1000.0))
        self.assertEqual(s.handle(f"ring/{LOC}/camera/{DEV}/status", b"offline"), (True, None))
        self.assertFalse(s.devices[DEV]["online"])

    def test_ignores_other_things(self):
        s = RingMqttState("ring")
        self.assertEqual(s.handle(*discovery(mf="Zigbee2MQTT")), (False, None))
        self.assertEqual(s.handle(f"homeassistant/camera/{LOC}/{DEV}_snapshot/config", b""), (False, None))
        self.assertEqual(s.handle(f"homeassistant/binary_sensor/{LOC}/{DEV}_motion/config", b"{}"), (False, None))
        self.assertEqual(s.handle(f"ring/{LOC}/alarm/xyz/info/state", b"{}"), (False, None))
        self.assertEqual(s.handle(f"ring/{LOC}/camera/{DEV}/snapshot/image", b"base64garbage"), (False, None))
        self.assertEqual(s.handle(f"ring/{LOC}/camera/{DEV}/info/state", b"not json"), (False, None))
        self.assertEqual(s.devices, {})

    def test_snapshot_alone_reveals_camera(self):
        s = RingMqttState("ring")
        changed, snap = s.handle(f"ring/{LOC}/camera/{DEV}/snapshot/image", fake_jpeg(1, 1))
        self.assertTrue(changed)
        self.assertIn(DEV, s.devices)

    def test_custom_topic(self):
        s = RingMqttState("home/ring")
        self.assertIn("home/ring/+/camera/+/info/state", s.subscriptions())
        self.assertTrue(s.handle(f"home/ring/{LOC}/camera/{DEV}/status", b"online")[0])
        self.assertFalse(s.handle(f"ring/{LOC}/camera/other/status", b"online")[0])

    def test_cache_roundtrip_and_expiry(self):
        t = [1000.0]
        s = RingMqttState("ring", clock=lambda: t[0])
        s.handle(*discovery())
        s.handle(*info())
        s2 = RingMqttState("ring", clock=lambda: t[0])
        s2.load(json.loads(json.dumps(s.dump())))
        self.assertEqual(s2.devices[DEV]["name"], "Front Door")
        self.assertEqual(s2.devices[DEV]["stream_source"], ADDON_SRC)
        t[0] += 31 * 86400
        self.assertTrue(s2.expire(30 * 86400))
        self.assertEqual(s2.devices, {})


class UrlTests(unittest.TestCase):
    def test_addon_hostname_falls_back_to_broker(self):
        url, how = resolve_rtsp_url(ADDON_SRC, DEV, mqtt_host="192.168.1.10", can_resolve=lambda h: False)
        self.assertEqual(url, f"rtsp://192.168.1.10:8554/{DEV}_live")
        self.assertIn("MQTT broker", how)

    def test_published_host_used_when_resolvable(self):
        url, how = resolve_rtsp_url(f"rtsp://192.168.1.50:8554/{DEV}_live", DEV, mqtt_host="192.168.1.10",
                                    can_resolve=lambda h: True)
        self.assertEqual(url, f"rtsp://192.168.1.50:8554/{DEV}_live")
        self.assertEqual(how, "published by ring-mqtt")

    def test_loopback_published_uses_broker(self):
        url, _ = resolve_rtsp_url(f"rtsp://localhost:8554/{DEV}_live", DEV, mqtt_host="10.0.0.2",
                                  can_resolve=lambda h: True)
        self.assertTrue(url.startswith("rtsp://10.0.0.2:8554/"))

    def test_override_port_and_credentials(self):
        url, how = resolve_rtsp_url(f"rtsp://ring:p%40ss@03cabcc9-ring-mqtt:8554/{DEV}_live", DEV,
                                    rtsp_host="ha.lan", rtsp_port=18554, mqtt_host="x",
                                    can_resolve=lambda h: False)
        self.assertEqual(url, f"rtsp://ring:p%40ss@ha.lan:18554/{DEV}_live")
        self.assertEqual(how, "[ring] rtsp_host")

    def test_no_source_yet_uses_pattern_and_config_creds(self):
        url, _ = resolve_rtsp_url(None, DEV, mqtt_host="192.168.1.10", user="cam", password="a@b")
        self.assertEqual(url, f"rtsp://cam:a%40b@192.168.1.10:8554/{DEV}_live")

    def test_ipv6_broker(self):
        url, _ = resolve_rtsp_url(None, DEV, mqtt_host="fd00::1")
        self.assertEqual(url, f"rtsp://[fd00::1]:8554/{DEV}_live")

    def test_hostcheck_caches(self):
        calls = []
        t = [0.0]

        def resolver(h):
            calls.append(h)
            raise OSError("nxdomain")
        hc = HostCheck(resolver, clock=lambda: t[0])
        self.assertFalse(hc("x"))
        self.assertFalse(hc("x"))
        self.assertEqual(len(calls), 1)
        t[0] += 3601
        hc("x")
        self.assertEqual(len(calls), 2)

    def test_entries(self):
        s = RingMqttState("ring")
        s.handle(*discovery())
        s.handle(*info())
        cfg = dict(RING_DEFAULTS, idle_stop_seconds=33.0)
        (e,) = entries_from_state(s, cfg, "192.168.1.10", lambda h: False)
        self.assertEqual((e.id, e.name, e.kind, e.on_demand, e.battery, e.idle_stop),
                         (f"ring_{DEV}", "Front Door", "ring-mqtt", True, False, 33.0))
        self.assertEqual(e.url, f"rtsp://192.168.1.10:8554/{DEV}_live")


class FakeClient:
    def __init__(self):
        self.calls = []
        self.subs = []

    def __getattr__(self, name):
        def f(*a, **k):
            self.calls.append(name)
            if name == "subscribe":
                self.subs.extend(t for t, _ in a[0])
        return f


class SourceTests(unittest.TestCase):
    def test_source_end_to_end_with_cache(self):
        with tempfile.TemporaryDirectory() as d:
            cache = os.path.join(d, "ring_mqtt_cache.json")
            got, snaps = [], []
            client = FakeClient()
            src = RingMqttSource({"host": "192.168.1.10", "port": 1883, "username": "u", "password": "p"},
                                 dict(RING_DEFAULTS), got.append, lambda *a: snaps.append(a),
                                 cache_path=cache, client_factory=lambda: client,
                                 can_resolve=lambda h: False)
            src.start()
            self.assertIn("connect_async", client.calls)
            self.assertIn("loop_start", client.calls)
            src._on_connect(client, None, {}, 0)
            self.assertIn(f"ring/+/camera/+/snapshot/image", client.subs)
            self.assertEqual(src.status(), {"enabled": True, "connected": True, "cameras": 0, "error": None})
            src.handle(*discovery())
            src.handle(*info())
            src.handle(f"ring/{LOC}/camera/{DEV}/snapshot/image", fake_jpeg(4, 4))
            self.assertEqual(got[-1][0].name, "Front Door")
            self.assertEqual(snaps[0][0], f"ring_{DEV}")
            self.assertEqual(src.status()["cameras"], 1)
            src._on_disconnect(client, None, 7)
            self.assertFalse(src.status()["connected"])
            self.assertIn(DEV, read_json(cache)["devices"])
            # a new process knows the camera before ring-mqtt says anything
            got2 = []
            src2 = RingMqttSource({"host": "192.168.1.10"}, dict(RING_DEFAULTS), got2.append, lambda *a: None,
                                  cache_path=cache, client_factory=FakeClient, can_resolve=lambda h: False)
            src2.start()
            self.assertEqual([e.id for e in got2[-1]], [f"ring_{DEV}"])

    def test_refused_connection(self):
        client = FakeClient()
        src = RingMqttSource({"host": "h"}, dict(RING_DEFAULTS), lambda e: None, lambda *a: None,
                             client_factory=lambda: client)
        src.start()
        src._on_connect(client, None, {}, 5)
        self.assertFalse(src.connected)
        self.assertIn("refused", src.last_error)


if __name__ == "__main__":
    unittest.main()
