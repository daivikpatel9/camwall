"""python -m unittest discover -s web/tests   (from the camwall folder)"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import screenstats  # noqa: E402
from screenstats import ScreenStats, clean_report  # noqa: E402


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def tile(cam="front", **kw):
    t = {"cam": cam, "w": 1280, "h": 720, "fps": 15, "kbps": 900, "lost": 3, "lost_pct": 0.5,
         "jitter_ms": 4.2, "jb_delay_ms": 80, "dropped": 1, "decoded": 450, "freezes": 0, "freeze_s": 0,
         "nack": 2, "pli": 1, "decoder": "ExternalDecoder", "rtt_ms": 12, "cand": "host"}
    t.update(kw)
    return t


class CleanTests(unittest.TestCase):
    def test_bad_input(self):
        for bad in (None, [], "x", {}, {"peer": ""}, {"peer": "x" * 200}, {"peer": "p", "tiles": {}}):
            with self.assertRaises(ValueError):
                clean_report(bad)

    def test_clamps_and_filters(self):
        r = clean_report({"peer": "p1", "ua": "U" * 500, "visible": False, "mem_gb": float("inf"), "cores": -3,
                          "long_frames": "7", "tiles": [
                              tile(fps=99999, kbps=True, lost_pct=150, cand="evil", decoder=5),
                              tile(cam="bad id!"), tile(cam="front"), "junk",
                          ] + [tile(cam=f"c{i}") for i in range(50)]})
        self.assertEqual(len(r["ua"]), 300)
        self.assertFalse(r["visible"])
        self.assertIsNone(r["mem_gb"])
        self.assertEqual(r["cores"], 0)
        self.assertIsNone(r["long_frames"])
        t = r["tiles"][0]
        self.assertEqual(t["fps"], 1000)
        self.assertIsNone(t["kbps"])
        self.assertEqual(t["lost_pct"], 100)
        self.assertIsNone(t["cand"])
        self.assertIsNone(t["decoder"])
        cams = [x["cam"] for x in r["tiles"]]
        self.assertEqual(cams.count("front"), 1)
        self.assertNotIn("bad id!", cams)
        self.assertLessEqual(len(r["tiles"]), screenstats.MAX_TILES)


class StoreTests(unittest.TestCase):
    def test_history_and_expiry(self):
        clk = Clock()
        s = ScreenStats(clock=clk)
        for i in range(5):
            s.report({"peer": "p1", "display": "kitchen", "tiles": [tile(fps=10 + i)]}, ip="10.0.0.5")
            clk.t += 5
        snap = s.snapshot()
        self.assertEqual(len(snap), 1)
        self.assertEqual(snap[0]["display"], "kitchen")
        self.assertEqual(snap[0]["ip"], "10.0.0.5")
        self.assertEqual(snap[0]["tiles"][0]["history"]["fps"], [10, 11, 12, 13, 14])
        clk.t += screenstats.STALE + 1
        self.assertEqual(s.snapshot(), [])

    def test_history_cap(self):
        clk = Clock()
        s = ScreenStats(clock=clk)
        for i in range(screenstats.HISTORY_POINTS + 20):
            s.report({"peer": "p", "tiles": [tile()]})
            clk.t += 1
        h = s.snapshot()[0]["tiles"][0]["history"]
        self.assertEqual(len(h["t"]), screenstats.HISTORY_POINTS)

    def test_max_screens(self):
        clk = Clock()
        s = ScreenStats(clock=clk)
        for i in range(screenstats.MAX_SCREENS + 5):
            s.report({"peer": f"p{i}", "tiles": []})
            clk.t += 0.1
        peers = {x["peer"] for x in s.snapshot()}
        self.assertEqual(len(peers), screenstats.MAX_SCREENS)
        self.assertNotIn("p0", peers)
        self.assertIn(f"p{screenstats.MAX_SCREENS + 4}", peers)


if __name__ == "__main__":
    unittest.main()
