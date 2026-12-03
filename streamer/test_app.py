"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)

The App glue (camera set from the registry, on-demand start/stop, restarts)
with GLib/Gst replaced by tiny fakes and pipelines by stand-ins. The
GStreamer pipeline code itself is not exercised here."""

import types
import unittest
from unittest import mock

import streamer
from catalog import Entry
from test_api import BASE_TOML, CAM, load


class FakeGLib:
    def __init__(self):
        self.timers = {}
        self.idle = []
        self.n = 0

    def timeout_add_seconds(self, s, fn, *a):
        self.n += 1
        self.timers[self.n] = (s, fn, a)
        return self.n

    def timeout_add(self, ms, fn, *a):
        return self.timeout_add_seconds(ms / 1000.0, fn, *a)

    def source_remove(self, i):
        self.timers.pop(i, None)

    def idle_add(self, fn, *a):
        self.idle.append((fn, a))
        return 0


class FakePipeline:
    def __init__(self):
        self.state = "PLAYING"

    def get_bus(self):
        return types.SimpleNamespace(remove_signal_watch=lambda: None)

    def set_state(self, s):
        self.state = s


class AppTests(unittest.TestCase):
    def setUp(self):
        self.glib = FakeGLib()
        self.now = [1000.0]
        self.started = []
        patches = [mock.patch.object(streamer, "GLib", self.glib),
                   mock.patch.object(streamer, "Gst", types.SimpleNamespace(State=types.SimpleNamespace(NULL="NULL"))),
                   mock.patch.object(streamer.time, "monotonic", lambda: self.now[0]),
                   mock.patch.object(streamer.Camera, "start", lambda cam: self.fake_start(cam))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = load(BASE_TOML + CAM + "[ring]\nmqtt = true\nidle_stop_seconds = 20\n")
        self.app = streamer.App(cfg, self.tmp.name)
        self.app.loop = object()

    def fake_start(self, cam):
        cam.restart_timer = None
        cam.gen += 1
        cam.pipeline = FakePipeline()
        cam.started_at = self.now[0]
        cam.last_buffer = 0.0
        self.started.append(cam.id)

    def ring(self, name="Front Door", url="rtsp://192.168.1.10:8554/aa_live"):
        return Entry(id="ring_aa", name=name, kind="ring-mqtt", on_demand=True, url=url, idle_stop=20.0,
                     device_id="aa")

    def states(self):
        return {c["id"]: c["state"] for c in self.app.manager.cameras()}

    def test_sync_and_on_demand_cycle(self):
        app = self.app
        app.sync_cameras()
        self.assertEqual(self.started, ["driveway"])                 # rtsp: always on
        app.manager.registry.set_source("ring-mqtt", [self.ring()])
        self.assertEqual(len(self.glib.idle), 1)                     # marshalled to the main loop
        app.sync_cameras()
        self.assertEqual(self.started, ["driveway"])                 # Ring: waits for a viewer
        self.assertEqual(self.states(), {"driveway": "starting", "ring_aa": "idle"})

        app.hints.set("peer1", {"ring_aa": {"w": 640, "h": 360, "fit": "letterbox"}})
        app._demand()
        self.assertEqual(self.started, ["driveway", "ring_aa"])
        cam = app.by_id["ring_aa"]
        cam.last_buffer = cam.healthy_since = self.now[0] + 5
        self.assertEqual(self.states()["ring_aa"], "live")

        # a viewer connects, then the page closes
        app.hints.consumer_added("peer1")
        cam.consumers["peer1"] = streamer.Consumer("peer1")
        cam.consumers["peer1"].sessions = 1
        self.now[0] += 30
        app._demand()
        del cam.consumers["peer1"]
        app.hints.consumer_removed("peer1")
        self.now[0] += 10
        app._demand()
        self.assertIsNotNone(cam.pipeline)                           # grace period
        self.now[0] += 21
        app._demand()
        self.assertIsNone(cam.pipeline)
        self.assertEqual(self.states()["ring_aa"], "idle")

        # renamed in Ring: same camera object, new name; removed: stopped
        app.manager.registry.set_source("ring-mqtt", [self.ring(name="Porch")])
        app.sync_cameras()
        self.assertIs(app.by_id["ring_aa"], cam)
        self.assertEqual(cam.cfg["name"], "Porch")
        app.manager.registry.set_source("ring-mqtt", [])
        app.sync_cameras()
        self.assertNotIn("ring_aa", app.by_id)

    def test_session_limit_restart_is_quick_and_not_a_failure(self):
        app = self.app
        app.manager.registry.set_source("ring-mqtt", [self.ring()])
        app.sync_cameras()
        app.hints.set("peer1", {"ring_aa": {"w": 640, "h": 360, "fit": "letterbox"}})
        app._demand()
        cam = app.by_id["ring_aa"]
        cam.last_buffer = cam.healthy_since = self.now[0]
        self.now[0] += 600
        cam.last_buffer = self.now[0] - 11                           # frames stopped (Ring's limit)
        cam.watchdog(self.now[0])
        self.assertIsNone(cam.pipeline)
        self.assertEqual(cam.failures, 0)
        (delay, fn, _a), = [t for t in self.glib.timers.values()]
        self.assertEqual(delay, 1)
        fn()
        self.assertIsNotNone(cam.pipeline)

    def direct_cam(self):
        app = self.app
        app.manager.registry.set_source("ring", [Entry(id="ring_bb", name="Front", kind="ring", on_demand=True,
                                                       idle_stop=20.0, device_id="bb")])
        app.sync_cameras()
        app.hints.set("peer1", {"ring_bb": {"w": 640, "h": 360, "fit": "letterbox"}})
        app._demand()
        cam = app.by_id["ring_bb"]
        self.assertIsNotNone(cam.pipeline)
        cam.rtp_in = cam._rtp_seen = 0
        cam.last_rtp = cam._kf_asked = 0.0
        cam.last_buffer = cam.healthy_since = self.now[0]
        return cam

    def tick(self, cam, seconds, rtp=True):
        """Advance in 2 s watchdog ticks; RTP packets arrive on each when rtp."""
        for _ in range(int(seconds // 2)):
            self.now[0] += 2
            if rtp:
                cam.rtp_in += 50
            cam.watchdog(self.now[0])

    def test_ring_weak_stream_waits_longer_while_rtp_arrives(self):
        cam = self.direct_cam()
        asked = []
        cam._rtc_request_keyframe = lambda gen: asked.append(gen)
        self.tick(cam, 4)
        cam.last_buffer = self.now[0]                                # last picture
        with self.assertLogs("camwall", "INFO") as cm:
            self.tick(cam, 24)                                       # 24 s without a picture, packets flowing
        self.assertIsNotNone(cam.pipeline)                           # not torn down (stall = 10 s)
        self.assertTrue(asked)
        self.assertTrue(any("video packets still arrive" in m for m in cm.output))
        self.tick(cam, 8)                                            # beyond 3 x stall
        self.assertIsNone(cam.pipeline)
        self.assertIn("although video packets kept arriving", cam.state)

    def test_ring_dead_stream_restarts_at_stall(self):
        cam = self.direct_cam()
        cam._rtc_request_keyframe = lambda gen: None
        self.tick(cam, 4)
        cam.last_buffer = self.now[0]
        self.tick(cam, 12, rtp=False)                                # nothing arrives at all
        self.assertIsNone(cam.pipeline)
        self.assertIn("no frames for", cam.state)

    def test_rtsp_stall_unchanged(self):
        self.app.sync_cameras()
        cam = self.app.by_id["driveway"]
        cam.last_buffer = cam.healthy_since = self.now[0]
        cam.rtp_in = 999                                             # ignored for RTSP cameras
        self.now[0] += 11
        cam.watchdog(self.now[0])
        self.assertIsNone(cam.pipeline)
        self.assertIn("stalled: no frames for 11 s", cam.state)

    def test_ice_failure_blames_udp_only_before_first_connection(self):
        self.assertFalse(self.app.ring_connected_once)
        self.assertIn("UDP", streamer.ring_ice_failure_reason(False))
        self.assertNotIn("UDP", streamer.ring_ice_failure_reason(True))
        cam = self.direct_cam()
        cam._rtc_connected(cam.gen)
        self.assertTrue(self.app.ring_connected_once)
        cam._rtc_ice_failed(cam.gen)
        self.assertIn("did not complete the connection", cam.error)

    def test_failure_backoff_and_stop_when_unwanted(self):
        app = self.app
        app.manager.registry.set_source("ring-mqtt", [self.ring()])
        app.sync_cameras()
        app.hints.set("peer1", {"ring_aa": {"w": 1, "h": 1}})
        app._demand()
        cam = app.by_id["ring_aa"]
        self.now[0] += 50
        cam.watchdog(self.now[0])                                    # no video within 45 s
        self.assertEqual(cam.failures, 1)
        self.assertEqual(self.states()["ring_aa"], "error")
        app.hints._hints.clear()                                     # page gone
        self.now[0] += 1
        app._demand()
        self.now[0] += 21
        app._demand()
        self.assertEqual(self.glib.timers, {})                       # retry cancelled
        self.assertEqual(self.states()["ring_aa"], "idle")


class ReloadTests(unittest.TestCase):
    """Settings reload: diffing cameras, Ring toggles, encoder -> restart_required,
    invalid files, and the internal endpoints."""

    def setUp(self):
        import json
        import os
        import tempfile
        from api import Api
        import settings
        self.json, self.os = json, os
        self.glib = FakeGLib()
        self.now = [1000.0]
        self.started = []
        for p in [mock.patch.object(streamer, "GLib", self.glib),
                  mock.patch.object(streamer, "Gst", types.SimpleNamespace(State=types.SimpleNamespace(NULL="NULL"))),
                  mock.patch.object(streamer.time, "monotonic", lambda: self.now[0]),
                  mock.patch.object(streamer.Camera, "start", lambda cam: self.fake_start(cam))]:
            p.start()
            self.addCleanup(p.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "settings.json")
        self.settings = {"version": 1, "cameras": [
            {"id": "a", "name": "A", "url": "rtsp://u:SECRETPW@10.0.0.1/a"},
            {"id": "b", "name": "B", "url": "rtsp://u:SECRETPW@10.0.0.2/b"}]}
        self.write()
        cfg = load(BASE_TOML)
        fallback = {k: v for k, v in cfg.items() if k not in ("server", "config_errors")}
        self.source = settings.SettingsSource(self.path, fallback)
        cfg = streamer.with_parts(cfg, self.source.check(force=True))
        self.app = streamer.App(cfg, self.tmp.name, self.source)
        self.app.loop = object()
        self.api = Api(self.app.manager, control=self.app.control, prober=lambda url: {
            "ok": False, "codec": None, "width": None, "height": None, "fps": None, "error": "refused", "x": url})
        self.app.sync_cameras()

    def fake_start(self, cam):
        cam.restart_timer = None
        cam.gen += 1
        cam.pipeline = FakePipeline()
        self.started.append(cam.id)

    def write(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            self.json.dump(self.settings, f)
        self.os.replace(tmp, self.path)
        st = self.os.stat(self.path)
        self.os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))

    def run_idle(self):
        while self.glib.idle:
            fn, a = self.glib.idle.pop(0)
            fn(*a)

    def call(self, method, path, body=b""):
        import json
        code, hdrs, out = self.api.handle(method, path, {}, body)
        return code, json.loads(out)

    def test_diff_add_edit_remove(self):
        self.assertEqual(self.started, ["a", "b"])
        pa, pb = self.app.by_id["a"].pipeline, self.app.by_id["b"].pipeline
        # rename a, change b's URL, add c
        self.settings["cameras"][0]["name"] = "Front"
        self.settings["cameras"][1]["url"] = "rtsp://u:SECRETPW@10.0.0.2/b2"
        self.settings["cameras"].append({"id": "c", "url": "rtsp://10.0.0.3/c", "on_demand": True})
        self.write()
        with self.assertLogs("camwall", "INFO") as cm:
            self.assertEqual(self.call("POST", "/reload"), (200, {"ok": True}))
            self.run_idle()
        self.assertNotIn("SECRETPW", "\n".join(cm.output))
        self.assertIs(self.app.by_id["a"].pipeline, pa)               # renamed only: did not blink
        self.assertEqual(self.app.by_id["a"].cfg["name"], "Front")
        self.assertIsNot(self.app.by_id["b"].pipeline, pb)            # new URL: restarted
        self.assertEqual(pb.state, "NULL")
        self.assertIn("c", self.app.by_id)                            # on-demand: added, not started
        self.assertEqual(self.started, ["a", "b", "b"])
        names = {c["id"]: c["name"] for c in self.app.manager.cameras()}
        self.assertEqual(names, {"a": "Front", "b": "B", "c": "c"})
        # remove a; b untouched
        pb2 = self.app.by_id["b"].pipeline
        del self.settings["cameras"][0]
        self.write()
        self.app._poll_settings()
        self.run_idle()
        self.assertNotIn("a", self.app.by_id)
        self.assertEqual(pa.state, "NULL")
        self.assertIs(self.app.by_id["b"].pipeline, pb2)

    def test_invalid_keeps_cameras_and_reports(self):
        self.settings["cameras"][0]["url"] = "http://SECRETPW@x"
        self.write()
        self.call("POST", "/reload")
        self.run_idle()
        self.assertEqual(sorted(self.app.by_id), ["a", "b"])
        code, st = self.call("GET", "/settings/status")
        self.assertEqual(st["errors"], [{"path": "cameras[0].url", "message": "must start with rtsp:// (or rtsps://)"}])
        self.assertFalse(st["restart_required"])
        self.assertIsInstance(st["applied_version_mtime"], float)
        self.assertNotIn("SECRETPW", self.json.dumps(st))

    def test_encoder_change_needs_restart_and_ring_toggle(self):
        boot = dict(self.app.cfg["encoder"])
        self.settings["encoder"] = {"bits_per_pixel": 0.12}
        self.settings["ring"] = {"mqtt": True}
        self.write()
        with mock.patch("ringmqtt.RingMqttSource.start", lambda s: None):
            self.call("POST", "/reload")
            self.run_idle()
            self.assertTrue(self.call("GET", "/settings/status")[1]["restart_required"])
            self.assertEqual(self.app.cfg["encoder"], boot)            # running encoder unchanged
            st = self.call("GET", "/ring/status")[1]
            self.assertFalse(st["mqtt"]["enabled"])                    # MQTT off -> inactive, reported
            self.assertIn("turned off", st["mqtt"]["error"])
            self.settings["mqtt"] = {"enabled": True, "host": "10.0.0.9", "password": "SECRETPW"}
            self.write()
            self.app.manager.started = True
            self.call("POST", "/reload")
            self.run_idle()
            self.assertIsNotNone(self.app.manager.mqtt)
            st = self.call("GET", "/ring/status")[1]
            self.assertTrue(st["mqtt"]["enabled"])
            self.assertNotIn("SECRETPW", self.json.dumps(st))

    def test_probe_and_restart_endpoints(self):
        code, res = self.call("POST", "/probe", b'{"url": "rtsp://u:p@10.0.0.1/x"}')
        self.assertEqual((code, set(res)), (200, {"ok", "codec", "width", "height", "fps", "error"}))
        self.assertEqual(self.call("POST", "/probe", b"{}")[0], 400)
        self.assertEqual(self.call("POST", "/restart"), (200, {"ok": True}))
        (delay, fn, a), = [t for t in self.glib.timers.values() if t[1].__name__ == "_exit_for_restart"]
        self.app.loop = types.SimpleNamespace(quit=lambda: None)
        fn(*a)
        self.assertEqual(self.app.exit_code, streamer.EXIT_RESTART)


if __name__ == "__main__":
    unittest.main()
