"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)

Contracts between the web service and the streamer, tested on both real
implementations: every settings.json the web service accepts (web/settings.py
validate()) must be applied by the streamer (settings.normalize() without
fatal errors), and size hints the wall pages post must not be rejected
wholesale (streamer.parse_hint)."""

import importlib.util
import json
import os
import unittest

import settings
from streamer import parse_hint

WEB_SETTINGS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web", "settings.py")


def load_web_settings():
    spec = importlib.util.spec_from_file_location("camwall_web_settings", WEB_SETTINGS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CAM = {"id": "driveway", "name": "Driveway", "url": "rtsp://admin:pw@192.168.1.21:554/main", "codec": "auto",
       "max_bitrate": None, "fps": None, "on_demand": False, "idle_stop_seconds": None}


@unittest.skipUnless(os.path.exists(WEB_SETTINGS), "web/settings.py not present")
class WebWrittenSettingsAreApplied(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.web = load_web_settings()

    def setUp(self):
        self.accepted = 0

    def roundtrip(self, **sections):
        s = json.loads(json.dumps(self.web.DEFAULTS))
        for k, v in sections.items():
            if isinstance(v, dict):
                s[k].update(v)
            else:
                s[k] = v
        data, errs = self.web.validate(s)
        if errs:
            return None, None      # the web service refuses it itself: nothing to apply
        self.accepted += 1
        on_disk = json.loads(json.dumps(data))          # what the web service writes
        parts, errors = settings.normalize(on_disk)
        self.assertEqual(settings.fatal(errors), [], f"streamer rejects a file the web service wrote: {errors}")
        return parts, errors

    def test_most_cases_reach_the_streamer(self):
        self.roundtrip()
        self.roundtrip(encoder={"min_bitrate": 500_000, "start_bitrate": 500_000, "max_bitrate": 500_000})
        self.assertEqual(self.accepted, 2)

    def test_defaults(self):
        parts, errors = self.roundtrip()
        self.assertEqual(errors, [])
        self.assertEqual(parts["encoder"]["element"], "vah264lpenc")

    def test_camera_boundaries(self):
        cams = [dict(CAM, id="a" * 40, name="n" * 60, fps=60, max_bitrate=100_000_000, idle_stop_seconds=3600,
                     on_demand=True, codec="h265"),
                dict(CAM, id="b", fps=1, max_bitrate=50_000, idle_stop_seconds=0),
                dict(CAM, id="c", url="RTSP://user:p@host/x"),           # the web accepts upper-case schemes
                dict(CAM, id="d", url="rtsps://[fe80::1]:322/x")]
        parts, _ = self.roundtrip(cameras=cams)
        self.assertEqual(len(parts["cameras"]), 4)
        self.assertTrue(parts["cameras"][2]["url"].startswith("rtsp://user:p@host"))

    def test_bitrates_equal(self):
        # the Settings page allows min = start = max
        parts, _ = self.roundtrip(encoder={"min_bitrate": 500_000, "start_bitrate": 500_000,
                                           "max_bitrate": 500_000})
        self.assertEqual(parts["encoder"]["start_bitrate"], 500_000)

    def test_encoder_boundaries(self):
        for enc in ({"bits_per_pixel": 0.01, "min_height": 90, "min_fps": 1},
                    {"bits_per_pixel": 0.5, "min_height": 2160, "min_fps": 60, "mode": "software"},
                    {"min_bitrate": 10_000, "start_bitrate": 50_000, "max_bitrate": 200_000_000},
                    {"element": "x264enc tune=zerolatency"}):            # free text on the Settings page
            self.roundtrip(encoder=enc)

    def test_ring_free_text_and_ranges(self):
        for ring in ({"rtsp_host": "192.168.1.10:8554"}, {"rtsp_host": "rtsp://ha.local:8554/x"},
                     {"rtsp_host": "user@ha.local"}, {"rtsp_host": "ha.local", "rtsp_port": 1},
                     {"snapshot_seconds": 1}, {"battery_snapshot_seconds": 30},
                     {"snapshot_seconds": 86400, "battery_snapshot_seconds": 86400, "idle_stop_seconds": 3600},
                     {"mqtt": True, "direct": True, "prefer": "direct", "exclude": ["Chime", "x" * 100]}):
            self.roundtrip(ring=ring)

    def test_ring_options(self):
        cams = {"ring_aabb": {"name": "Porch", "always_on": True, "source": "mqtt", "snapshot_seconds": 0,
                              "wake_min_gap_seconds": 3600, "max_live_seconds_per_hour": 0},
                "ring_cc": {"name": "", "always_on": False, "source": "auto", "snapshot_seconds": 86400,
                            "wake_min_gap_seconds": None, "max_live_seconds_per_hour": None}}
        for ring in ({"cameras": cams}, {"fallback": False, "fallback_after": 20},
                     {"fallback_after": 1, "wake_min_gap_seconds": 0, "battery_max_live_seconds_per_hour": 3600},
                     {"stun_server": "stun://stun.l.google.com:19302"}, {"stun_server": ""}):
            parts, _ = self.roundtrip(ring=ring)
            self.assertIsNotNone(parts, ring)
        parts, _ = self.roundtrip(ring={"cameras": cams})
        self.assertEqual(parts["ring"]["cameras"]["ring_aabb"]["source"], "mqtt")
        self.assertIs(parts["ring"]["webrtc_feedback"], True)                 # default on
        parts, _ = self.roundtrip(ring={"webrtc_feedback": False})
        self.assertIs(parts["ring"]["webrtc_feedback"], False)
        for bad in ({"cameras": {"ring_x": {"snapshot_seconds": 5}}}, {"cameras": {"bad id": {}}},
                    {"fallback_after": 0}, {"stun_server": "stun.l.google.com"}, {"webrtc_feedback": "yes"}):
            data, errs = self.web.validate(dict(self.web.DEFAULTS, ring=dict(self.web.DEFAULTS["ring"], **bad)))
            self.assertTrue(errs, bad)

    def test_stills(self):
        base = {"id": "door", "name": "Door", "url": "rtsp://admin:p%40ss@10.0.0.2:554/h264Preview_01_main"}
        goods = [dict(base, still_source=src, still_seconds=secs, snapshot_url=url)
                 for src, secs, url in (("auto", None, ""), ("http", 10, "reolink"), ("off", 0, ""),
                                        ("live", 86400, "http://u:p%40w@10.0.0.2/cgi-bin/api.cgi?cmd=Snap"),
                                        ("auto", None, "https://cam.local/snap.jpg"))]
        for cam in goods:
            parts, _ = self.roundtrip(cameras=[cam])
            self.assertIsNotNone(parts, cam)
            got = parts["cameras"][0]
            self.assertEqual((got["still_source"], got["still_seconds"], got["snapshot_url"]),
                             (cam["still_source"], cam["still_seconds"], cam["snapshot_url"]))
        for st in ({"live_sample_seconds": 2, "http_seconds": 10}, {"live_sample_seconds": 0, "http_seconds": 0}):
            parts, _ = self.roundtrip(stills=st)
            self.assertEqual(parts["stills"], st)
        parts, _ = self.roundtrip(ring={"passive_snapshot_seconds": 60})
        self.assertEqual(parts["ring"]["passive_snapshot_seconds"], 60)
        for bad in ({"still_source": "x"}, {"still_seconds": 5}, {"snapshot_url": "ftp://x"}):
            _, errs = self.web.validate(dict(self.web.DEFAULTS, cameras=[dict(base, **bad)]))
            self.assertTrue(errs, bad)
            _, serrs = settings.normalize({"version": 1, "cameras": [dict(base, **bad)]})
            self.assertTrue(settings.fatal(serrs), bad)
        for bad in ({"live_sample_seconds": 1}, {"http_seconds": 5}, {"nope": 1}):
            _, errs = self.web.validate(dict(self.web.DEFAULTS, stills=bad))
            self.assertTrue(errs, bad)
            _, serrs = settings.normalize({"version": 1, "stills": bad})
            self.assertTrue(settings.fatal(serrs), bad)

    def test_mqtt(self):
        self.roundtrip(mqtt={"enabled": True, "host": "ha.local", "port": 65535, "username": "u", "password": "p"})


class Adjustments(unittest.TestCase):
    def norm(self, **ring):
        parts, errors = settings.normalize({"version": 1, "ring": ring})
        return parts["ring"], errors

    def test_rtsp_host_forms(self):
        r, e = self.norm(rtsp_host="192.168.1.10:8554")
        self.assertEqual((r["rtsp_host"], r["rtsp_port"]), ("192.168.1.10", 8554))
        self.assertEqual([x["level"] for x in e], ["warning"])
        r, _ = self.norm(rtsp_host="rtsp://user:pw@ha.local:9000/cam", rtsp_port=8554)
        self.assertEqual((r["rtsp_host"], r["rtsp_port"]), ("ha.local", 8554))     # explicit port wins
        r, e = self.norm(rtsp_host="ha.local")
        self.assertEqual((r["rtsp_host"], e), ("ha.local", []))
        r, e = self.norm(rtsp_host="fe80::1")                                      # bare IPv6 stays
        self.assertEqual((r["rtsp_host"], e), ("fe80::1", []))
        self.assertNotIn("pw", json.dumps(self.norm(rtsp_host="rtsp://user:pw@h/x")[1]))

    def test_snapshot_minimums(self):
        r, e = self.norm(snapshot_seconds=10, battery_snapshot_seconds=60)
        self.assertEqual((r["snapshot_seconds"], r["battery_snapshot_seconds"]), (30.0, 600.0))
        self.assertEqual(settings.fatal(e), [])
        r, e = self.norm(snapshot_seconds=0)
        self.assertEqual((r["snapshot_seconds"], e), (0.0, []))

    def test_scheme_lowercased(self):
        parts, errors = settings.normalize({"cameras": [dict(CAM, url="RTSPS://h/x")]})
        self.assertEqual((parts["cameras"][0]["url"], errors), ("rtsps://h/x", []))

    def test_bad_element_falls_back(self):
        parts, errors = settings.normalize({"encoder": {"mode": "software", "element": "x264enc ! bad"}})
        self.assertEqual(parts["encoder"]["element"], "x264enc")
        self.assertEqual(settings.fatal(errors), [])

    def test_source_applies_file_with_warnings_only(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "settings.json")
            with open(p, "w") as f:
                json.dump({"version": 1, "ring": {"snapshot_seconds": 5}}, f)
            src = settings.SettingsSource(p, settings.defaults())
            parts = src.check(force=True)
            self.assertIsNotNone(parts)
            self.assertEqual(parts["ring"]["snapshot_seconds"], 30.0)
            self.assertEqual(src.status()["errors"][0]["level"], "warning")


class HintStoreEmpty(unittest.TestCase):
    def test_empty_hint_wants_nothing_and_expires_after_grace(self):
        import demand
        from streamer import HintStore
        hs = HintStore(ttl=900, grace=60)
        hs.set("busy", {"cam1": {"w": 640, "h": 360, "fit": "letterbox"}})
        hs.set("idle", {})
        strong, weak = demand.hinted(hs.peer_views(), hs._hints["idle"]["t"], 330, {})
        self.assertEqual((strong, weak), (set(), {"cam1"}))          # the empty hint adds nothing
        hs.consumer_added("idle")                                     # even with a viewer session
        strong, _ = demand.hinted(hs.peer_views(), hs._hints["idle"]["t"], 330, {})
        self.assertEqual(strong, set())
        for h in hs._hints.values():                                  # 2 minutes later
            h["t"] -= 120
        self.assertEqual(hs.expire(), ["idle"])
        self.assertEqual(set(hs.snapshot()), {"busy"})


class BomTolerance(unittest.TestCase):
    """A file saved with a UTF-8 byte-order mark (Windows Notepad) must read fine."""
    BOM = b"\xef\xbb\xbf"

    def test_config_settings_and_json_with_bom(self):
        import tempfile
        from catalog import read_json
        from streamer import check_settings_file, load_config
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config.toml")
            with open(cfg, "wb") as f:
                f.write(self.BOM + b'[admin]\nusername = "a"\n[server]\nweb_port = 8081\n')
            self.assertEqual(load_config(cfg)["server"]["web_port"], 8081)
            sj = os.path.join(d, "settings.json")
            with open(sj, "wb") as f:
                f.write(self.BOM + json.dumps({"version": 1, "cameras": [CAM]}).encode())
            self.assertEqual(check_settings_file(sj), 0)
            src = settings.SettingsSource(sj, settings.defaults())
            self.assertEqual(src.check(force=True)["cameras"][0]["id"], "driveway")
            self.assertEqual(read_json(sj)["version"], 1)        # Ring token / cache files use read_json

    def test_entrypoint_reads_bom_config(self):
        import tempfile
        ep = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "entrypoint.py")
        spec = importlib.util.spec_from_file_location("camwall_entrypoint", ep)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "config.toml")
            with open(cfg, "wb") as f:
                f.write(self.BOM + b"[server]\nsignalling_port = 9443\n")
            self.assertEqual(mod.read_config(cfg)["server"]["signalling_port"], 9443)


class Hints(unittest.TestCase):
    def test_zero_sized_tile_is_skipped_not_fatal(self):
        peer, tiles = parse_hint(json.dumps({"peer": "p1", "tiles": {
            "a": {"w": 0, "h": 200, "fit": "cut"}, "b": {"w": 640, "h": 360, "fit": "letterbox"},
            "c": {"w": 99999, "h": 20000, "fit": "nonsense"}}}).encode())
        self.assertEqual(peer, "p1")
        self.assertEqual(set(tiles), {"b", "c"})
        self.assertEqual(tiles["c"], {"w": 16384.0, "h": 16384.0, "fit": "letterbox"})

    def test_bad_types_still_rejected(self):
        for body in ({"peer": "", "tiles": {}}, {"peer": "p", "tiles": {"a": {"w": "1", "h": 2}}},
                     {"peer": "p", "tiles": {"bad id!": {"w": 1, "h": 2}}}, {"peer": "p", "tiles": []}):
            with self.assertRaises(ValueError):
                parse_hint(json.dumps(body).encode())

    def test_player_payload_shape(self):
        # web/static/player.js sendHint(): {peer: peerId, tiles: {camId: {w, h, fit}}}; empty on stopAll()
        self.assertEqual(parse_hint(b'{"peer": "x", "tiles": {}}'), ("x", {}))


if __name__ == "__main__":
    unittest.main()
