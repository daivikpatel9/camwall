"""Profile setting for the per-tile live indicator (live_indicator / live_corner).

Run with:  python -m unittest discover -s web/tests   (from the camwall folder)
"""
import os
import sys
import tempfile
import unittest

_TMP = tempfile.TemporaryDirectory()
os.environ["CAMWALL_DATA"] = _TMP.name           # never the real data/ folder
os.environ.setdefault("CAMWALL_QUIET", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import server  # noqa: E402


class LiveIndicatorSettingTests(unittest.TestCase):
    def test_new_profiles_default_to_dot_and_text(self):
        lay = server.new_layout()
        self.assertEqual((lay["live_indicator"], lay["live_corner"]), ("text", "bottom-right"))
        self.assertIsNone(server.live_indicator_error(lay))

    def test_old_profiles_without_the_keys_are_valid(self):
        old = {"width": 1280, "height": 800, "tiles": [{"id": "t1", "camera": "door", "x": 0, "y": 0, "w": 640, "h": 360}]}
        self.assertIsNone(server.live_indicator_error(old))

    def test_every_allowed_value(self):
        for mode in ("off", "dot", "text"):
            for corner in ("top-left", "top-right", "bottom-left", "bottom-right"):
                lay = {"tiles": [{"live_indicator": mode}, {"live_indicator": ""}, {}],
                       "live_indicator": mode, "live_corner": corner}
                self.assertIsNone(server.live_indicator_error(lay), (mode, corner))

    def test_bad_values_are_refused(self):
        for lay in ({"tiles": [], "live_indicator": "blink"},
                    {"tiles": [], "live_indicator": True},
                    {"tiles": [], "live_indicator": ""},
                    {"tiles": [], "live_corner": "middle"},
                    {"tiles": [], "live_corner": 3},
                    {"tiles": [{"live_indicator": "on"}]},
                    {"tiles": [{"live_indicator": 1}]}):
            self.assertIsInstance(server.live_indicator_error(lay), str, lay)


if __name__ == "__main__":
    unittest.main()
