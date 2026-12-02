"""Camera URLs with special characters in the password, and the Ring options.

Run with:  python -m unittest discover -s web/tests   (from the camwall folder)
"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import settings as S  # noqa: E402

SPECIAL = ["p@ss", "a:b", "x/y", "h#sh", "q?u", "50%off", "a&b", "with space", "%40lit", "ü-ñ"]


def decoded_password(url):
    return unquote(urlsplit(url).password or "")


class UrlTests(unittest.TestCase):
    def test_raw_specials_are_encoded_once(self):
        for pw in SPECIAL:
            url = S.normalize_url(f"rtsp://admin:{pw}@192.168.1.50:554/h264Preview_01_main")
            parts = S.split_url(url)
            self.assertIsNotNone(parts, url)
            self.assertEqual(parts[3:], ("192.168.1.50", "554", "/h264Preview_01_main"))
            if pw == "%40lit":          # valid escape: already encoded, means "@lit"
                self.assertEqual(decoded_password(url), "@lit")
            else:
                self.assertEqual(decoded_password(url), pw, url)
            self.assertEqual(S.normalize_url(url), url, "normalising twice must not encode twice")

    def test_encoded_url_unchanged(self):
        u = "rtsp://admin:p%40ss%2Fw%23rd@10.0.0.2:554/x"
        self.assertEqual(S.normalize_url(u), u)
        self.assertEqual(S.stored_password(u), "p%40ss%2Fw%23rd")
        self.assertEqual(S.with_password("rtsp://admin:***@10.0.0.2:554/x", S.stored_password(u)), u)
        self.assertEqual(S.mask_url(u), "rtsp://admin:***@10.0.0.2:554/x")

    def test_store_roundtrip_keeps_password_once_encoded(self):
        with tempfile.TemporaryDirectory() as d:
            st = S.Store(Path(d) / "settings.json", log=lambda m: None)
            st.load({})
            cam = {"id": "door", "name": "Door", "url": "rtsp://admin:p@ss/w#rd@10.0.0.2:554/h264Preview_01_main"}
            data, errs = st.update({"cameras": [cam]})
            self.assertEqual(errs, [])
            stored = data["cameras"][0]["url"]
            self.assertEqual(decoded_password(stored), "p@ss/w#rd")
            red = S.redact(data)
            self.assertNotIn("p%40ss", str(red))
            self.assertTrue(red["cameras"][0]["has_password"])
            # the admin edits the name and sends the masked URL back
            back = dict(red["cameras"][0], name="Front door")
            data, errs = st.update({"cameras": [back]})
            self.assertEqual(errs, [])
            self.assertEqual(data["cameras"][0]["url"], stored)
            # ... and a second save changes nothing
            data, _ = st.update({"cameras": [dict(S.redact(data)["cameras"][0])]})
            self.assertEqual(data["cameras"][0]["url"], stored)


class RingOptionTests(unittest.TestCase):
    def test_defaults_and_cameras(self):
        out, errs = S.validate({"ring": {"cameras": {"ring_aa": {"name": " Porch ", "always_on": True,
                                                                  "source": "mqtt"}}}})
        self.assertEqual(errs, [])
        self.assertEqual(out["ring"]["cameras"]["ring_aa"]["name"], "Porch")
        self.assertTrue(out["ring"]["fallback"])
        self.assertEqual(out["ring"]["fallback_after"], 3)

    def test_errors_have_field_paths(self):
        _, errs = S.validate({"ring": {"cameras": {"ring_aa": {"source": "x", "snapshot_seconds": 5,
                                                                "max_live_seconds_per_hour": 99999}},
                                       "stun_server": "stun.example.com", "fallback_after": 0}})
        paths = {e["path"] for e in errs}
        self.assertTrue({"ring.cameras.ring_aa.source", "ring.cameras.ring_aa.snapshot_seconds",
                         "ring.cameras.ring_aa.max_live_seconds_per_hour", "ring.stun_server",
                         "ring.fallback_after"} <= paths, paths)


class StillOptionTests(unittest.TestCase):
    def test_snapshot_url_secrets_masked_and_kept(self):
        with tempfile.TemporaryDirectory() as d:
            st = S.Store(Path(d) / "settings.json", log=lambda m: None)
            st.load({})
            cam = {"id": "door", "name": "Door", "url": "rtsp://admin:pw@10.0.0.2:554/x",
                   "snapshot_url": "http://admin:p@ss/w@10.0.0.2/snap.jpg?x=1", "still_source": "auto",
                   "still_seconds": 60}
            data, errs = st.update({"cameras": [cam]})
            self.assertEqual(errs, [])
            stored = data["cameras"][0]["snapshot_url"]
            self.assertEqual(stored, "http://admin:p%40ss%2Fw@10.0.0.2/snap.jpg?x=1")
            red = S.redact(data)["cameras"][0]
            self.assertEqual(red["snapshot_url"], "http://admin:***@10.0.0.2/snap.jpg?x=1")
            data, errs = st.update({"cameras": [dict(red, name="Front")]})
            self.assertEqual(errs, [])
            self.assertEqual(data["cameras"][0]["snapshot_url"], stored)
            # Reolink-style query passwords are masked too
            q = "http://10.0.0.2/cgi-bin/api.cgi?cmd=Snap&channel=0&user=admin&password=s3cret"
            data, _ = st.update({"cameras": [dict(cam, snapshot_url=q)]})
            red = S.redact(data)["cameras"][0]
            self.assertNotIn("s3cret", str(S.redact(data)))
            data, _ = st.update({"cameras": [red]})
            self.assertEqual(data["cameras"][0]["snapshot_url"], q)
            data, errs = st.update({"stills": {"live_sample_seconds": 30}})
            self.assertEqual(errs, [])
            self.assertEqual(data["stills"], {"live_sample_seconds": 30, "http_seconds": 300})

    def test_defaults_and_errors(self):
        out, errs = S.validate({"cameras": [{"id": "a", "url": "rtsp://h/x"}]})
        self.assertEqual(errs, [])
        c = out["cameras"][0]
        self.assertEqual((c["still_source"], c["still_seconds"], c["snapshot_url"]), ("auto", None, ""))
        self.assertEqual(out["stills"], {"live_sample_seconds": 10, "http_seconds": 300})
        self.assertEqual(out["ring"]["passive_snapshot_seconds"], 120)
        _, errs = S.validate({"cameras": [{"id": "a", "url": "rtsp://h/x", "still_source": "q", "still_seconds": 3,
                                           "snapshot_url": "javascript:alert(1)"}],
                              "stills": {"live_sample_seconds": 1}, "ring": {"passive_snapshot_seconds": 30}})
        self.assertEqual({e["path"] for e in errs}, {"cameras[0].still_source", "cameras[0].still_seconds",
                                                    "cameras[0].snapshot_url", "stills.live_sample_seconds",
                                                    "ring.passive_snapshot_seconds"})


if __name__ == "__main__":
    unittest.main()
