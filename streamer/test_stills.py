"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)"""

import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import stills
from api import Api
from manager import RING_DEFAULTS, Manager
from test_catalog import fake_jpeg


def read(path):
    with open(path, "rb") as f:
        return f.read()


class StoreTests(unittest.TestCase):
    def test_persist_source_and_order(self):
        with tempfile.TemporaryDirectory() as d:
            now = [1000.0]
            s = stills.StillStore(d, disk_every=60, clock=lambda: now[0])
            img = fake_jpeg(640, 360)
            self.assertTrue(s.put("door", img, 990.0, source="live"))
            self.assertFalse(s.put("door", img, 980.0, source="ring"))     # older never replaces newer
            self.assertFalse(s.put("door", b"not a jpeg"))
            self.assertFalse(s.put("door", b"\xff\xd8" + b"x" * stills.MAX_BYTES))   # size cap
            m = s.meta("door")
            self.assertEqual((m["at"], m["source"], m["bytes"]), (990.0, "live", len(img)))
            self.assertTrue(m["etag"].startswith('"'))
            self.assertEqual(s.age("door"), 10.0)
            # written at once (first put), the next one only after disk_every
            self.assertTrue(os.path.exists(os.path.join(d, "door.jpg")))
            img2 = fake_jpeg(320, 180)
            now[0] = 1010.0
            s.put("door", img2, 1010.0, source="http")
            self.assertEqual(read(os.path.join(d, "door.jpg")), img)
            s.flush()
            self.assertEqual(read(os.path.join(d, "door.jpg")), img2)
            self.assertFalse([n for n in os.listdir(d) if n.endswith(".tmp")])
            # a restart shows the newest picture with its source at once
            s2 = stills.StillStore(d, clock=lambda: now[0])
            self.assertEqual(s2.get("door"), (img2, 1010.0))
            self.assertEqual(s2.meta("door")["source"], "http")
            with open(os.path.join(d, "index.json")) as f:
                self.assertEqual(json.load(f)["door"]["source"], "http")

    def test_scaled_copies_bounded_and_cached(self):
        calls = []

        def scaler(data, w):
            calls.append(w)
            return fake_jpeg(w, w * 9 // 16)
        s = stills.StillStore(None, scaler=scaler)
        s.put("a", fake_jpeg(1920, 1080), 5.0, source="live")
        data, ts, src, tag, scaled = s.scaled("a", 300)
        self.assertEqual((scaled, src), (320, "live"))           # rounded up to the size list
        s.scaled("a", 310)
        self.assertEqual(calls, [320])                            # cached
        self.assertIsNone(s.scaled("a", 99999)[4])                # bigger than the list: original
        self.assertIsNone(s.scaled("a", "x")[4])
        self.assertIsNone(s.scaled("a", 4000)[4])
        s.put("b", fake_jpeg(200, 100), 5.0)
        self.assertIsNone(s.scaled("b", 320)[4])                  # never scale up
        self.assertNotEqual(s.scaled("a", 320)[3], s.scaled("a")[3])
        s2 = stills.StillStore(None)                              # no scaler (no GStreamer): original
        s2.put("a", fake_jpeg(1920, 1080), 5.0)
        self.assertIsNone(s2.scaled("a", 320)[4])
        self.assertEqual(stills.size_bucket(0), None)
        self.assertEqual(stills.size_bucket(1921), None)


class ScheduleTests(unittest.TestCase):
    def test_interval_backoff_and_fresh_stills(self):
        sc = stills.StillSchedule()
        self.assertFalse(sc.due("a", 0, 0))                       # 0 = off
        self.assertTrue(sc.due("a", 0, 300))
        sc.ok("a", 0, 300)
        self.assertFalse(sc.due("a", 299, 300))
        self.assertTrue(sc.due("a", 300, 300))
        # a fresh still from elsewhere (live video) postpones the fetch
        self.assertFalse(sc.due("a", 300, 300, age=100))
        self.assertFalse(sc.due("a", 499, 300))
        self.assertTrue(sc.due("a", 500, 300, age=None))
        # errors: 60, 120, 240 ... capped at 3600 and never sooner than the interval
        delays = [sc.fail("b", 0, 30) for _ in range(8)]
        self.assertEqual(delays, [60, 120, 240, 480, 960, 1920, 3600, 3600])
        self.assertEqual(sc.fail("c", 0, 900), 900)
        self.assertTrue(sc.due("b", 3600, 30, age=1))             # failing: a fresh still does not hide it
        sc.ok("b", 3600, 30)
        self.assertNotIn("b", sc.fails)


class RulesTests(unittest.TestCase):
    def test_ring_battery_never_woken_by_default(self):
        r = dict(RING_DEFAULTS)
        self.assertEqual(stills.ring_intervals(r, "x", battery=True), {"request": 0.0, "passive": 120.0})
        self.assertEqual(stills.ring_intervals(r, "x", battery=False)["request"], 60.0)
        r = dict(RING_DEFAULTS, battery_snapshot_seconds=1200, passive_snapshot_seconds=0)
        self.assertEqual(stills.ring_intervals(r, "x", battery=True), {"request": 1200.0, "passive": 0.0})
        r = dict(RING_DEFAULTS, cameras={"x": {"snapshot_seconds": 60}})
        self.assertEqual(stills.ring_intervals(r, "x", battery=True)["request"], 600.0)   # floor for batteries
        r = dict(RING_DEFAULTS, cameras={"x": {"snapshot_seconds": 0}})
        self.assertEqual(stills.ring_intervals(r, "x", battery=False)["request"], 0.0)

    def test_rtsp_plan(self):
        cfg = {"live_sample_seconds": 10, "http_seconds": 300}
        cam = {"id": "a", "url": "rtsp://u:p@10.0.0.2:554/h264Preview_01_main", "still_source": "auto",
               "still_seconds": None, "snapshot_url": "reolink"}
        live = stills.rtsp_plan(cam, cfg, True)
        self.assertEqual((live["sample"], live["http"]), (10, 0))          # live: frames, no HTTP
        idle = stills.rtsp_plan(cam, cfg, False)
        self.assertEqual((idle["sample"], idle["http"]), (0, 300))
        self.assertEqual(stills.rtsp_plan(dict(cam, still_seconds=60), cfg, False)["http"], 60)
        self.assertEqual(stills.rtsp_plan(dict(cam, still_source="off"), cfg, True), {"sample": 0, "http": 0, "url": None})
        self.assertEqual(stills.rtsp_plan(dict(cam, still_source="live"), cfg, False)["http"], 0)
        self.assertEqual(stills.rtsp_plan(dict(cam, still_source="http"), cfg, True)["sample"], 0)
        self.assertEqual(stills.rtsp_plan(dict(cam, snapshot_url=""), cfg, False)["http"], 0)

    def test_reolink_url(self):
        cam = {"url": "rtsp://admin:p%40ss%2Fw%23rd@192.168.1.50:554/h264Preview_02_main", "snapshot_url": "reolink"}
        u = urlsplit(stills.snapshot_url_for(cam))
        q = parse_qs(u.query)
        self.assertEqual((u.scheme, u.hostname, u.path), ("http", "192.168.1.50", "/cgi-bin/api.cgi"))
        self.assertEqual((q["cmd"], q["channel"], q["user"], q["password"]),
                         (["Snap"], ["1"], ["admin"], ["p@ss/w#rd"]))       # decoded once, encoded once
        self.assertIsNone(stills.snapshot_url_for({"url": "rtsp://x/y", "snapshot_url": "ftp://x"}))
        self.assertEqual(stills.snapshot_url_for({"snapshot_url": "http://h/s.jpg"}), "http://h/s.jpg")


class FakeCamera(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/ok"):
            if self.headers.get("Authorization") is None:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="cam"')
                self.end_headers()
                return
            body, ctype = fake_jpeg(640, 360), "image/jpeg"
        elif self.path.startswith("/err"):
            body, ctype = b'[{"cmd":"Snap","code":1,"error":{"rspCode":-6}}]', "text/html"
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeCamera)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.base = f"127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def test_fetch_and_errors_never_show_the_password(self):
        data = stills.fetch_http_snapshot(f"http://admin:s%40cret@{self.base}/ok.jpg")
        self.assertEqual(data[:2], b"\xff\xd8")
        for path, want in (("/ok.jpg", "401"), ("/err", "wrong user name"), ("/nope", "404")):
            url = f"http://admin:s%40cret@{self.base}{path}" if path != "/ok.jpg" else f"http://{self.base}{path}"
            with self.assertRaises(ValueError) as cm:
                stills.fetch_http_snapshot(url)
            self.assertIn(want, str(cm.exception))
            self.assertNotIn("cret", str(cm.exception))

    def test_manager_tick_and_test_button(self):
        with tempfile.TemporaryDirectory() as d:
            cams = [{"id": "door", "name": "Door", "url": "rtsp://admin:pw@10.0.0.9/x", "codec": "auto",
                     "max_bitrate": None, "fps": None, "on_demand": True, "idle_stop_seconds": 20,
                     "still_source": "auto", "still_seconds": None, "snapshot_url": f"http://a:b@{self.base}/ok.jpg"}]
            m = Manager({"cameras": cams, "ring": dict(RING_DEFAULTS), "stills": {"live_sample_seconds": 10,
                                                                                  "http_seconds": 300}}, d)
            calls = []

            def fetch(url):
                calls.append(url)
                if len(calls) == 2:
                    raise ValueError("cannot reach the camera (timeout)")
                return fake_jpeg(64, 36)
            m.stills_tick(1000.0, fetch)
            self.assertEqual(m.snapshots.meta("door")["source"], "http")
            m.stills_tick(1100.0, fetch)                    # fresh still: nothing to do
            self.assertEqual(len(calls), 1)
            m.snapshots.put("door", fake_jpeg(64, 36), 1.0)  # (older: ignored)
            m.stills_tick(1300.0, fetch)                    # due again -> fails -> back off
            self.assertEqual(m.still_errors["door"], "cannot reach the camera (timeout)")
            m.stills_tick(1310.0, fetch)
            self.assertEqual(len(calls), 2)
            m.state_fn = lambda cid: "live"                 # live: frames are sampled, no HTTP
            m.stills_tick(99999.0, fetch)
            self.assertEqual(len(calls), 2)
            cam = m.cameras()[0]
            self.assertEqual(cam["still_source"], "http")
            self.assertNotIn("http://", json.dumps(m.cameras()))
            # the admin's Test button (real HTTP to the fake camera)
            res = m.test_snapshot_url("door", "rtsp://admin:pw@10.0.0.9/x", f"http://a:b@{self.base}/ok.jpg")
            self.assertEqual((res["ok"], res["width"], res["height"]), (True, 640, 360))
            res = m.test_snapshot_url(None, "", f"http://{self.base}/ok.jpg")
            self.assertEqual(res["ok"], False)
            self.assertIn("401", res["error"])
            self.assertFalse(m.test_snapshot_url(None, "", "ftp://x")["ok"])

    def test_api_headers_etag_and_size(self):
        m = Manager({"cameras": [], "ring": dict(RING_DEFAULTS)}, None)
        m.snapshots.scaler = lambda data, w: fake_jpeg(w, w // 2)
        api = Api(m, prober=lambda url: {})
        m.on_snapshot("ring_aa", fake_jpeg(1280, 640), 1_700_000_000, source="ring")
        code, h, body = api.handle("GET", "/snapshot/ring_aa")
        h = dict(h)
        self.assertEqual((code, h["X-Still-Source"], h["X-Still-At"], h["X-Still-Scaled"]),
                         (200, "ring", "1700000000.0", "no"))
        self.assertEqual(api.handle("GET", "/snapshot/ring_aa", {"If-None-Match": h["ETag"]})[0], 304)
        code, h2, body = api.handle("GET", "/snapshot/ring_aa?w=300")
        h2 = dict(h2)
        self.assertEqual((code, h2["X-Still-Scaled"]), (200, "320"))
        self.assertNotEqual(h2["ETag"], h["ETag"])
        self.assertEqual(api.handle("POST", "/stills/test", body=b'{"snapshot_url": 5}')[0], 400)


if __name__ == "__main__":
    unittest.main()
