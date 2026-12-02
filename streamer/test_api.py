"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)

Internal API (api.py), its HTTP wiring in streamer.HintServer, the [ring]
config, the Manager glue and the HintStore demand view. No GStreamer needed."""

import json
import os
import socket
import tempfile
import time
import unittest
import urllib.error
import urllib.request

import streamer
from api import Api
from catalog import Entry
from manager import Manager
from test_catalog import fake_jpeg

BASE_TOML = """
[server]
hint_port = 8445
[mqtt]
host = "192.168.1.10"
username = "camwall"
password = "pw"
[encoder]
mode = "software"
element = "x264enc"
"""
CAM = """
[[camera]]
id = "driveway"
url = "rtsp://admin:x@192.168.1.21:554/h264Preview_01_main"
"""


def load(text):
    with tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False) as f:
        f.write(text)
    try:
        return streamer.load_config(f.name)
    finally:
        os.unlink(f.name)


class ConfigTests(unittest.TestCase):
    def test_example_config_still_loads(self):
        here = os.path.dirname(os.path.abspath(__file__))
        cfg = streamer.load_config(os.path.join(here, "..", "config", "config.toml"))
        self.assertEqual((cfg["cameras"], cfg["config_errors"]), ([], []))   # admin login only
        self.assertFalse(cfg["ring"]["mqtt"] or cfg["ring"]["direct"])
        # the user's local test file (old-style tables) still loads, as the fallback
        cfg = streamer.load_config(os.path.join(here, "..", "config", "local-test.toml"))
        self.assertEqual(len(cfg["cameras"]), 5)
        self.assertEqual(cfg["config_errors"], [])

    def test_ring_absent_means_off(self):
        cfg = load(BASE_TOML + CAM)
        self.assertEqual((cfg["ring"]["mqtt"], cfg["ring"]["direct"]), (False, False))
        cfg = load(BASE_TOML)        # no cameras at all is fine now (added in the admin UI)
        self.assertEqual((cfg["cameras"], cfg["config_errors"]), ([], []))

    def test_minimal_config(self):
        cfg = load('[admin]\nusername = "admin"\npassword = "x"\n')
        self.assertEqual(cfg["server"], {"web_port": 8080, "signalling_port": 8443, "hint_port": 8445})
        self.assertEqual(cfg["cameras"], [])
        self.assertIsNone(cfg["mqtt"])
        self.assertEqual(cfg["encoder"]["element"], "vah264lpenc")
        with self.assertRaises(streamer.ConfigError):
            load('[server]\nhint_port = "x"\n')

    def test_ring_only(self):
        cfg = load(BASE_TOML + '[ring]\nmqtt = true\ndirect = true\nprefer = "direct"\nidle_stop_seconds = 30\n'
                   'rtsp_host = "192.168.1.10"\nexclude = ["Garage"]\n')
        r = cfg["ring"]
        self.assertEqual((r["mqtt"], r["direct"], r["prefer"], r["idle_stop_seconds"], r["rtsp_host"]),
                         (True, True, "direct", 30.0, "192.168.1.10"))
        self.assertEqual(cfg["mqtt"]["host"], "192.168.1.10")

    def test_ring_errors(self):
        for bad in ('[ring]\nmqtt = "yes"\n', '[ring]\nprefer = "both"\n', '[ring]\nsnapshot_seconds = 5\n',
                    '[ring]\nbattery_snapshot_seconds = 60\n', '[ring]\nrtsp_host = "rtsp://x/"\n',
                    '[ring]\ntypo = 1\n', '[ring]\nrtsp_port = 0\n'):
            cfg = load(BASE_TOML + CAM + bad)       # reported, not fatal
            self.assertTrue(cfg["config_errors"], bad)
            self.assertTrue(all(e["path"].startswith("config.toml: ring") for e in cfg["config_errors"]), bad)
        cfg = load(BASE_TOML.replace("[mqtt]", "[mqttx]") + CAM + "[ring]\nmqtt = true\n")
        self.assertEqual(cfg["config_errors"], [])
        self.assertIn("off", cfg["ring_mqtt_inactive"])          # inactive, not an error

    def test_on_demand_camera_flag(self):
        cfg = load(BASE_TOML + CAM + "on_demand = true\nidle_stop_seconds = 45\n")
        self.assertTrue(cfg["cameras"][0]["on_demand"])
        self.assertEqual(cfg["cameras"][0]["idle_stop_seconds"], 45.0)
        cfg = load(BASE_TOML + CAM + 'on_demand = "yes"\n')
        self.assertEqual(cfg["cameras"], [])
        self.assertEqual(cfg["config_errors"][0]["path"], "config.toml: cameras[0].on_demand")

    def test_check_config_cli(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.toml")
            with open(p, "w") as f:
                f.write(BASE_TOML + CAM + "[ring]\nmqtt = true\n")
            data = os.path.join(d, "data")
            self.assertEqual(streamer.main(["--config", p, "--data", data, "--check-config"]), 0)
            os.makedirs(data)
            with open(os.path.join(data, "settings.json"), "w") as f:
                json.dump({"version": 1, "cameras": [{"id": "a", "url": "http://x"}]}, f)
            self.assertEqual(streamer.main(["--config", p, "--data", data, "--check-config"]), 2)
            with open(os.path.join(data, "settings.json"), "w") as f:
                json.dump({"version": 1, "cameras": []}, f)
            self.assertEqual(streamer.main(["--config", p, "--data", data, "--check-config"]), 0)
            with open(p, "w") as f:                  # legacy table problems are reported too
                f.write(BASE_TOML.replace('mode = "software"', 'mode = "gpu"') + CAM)
            self.assertEqual(streamer.main(["--config", p, "--data", data, "--check-config"]), 2)


class FakeDirect:
    def __init__(self, on_entries, on_snapshot, snapshot_age=None, cache_path=None):
        self.on_entries, self.on_snapshot = on_entries, on_snapshot
        self.logins = []

    def start(self):
        self.on_entries([Entry(id="ring_aa", name="Doorbell", kind="ring", on_demand=True, battery=True,
                               device_id="aa")])

    def stop(self):
        pass

    def status(self):
        return {"enabled": True, "logged_in": False, "needs_2fa": True, "error": None, "cameras": 1,
                "token": "SHOULD-NOT-LEAK"}

    def login(self, email, password):
        self.logins.append(email)
        return {"needs_2fa": True, "password": password}

    def submit_2fa(self, code):
        return {"ok": True, "refresh_token": "SHOULD-NOT-LEAK"}

    def logout(self):
        return {"ok": True}


def make_manager(d, direct=True):
    cfg = load(BASE_TOML + CAM + f"[ring]\ndirect = {'true' if direct else 'false'}\n")
    return Manager(cfg, d, direct_factory=(lambda *a, **k: FakeDirect(*a, **k)) if direct else None)


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.m = make_manager(self.tmp.name)
        self.m.start()
        self.api = Api(self.m)

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, method, path, body=None, headers=None):
        code, hdrs, out = self.api.handle(method, path, headers or {}, json.dumps(body).encode() if body is not None else b"")
        h = dict(hdrs)
        return code, h, (json.loads(out) if h.get("Content-Type") == "application/json" else out)

    def test_cameras_shape(self):
        self.m.info.update("driveway", 2560, 1440, 25.0)
        code, _, data = self.call("GET", "/cameras")
        self.assertEqual(code, 200)
        cams = data["cameras"]
        self.assertEqual([c["id"] for c in cams], ["driveway", "ring_aa"])
        keys = {"id", "name", "kind", "on_demand", "has_snapshot", "state", "battery", "width", "height", "fps",
                "error", "failures", "last_error_at", "retry_in", "stage", "still_at", "still_source"}
        for c in cams:
            self.assertEqual(set(c) - {"ring"}, keys)
        self.assertNotIn("ring", cams[0])
        self.assertEqual(cams[1]["ring"]["sources"], ["ring"])
        self.assertEqual(cams[0], {"id": "driveway", "name": "driveway", "kind": "rtsp", "on_demand": False,
                                   "has_snapshot": False, "state": "idle", "battery": None,
                                   "width": 2560, "height": 1440, "fps": 25.0, "error": None, "failures": 0,
                                   "last_error_at": None, "retry_in": None, "stage": None,
                                   "still_at": None, "still_source": None})
        self.assertEqual((cams[1]["kind"], cams[1]["battery"], cams[1]["width"]), ("ring", True, None))
        self.assertNotIn("rtsp://", json.dumps(data))           # no URLs, so no passwords

    def test_snapshot(self):
        self.assertEqual(self.call("GET", "/snapshot/ring_aa")[0], 404)
        self.assertEqual(self.call("GET", "/snapshot/../etc")[0], 404)
        img = fake_jpeg(640, 360)
        self.m.on_snapshot("ring_aa", img, 1_700_000_000)
        code, h, out = self.call("GET", "/snapshot/ring_aa")
        self.assertEqual((code, h["Content-Type"], out), (200, "image/jpeg", img))
        self.assertEqual(h["Last-Modified"], "Tue, 14 Nov 2023 22:13:20 GMT")
        self.assertEqual(self.call("GET", "/snapshot/ring_aa", headers={"If-Modified-Since": h["Last-Modified"]})[0], 304)
        cams = {c["id"]: c for c in self.call("GET", "/cameras")[2]["cameras"]}
        self.assertTrue(cams["ring_aa"]["has_snapshot"])
        self.assertEqual((cams["ring_aa"]["width"], cams["ring_aa"]["height"]), (640, 360))

    def test_ring_endpoints_never_leak(self):
        code, _, st = self.call("GET", "/ring/status")
        self.assertEqual(st, {"mqtt": {"enabled": False, "connected": False, "cameras": 0, "error": None},
                              "direct": {"enabled": True, "logged_in": False, "needs_2fa": True,
                                         "error": None, "cameras": 1}})
        self.assertEqual(self.call("POST", "/ring/login", {"email": "a@b.c", "password": "pw"})[2], {"needs_2fa": True})
        self.assertEqual(self.call("POST", "/ring/2fa", {"code": 123456})[2], {"ok": True})
        self.assertEqual(self.call("POST", "/ring/logout", {})[2], {"ok": True})
        self.assertEqual(self.call("POST", "/ring/login", {"email": "a@b.c"})[0], 400)
        self.assertEqual(self.call("POST", "/ring/2fa", {})[0], 400)
        code, _, out = self.api.handle("POST", "/ring/login", {}, b"{not json")[:3]
        self.assertEqual(code, 400)
        self.assertIsNone(self.api.handle("GET", "/nope", {}, b""))

    def test_direct_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            api = Api(make_manager(d, direct=False))
            code, _, out = api.handle("POST", "/ring/login", {}, b'{"email": "a", "password": "b"}')
            self.assertEqual(code, 409)
            self.assertIn("Built-in Ring sign-in", json.loads(out)["error"])
            st = json.loads(api.handle("GET", "/ring/status", {}, b"")[2])
            self.assertFalse(st["direct"]["enabled"])


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class HttpTests(unittest.TestCase):
    def test_hint_server_with_api(self):
        with tempfile.TemporaryDirectory() as d:
            m = make_manager(d)
            m.start()
            hints = streamer.HintStore()
            port = free_port()
            hs = streamer.HintServer(port, hints, api=Api(m))
            hs.start()
            try:
                base = f"http://127.0.0.1:{port}"
                with urllib.request.urlopen(base + "/cameras", timeout=5) as r:
                    self.assertEqual(len(json.load(r)["cameras"]), 2)
                req = urllib.request.Request(base + "/hint", method="POST",
                                             data=json.dumps({"peer": "p1", "tiles": {"ring_aa": {"w": 640, "h": 360}}}).encode())
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertTrue(json.load(r)["ok"])
                req = urllib.request.Request(base + "/ring/login", method="POST",
                                             data=json.dumps({"email": "a@b.c", "password": "x"}).encode())
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(json.load(r), {"needs_2fa": True})
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    urllib.request.urlopen(base + "/snapshot/ring_aa", timeout=5)
                self.assertEqual(cm.exception.code, 404)
                cm.exception.close()
                with urllib.request.urlopen(base + "/status", timeout=5) as r:
                    self.assertIn("p1", json.load(r)["hints"])
            finally:
                hs.stop()


class HintStoreDemandTests(unittest.TestCase):
    def test_peer_views(self):
        h = streamer.HintStore()
        h.set("p1", {"ring_aa": {}})
        (v,) = h.peer_views()
        self.assertEqual((v.cams, v.consumers, v.gone), (frozenset({"ring_aa"}), 0, False))
        h.consumer_added("p1")
        h.consumer_removed("p1")                    # the page went away
        self.assertTrue(h.peer_views()[0].gone)
        h.set("p1", {"ring_aa": {}})                # ...no: it posted again, so it is open
        self.assertFalse(h.peer_views()[0].gone)
        h.consumer_added("p1")
        h.consumer_removed("p1", ours=True)         # camwall restarted the camera
        self.assertFalse(h.peer_views()[0].gone)


if __name__ == "__main__":
    unittest.main()
