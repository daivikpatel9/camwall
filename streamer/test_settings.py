"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)

settings.py (validation, defaults, file watching) and streamer.Control."""

import json
import logging
import os
import tempfile
import time
import unittest

import settings
from streamer import Control

PW = "Zz-very-secret-9"

EXAMPLE = {
    "version": 1,
    "cameras": [{"id": "driveway", "name": "Driveway", "url": f"rtsp://admin:{PW}@192.168.1.21:554/main",
                 "codec": "auto", "max_bitrate": None, "fps": None, "on_demand": False, "idle_stop_seconds": None}],
    "mqtt": {"enabled": False, "host": "", "port": 1883, "username": "", "password": "",
             "discovery_prefix": "homeassistant", "base_topic": "camwall"},
    "ring": {"mqtt": False, "mqtt_topic": "ring", "rtsp_host": "", "rtsp_port": None, "rtsp_user": "",
             "rtsp_password": "", "direct": False, "prefer": "mqtt", "idle_stop_seconds": 20,
             "snapshot_seconds": 60, "battery_snapshot_seconds": 0, "exclude": []},
    "encoder": {"mode": "va", "element": "", "bits_per_pixel": 0.08, "min_height": 180, "min_fps": 5,
                "min_bitrate": 60000, "start_bitrate": 1000000, "max_bitrate": 8000000,
                "smooth_mitigation": True, "va_memory": False},
}


def copy(**changes):
    s = json.loads(json.dumps(EXAMPLE))
    for path, value in changes.items():
        obj = s
        keys = path.split("__")
        for k in keys[:-1]:
            obj = obj[int(k)] if isinstance(obj, list) else obj[k]
        obj[int(keys[-1]) if isinstance(obj, list) else keys[-1]] = value
    return s


class NormalizeTests(unittest.TestCase):
    def test_contract_example(self):
        parts, errors = settings.normalize(EXAMPLE)
        self.assertEqual(errors, [])
        self.assertEqual(parts["cameras"], [{"id": "driveway", "name": "Driveway", "url": EXAMPLE["cameras"][0]["url"],
                                             "codec": "auto", "max_bitrate": None, "fps": None, "on_demand": False,
                                             "idle_stop_seconds": 20.0, "still_source": "auto",
                                             "still_seconds": None, "snapshot_url": ""}])
        self.assertIsNone(parts["mqtt"])
        self.assertEqual(parts["encoder"]["element"], "vah264lpenc")       # "" = default for the mode
        self.assertEqual(parts["ring"]["idle_stop_seconds"], 20.0)
        self.assertIsNone(parts["ring_mqtt_inactive"])

    def test_empty_and_missing_mean_defaults(self):
        parts, errors = settings.normalize({})
        self.assertEqual(errors, [])
        self.assertEqual(parts["cameras"], [])
        self.assertEqual(parts, settings.defaults())
        parts2, _ = settings.normalize({"version": 1, "cameras": [], "mqtt": None, "ring": {}, "encoder": {"mode": ""}})
        self.assertEqual(parts2, parts)
        sw, _ = settings.normalize({"encoder": {"mode": "software", "element": None}})
        self.assertEqual(sw["encoder"]["element"], "x264enc")

    def test_mqtt_and_ring_inactive(self):
        parts, errors = settings.normalize(copy(ring__mqtt=True))
        self.assertEqual(errors, [])
        self.assertIn("turned off", parts["ring_mqtt_inactive"])
        parts, errors = settings.normalize(copy(ring__mqtt=True, mqtt__enabled=True, mqtt__host="10.0.0.5",
                                                mqtt__username="u", mqtt__password=PW))
        self.assertEqual(errors, [])
        self.assertEqual(parts["mqtt"], {"host": "10.0.0.5", "port": 1883, "username": "u", "password": PW})
        self.assertIsNone(parts["ring_mqtt_inactive"])
        parts, _ = settings.normalize(copy(ring__mqtt=True, mqtt__enabled=True))
        self.assertEqual(parts["ring_mqtt_inactive"], "no MQTT broker host set")

    def test_errors_have_paths_and_no_secrets(self):
        bad = copy(cameras__0__codec="mjpeg", encoder__mode="gpu", mqtt__port=70000, ring__prefer="both",
                   ring__snapshot_seconds=5)
        bad["cameras"].append({"id": "driveway", "url": f"http://admin:{PW}@x/"})
        bad["cameras"].append({"id": "bad id!", "url": "rtsp://x/", "fps": -1, "on_demand": "yes"})
        bad["encoder"]["start_bitrate"] = 10
        _, errors = settings.normalize(bad)
        paths = {e["path"] for e in errors}
        for p in ("cameras[0].codec", "cameras[1].id", "cameras[1].url", "cameras[2].id", "cameras[2].fps",
                  "cameras[2].on_demand", "encoder.mode", "mqtt.port", "ring.prefer", "ring.snapshot_seconds",
                  "encoder.start_bitrate"):
            self.assertIn(p, paths)
        self.assertNotIn(PW, json.dumps(errors))

    def test_version_and_shape(self):
        self.assertEqual(settings.normalize([])[1][0]["path"], "")
        self.assertEqual(settings.normalize({"version": 2})[1][0]["path"], "version")
        self.assertEqual(settings.normalize({"cameras": {}})[1][0]["path"], "cameras")
        self.assertEqual(settings.normalize({"ring": {"bogus": 1}})[1][0]["path"], "ring.bogus")

    def test_from_toml(self):
        raw = {"camera": [{"id": "a", "url": "rtsp://h/x"}], "mqtt": {"host": "h", "password": PW},
               "ring": {"mqtt": True}, "encoder": {"mode": "software"}}
        parts, errors = settings.normalize(settings.from_toml(raw))
        self.assertEqual(errors, [])
        self.assertEqual(parts["mqtt"]["host"], "h")
        self.assertIsNone(parts["ring_mqtt_inactive"])
        self.assertEqual(parts["encoder"]["element"], "x264enc")


def write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(obj if isinstance(obj, str) else json.dumps(obj))
    os.replace(tmp, path)
    # make sure the change is visible even on coarse-mtime filesystems
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "settings.json")
        self.fallback, _ = settings.normalize(settings.from_toml({"camera": [{"id": "old", "url": "rtsp://h/x"}]}))
        self.src = settings.SettingsSource(self.path, self.fallback)

    def test_fallback_then_file_then_invalid_then_deleted(self):
        parts = self.src.check(force=True)
        self.assertEqual([c["id"] for c in parts["cameras"]], ["old"])
        self.assertEqual(self.src.status(), {"applied_version_mtime": None, "restart_required": False, "errors": []})
        self.assertIsNone(self.src.check())                         # nothing changed

        write(self.path, EXAMPLE)
        parts = self.src.check()
        self.assertEqual([c["id"] for c in parts["cameras"]], ["driveway"])
        mtime = self.src.status()["applied_version_mtime"]
        self.assertAlmostEqual(mtime, os.stat(self.path).st_mtime, places=3)
        self.assertIsNone(self.src.check(force=True))                # same content: no re-apply

        with self.assertLogs("camwall", logging.ERROR) as cm:
            write(self.path, copy(cameras__0__url="http://nope"))
            self.assertIsNone(self.src.check())                      # rejected: keep last good
        self.assertNotIn(PW, "\n".join(cm.output))
        st = self.src.status()
        self.assertEqual(st["errors"][0]["path"], "cameras[0].url")
        self.assertEqual(st["applied_version_mtime"], mtime)
        self.assertEqual([c["id"] for c in self.src.current["cameras"]], ["driveway"])

        write(self.path, "{ not json")
        self.assertIsNone(self.src.check())
        self.assertIn("cannot read", self.src.status()["errors"][0]["message"])

        write(self.path, copy(cameras=[]))                           # zero cameras is valid
        self.assertEqual(self.src.check()["cameras"], [])
        self.assertEqual(self.src.status()["errors"], [])

        os.unlink(self.path)                                         # "start over"
        self.assertEqual([c["id"] for c in self.src.check()["cameras"]], ["old"])

    def test_invalid_at_start_uses_fallback(self):
        write(self.path, {"cameras": [{"id": "x"}]})
        parts = self.src.check(force=True)
        self.assertEqual([c["id"] for c in parts["cameras"]], ["old"])
        self.assertTrue(self.src.status()["errors"])


class ControlTests(unittest.TestCase):
    def test_restart_required_and_apply(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.json")
            write(path, EXAMPLE)
            src = settings.SettingsSource(path, settings.defaults())
            boot = settings.SettingsSource(path, settings.defaults()).check(force=True)["encoder"]
            applied, exits = [], []
            c = Control(src, applied.append, boot, request_exit=lambda: exits.append(1),
                        extra_errors=[{"path": "environment", "message": "no GPU"}])
            c.reload()
            self.assertEqual(len(applied), 1)
            self.assertFalse(c.settings_status()["restart_required"])
            self.assertEqual(c.settings_status()["errors"], [{"path": "environment", "message": "no GPU"}])
            write(path, copy(encoder__bits_per_pixel=0.12))
            self.assertTrue(c.check())
            self.assertTrue(c.settings_status()["restart_required"])
            write(path, EXAMPLE)                                     # changed back
            c.check()
            self.assertFalse(c.settings_status()["restart_required"])
            c.restart()
            self.assertEqual(exits, [1])


if __name__ == "__main__":
    unittest.main()
