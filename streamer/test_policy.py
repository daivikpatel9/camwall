"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)"""

import unittest
from fractions import Fraction

from policy import Levels, StepGovernor, cap_for_size, needed_size

BPP = 0.08
SOURCES = [
    (2560, 1440, Fraction(25)),
    (1920, 1080, Fraction(15)),
    (1280, 720, Fraction(30)),
]
BITRATES = list(range(150_000, 8_000_001, 25_000))


class CurveTests(unittest.TestCase):
    def test_monotonic_never_above_source_even(self):
        for w, h, fps in SOURCES:
            lv = Levels(w, h, fps, BPP)
            prev = None
            for b in BITRATES:
                L = lv.for_bitrate(b)
                self.assertLessEqual(L.width, w)
                self.assertLessEqual(L.height, h)
                self.assertEqual(L.width % 2, 0)
                self.assertEqual(L.height % 2, 0)
                self.assertLessEqual(L.fps, fps)
                if prev is not None:
                    # more bitrate never gives fewer pixels or frames
                    self.assertGreaterEqual(L.width * L.height, prev.width * prev.height)
                    self.assertGreaterEqual(L.fps, prev.fps)
                prev = L

    def test_thresholds_strictly_decreasing(self):
        for w, h, fps in SOURCES:
            lv = Levels(w, h, fps, BPP)
            thr = [l.threshold for l in lv.levels]
            self.assertEqual(thr, sorted(thr, reverse=True))
            self.assertEqual(len(set(thr)), len(thr))

    def test_aspect_preserved(self):
        for w, h, fps in SOURCES:
            for L in Levels(w, h, fps, BPP).levels:
                self.assertAlmostEqual(L.width / L.height, w / h, delta=0.03)

    def test_sane_values(self):
        lv = Levels(2560, 1440, Fraction(25), BPP)
        self.assertEqual((lv.for_bitrate(8_000_000).width, lv.for_bitrate(8_000_000).height), (2560, 1440))
        mid = lv.for_bitrate(1_000_000)
        self.assertTrue(400 <= mid.height <= 600, mid)
        self.assertLessEqual(lv.for_bitrate(150_000).height, 200)
        self.assertEqual(lv.for_bitrate(150_000).fps, 25)
        low = lv.for_bitrate(60_000)
        self.assertEqual(low.height, 180)
        self.assertLess(low.fps, 25)
        self.assertGreaterEqual(float(low.fps), 5)
        lv = Levels(1920, 1080, Fraction(15), BPP)
        self.assertEqual(lv.for_bitrate(2_500_000).height, 1080)
        lv = Levels(1280, 720, Fraction(30), BPP)
        self.assertEqual(lv.for_bitrate(2_300_000).height, 720)
        self.assertLess(lv.for_bitrate(1_000_000).height, 720)
        self.assertEqual(lv.for_bitrate(400_000).fps, 30)  # still above floor

    def test_floor_only_then_framerate(self):
        lv = Levels(1280, 720, Fraction(30), BPP)
        for L in lv.levels:
            if L.resampled:
                self.assertEqual(L.height, 180)

    def test_unknown_fps_no_framerate_levels(self):
        lv = Levels(1920, 1080, None, BPP)
        self.assertFalse(any(L.resampled for L in lv.levels))
        self.assertEqual(lv.for_bitrate(1).height, 180)

    def test_small_source(self):
        lv = Levels(320, 180, Fraction(10), BPP)
        self.assertEqual(lv[0].height, 180)
        self.assertTrue(all(L.height == 180 for L in lv.levels))


class HintTests(unittest.TestCase):
    def test_needed_size(self):
        # letterbox a 16:9 source into a 4:3 tile -> width bound
        self.assertEqual(needed_size(800, 600, "letterbox", 1920, 1080), (800, 450))
        # cut -> height bound
        self.assertEqual(needed_size(800, 600, "cut", 1920, 1080), (1067, 600))
        self.assertEqual(needed_size(800, 600, "stretch", 1920, 1080), (1067, 600))
        # never above the source
        self.assertEqual(needed_size(4000, 3000, "cut", 1280, 720), (1280, 720))

    def test_hint_cap_resolution_lands_near_tile(self):
        for w, h, fps in SOURCES:
            lv = Levels(w, h, fps, BPP)
            for tw, th in [(640, 360), (480, 270), (960, 540), (1280, 720), (400, 300), (3840, 2160)]:
                for fit in ("letterbox", "cut"):
                    nw, nh = needed_size(tw, th, fit, w, h)
                    cap = cap_for_size(nw, nh, float(fps), BPP, 100_000, 50_000_000)
                    L = lv.for_bitrate(cap)
                    self.assertLessEqual(L.height, nh + 1, (w, h, tw, th, fit))
                    if nh >= 180:
                        # within one ~8 % step below the needed height
                        self.assertGreaterEqual(L.height, nh * 0.9 - 2, (w, h, tw, th, fit, L))

    def test_cap_clamped(self):
        self.assertEqual(cap_for_size(2560, 1440, 25, BPP, 150_000, 6_000_000), 6_000_000)
        self.assertEqual(cap_for_size(10, 10, 5, BPP, 150_000, 6_000_000), 150_000)


class GovernorTests(unittest.TestCase):
    def setUp(self):
        self.lv = Levels(1920, 1080, Fraction(25), BPP)

    def test_down_immediately_up_after_hold(self):
        g = StepGovernor(self.lv, up_margin=0.15, up_hold=4.0)
        i0, _ = g.update(5_000_000, 0.0)
        self.assertEqual(i0, 0)
        i1, b1 = g.update(1_000_000, 1.0)
        self.assertGreater(i1, 0)
        self.assertEqual(self.lv.index_for_bitrate(b1), i1)
        # bitrate recovers: no climb before the hold time
        i2, b2 = g.update(5_000_000, 2.0)
        self.assertEqual(i2, i1)
        self.assertEqual(self.lv.index_for_bitrate(b2), i2)
        i3, _ = g.update(5_000_000, 5.0)
        self.assertEqual(i3, i1)
        i4, b4 = g.update(5_000_000, 6.5)
        self.assertEqual(i4, 0)
        self.assertEqual(b4, 5_000_000)

    def test_no_flapping_around_threshold(self):
        g = StepGovernor(self.lv)
        thr = self.lv[3].threshold
        seen = set()
        t = 0.0
        for k in range(200):
            b = thr + (5000 if k % 2 else -5000)
            idx, out = g.update(b, t)
            self.assertEqual(self.lv.index_for_bitrate(out), idx)
            seen.add(idx)
            t += 0.1
        self.assertLessEqual(len(seen), 2)
        # after the first drop it must stay put
        g2 = StepGovernor(self.lv)
        g2.update(thr - 5000, 0.0)
        idxs = {g2.update(thr + (5000 if k % 2 else -5000), 0.1 * k)[0] for k in range(1, 200)}
        self.assertEqual(len(idxs), 1)

    def test_cap_change_moves_immediately(self):
        g = StepGovernor(self.lv)
        g.update(500_000, 0.0, cap=500_000)
        idx, _ = g.update(4_000_000, 0.1, cap=4_000_000)
        self.assertEqual(idx, self.lv.index_for_bitrate(4_000_000))


if __name__ == "__main__":
    unittest.main()
