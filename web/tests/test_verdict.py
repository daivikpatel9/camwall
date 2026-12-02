"""python -m unittest discover -s web/tests   (from the camwall folder)"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from verdict import diagnose  # noqa: E402


def server(cpu=20.0, gpu=10.0, mem=40.0, hardware=True, sessions=2, procs=None):
    return {"system": {"host": {"cpu_pct": cpu, "mem_pct": mem, "mem_used_mb": 4000, "mem_total_mb": 10000},
                       "processes": procs or [{"name": "streamer", "pid": 42, "cpu_pct": 30.0}],
                       "gpu": {"available": True, "busy_pct": gpu, "video_pct": gpu}},
            "encoder": {"element": "vah264lpenc" if hardware else "x264enc", "mode": "va" if hardware else "software",
                        "hardware": hardware, "sessions": sessions}}


def cam(name="Back yard", **kw):
    c = {"name": name, "state": "live", "kind": "rtsp", "fps_in": 15.0, "fps_nominal": 15.0, "max_gap_ms": 120,
         "stalls": 0, "rtp": {"lost": 0, "jitter_ms": 3}, "keyframe_interval_s": 2.0, "decode_errors": 0,
         "queue_drops": 0, "failures": 0, "viewers": []}
    c.update(kw)
    return c


def by_side(vs, side):
    return [v for v in vs if v["side"] == side]


class VerdictTests(unittest.TestCase):
    def test_all_ok(self):
        vs = diagnose(server(), {"back": cam()}, [])
        self.assertEqual(len(vs), 1)
        self.assertEqual(vs[0]["side"], "ok")
        self.assertEqual(vs[0]["camera"], "back")
        self.assertIn("OK", vs[0]["text"])

    def test_camera_slow_with_gaps(self):
        vs = diagnose(server(), {"back": cam(fps_in=6.0, max_gap_ms=2100, stalls=4)}, [])
        v = by_side(vs, "camera")[0]
        self.assertEqual(v["severity"], "bad")
        self.assertIn("Camera is the problem: Back yard delivers 6.0 fps with 2.1 s gaps", v["text"])
        self.assertTrue(any("15.0" in e for e in v["evidence"]))

    def test_camera_error(self):
        vs = diagnose(server(), {"door": cam("Door", state="error", error="wrong username or password", retry_in=8,
                                             failures=4)}, [])
        v = vs[0]
        self.assertEqual((v["side"], v["severity"]), ("camera", "bad"))
        self.assertIn("wrong username or password", v["text"])

    def test_server_cpu_with_software_encoder(self):
        vs = diagnose(server(cpu=96, hardware=False, sessions=5), {"back": cam(fps_in=6.0)}, [])
        texts = [v["text"] for v in by_side(vs, "server")]
        self.assertTrue(any("Server is the limit: CPU 96 %" in t and "software" in t for t in texts))
        # a slow camera while the server is overloaded is not blamed on the camera
        self.assertEqual(by_side(vs, "camera"), [])

    def test_gpu_and_encoder_behind(self):
        c = cam(viewers=[{"peer": "p1", "encode_fps": 8.0, "encoder": "vah264lpenc", "hardware": True}])
        vs = diagnose(server(gpu=97), {"back": c}, [])
        self.assertTrue(any("GPU 97 %" in v["text"] for v in vs))
        self.assertTrue(any("falls behind" in v["text"] for v in vs))

    def test_network_loss_to_screen(self):
        c = cam(viewers=[{"peer": "p1", "cap_kbps": 2000, "estimated_kbps": 400}])
        scr = [{"peer": "p1", "device": "Kitchen tablet", "visible": True,
                "tiles": [{"cam": "back", "lost_pct": 8.0, "kbps": 400, "rtt_ms": 40, "decoded": 500, "dropped": 2}]}]
        vs = diagnose(server(), {"back": c}, scr)
        v = by_side(vs, "network")[0]
        self.assertEqual(v["severity"], "bad")
        self.assertIn("Network to Kitchen tablet: 8.0 % packet loss", v["text"])
        self.assertTrue(any("400 kbps" in e for e in v["evidence"]))

    def test_screen_drops_frames(self):
        scr = [{"peer": "p1", "device": "Old tablet", "visible": True, "cores": 2, "mem_gb": 1, "long_frames": 40,
                "max_frame_gap_ms": 300,
                "tiles": [{"cam": "back", "lost_pct": 0, "decoded": 700, "dropped": 300, "decoder": "libvpx"}]}]
        vs = diagnose(server(), {"back": cam()}, scr)
        v = by_side(vs, "screen")[0]
        self.assertEqual(v["severity"], "bad")
        self.assertIn("The screen itself (Old tablet): frames arrive but 30 % of frames dropped", v["text"])
        self.assertTrue(any("weak device" in e for e in v["evidence"]))

    def test_hidden_page(self):
        vs = diagnose(server(), {}, [{"peer": "p9", "visible": False, "tiles": []}])
        self.assertEqual(vs[0]["severity"], "ok")
        self.assertIn("hidden", vs[0]["text"])

    def test_tolerates_garbage(self):
        vs = diagnose(None, {"x": None, "y": {"state": "live"}, "z": {"state": "idle", "on_demand": True}},
                      [None, {"tiles": [None, {"cam": "y"}]}])
        self.assertEqual({v["camera"] for v in vs if v["side"] == "ok"}, {"y", "z"})
        vs = diagnose({}, {}, None)
        self.assertEqual(vs, [])

    def test_rtp_loss_and_keyframes(self):
        vs = diagnose(server(), {"back": cam(rtp={"lost": 50, "received": 1000, "jitter_ms": 30},
                                             keyframe_interval_s=20)}, [])
        self.assertTrue(any(v["side"] == "network" and "loses packets" in v["text"] for v in vs))
        self.assertTrue(any("key frames only every 20 s" in v["text"] for v in vs))


if __name__ == "__main__":
    unittest.main()
