"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)

Diagnostics: error reasons, redaction, Ring SDP answer fix, battery wake
limits, ingest statistics, the log buffer, per-camera Ring options and the
new internal API routes."""

import json
import logging
import unittest

import diag
import logbuffer
from api import Api
from catalog import Entry, Registry
from manager import RingConfigError, parse_ring_config
from streamer import split_credentials


class RedactTests(unittest.TestCase):
    def test_redact(self):
        s = diag.redact_text("rtsp://admin:s3cr%40t@10.0.0.2:554/x token=abc123 password: hunter2 "
                             "wss://x/ws?api_version=4.0&token=eyJhbGci ticket=" + "a" * 48)
        for secret in ("s3cr", "abc123", "hunter2", "eyJhbGci", "a" * 48):
            self.assertNotIn(secret, s)
        self.assertIn("rtsp://***@10.0.0.2:554/x", s)
        self.assertIn("(code 6)", diag.redact_text("Ring closed the session: busy (code 6)"))


class HumanizeTests(unittest.TestCase):
    def test_common_reasons(self):
        h = diag.humanize
        self.assertIn("Wrong username or password", h("error from src: Unauthorized (Unauthorized (401))"))
        self.assertIn("ring-mqtt", h("error from src: Unauthorized", "ring-mqtt"))
        self.assertIn("UDP", h("WebRTC connection to Ring failed (ICE). Outgoing UDP blocked?", "ring"))
        self.assertIn("403", h("live view request failed: RingError: HTTP error with status code 403", "ring"))
        self.assertIn("rate-limiting", h("HTTP error with status code 429", "ring"))
        self.assertIn("battery camera did not wake", h("no video within 46 s (Ring did not deliver video)",
                                                        "ring", battery=True))
        self.assertIn("path not found", h("error from src: Not Found (404)"))
        self.assertIn("refused", h("Could not open resource for reading and writing. (Connection refused)"))
        self.assertIn("Not signed in", h("not signed in to Ring (admin panel > Cameras > Ring)", "ring"))
        self.assertNotIn("hunter2", h("weird rtsp://a:hunter2@h/x thing"))
        self.assertTrue(h("").startswith("Unknown"))

    def test_ice_failure_after_a_working_session_is_not_blamed_on_udp(self):
        from streamer import ring_ice_failure_reason
        first = diag.humanize(ring_ice_failure_reason(False), "ring")
        later = diag.humanize(ring_ice_failure_reason(True), "ring")
        self.assertIn("UDP", first)
        self.assertNotIn("UDP", later)
        self.assertIn("camwall retries", later)


ANSWER_FULL = ("v=0\r\no=- 2 0 IN IP4 1.2.3.4\r\ns=-\r\nt=0 0\r\na=fingerprint:sha-256 AB:CD:EF\r\n"
               "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:0\r\na=rtpmap:111 opus/48000/2\r\na=sendonly\r\n"
               "m=video 9 UDP/TLS/RTP/SAVPF 96 97\r\na=mid:1\r\na=ice-ufrag:SECRETUFRAG\r\n"
               "a=ice-pwd:SECRETPWD\r\na=fingerprint:sha-256 12:34:56\r\n"
               "a=extmap:3 http://www.ietf.org/id/draft-holmer-rmcat-transport-wide-cc-extensions-01\r\n"
               "a=rtpmap:96 H264/90000\r\na=rtcp-fb:96 nack\r\na=rtcp-fb:96 nack pli\r\n"
               "a=rtcp-fb:96 transport-cc\r\na=fmtp:96 packetization-mode=1;profile-level-id=640029\r\n"
               "a=rtpmap:97 rtx/90000\r\na=fmtp:97 apt=96\r\na=sendonly\r\n")


class SdpSummaryTests(unittest.TestCase):
    def test_video_summary(self):
        s = diag.sdp_media_summary(ANSWER_FULL, "video")
        self.assertEqual(s, "video: H264/96, rtx/97; rtcp-fb: nack, nack pli, transport-cc; "
                            "extmap: 3 draft-holmer-rmcat-transport-wide-cc-extensions-01; "
                            "profile-level-id 640029; sendonly")
        for secret in ("SECRET", "12:34", "AB:CD", "fingerprint", "ice-"):
            self.assertNotIn(secret, s)

    def test_degenerate(self):
        self.assertIn("none", diag.sdp_media_summary(ANSWER, "video"))
        self.assertEqual(diag.sdp_media_summary(ANSWER.replace("m=video 9", "m=video 0"), "video"),
                         "video: rejected (port 0)")
        self.assertEqual(diag.sdp_media_summary("v=0\r\n", "video"), "video: no video section")
        self.assertEqual(diag.sdp_media_summary(None), "video: no SDP")


OFFER = ("v=0\r\no=- 1 0 IN IP4 0.0.0.0\r\ns=-\r\nt=0 0\r\n"
         "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:audio0\r\na=recvonly\r\n"
         "m=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:video1\r\na=recvonly\r\n")
ANSWER = ("v=0\r\no=- 2 0 IN IP4 1.2.3.4\r\ns=-\r\nt=0 0\r\n"
          "m=audio 9 UDP/TLS/RTP/SAVPF 111\r\na=mid:audio0\r\na=sendonly\r\n"
          "m=video 9 UDP/TLS/RTP/SAVPF 96\r\na=mid:video1\r\na=sendrecv\r\n")


class SdpTests(unittest.TestCase):
    def test_every_mline_fixed(self):
        out = diag.fix_answer_directions(OFFER, ANSWER)
        self.assertNotIn("a=sendrecv", out)
        self.assertEqual(out.count("a=sendonly"), 2)
        self.assertTrue(out.startswith("v=0\r\no=- 2"))

    def test_untouched_when_fine(self):
        self.assertEqual(diag.fix_answer_directions(OFFER, OFFER.replace("recvonly", "sendonly")),
                         OFFER.replace("recvonly", "sendonly"))
        self.assertEqual(diag.fix_answer_directions(None, "x"), "x")

    def test_candidate_type(self):
        self.assertEqual(diag.candidate_type("candidate:1 1 UDP 2122 192.168.1.2 5000 typ host"), "host")
        self.assertEqual(diag.candidate_type("candidate:2 1 udp 1 1.2.3.4 9 typ srflx raddr 0.0.0.0 rport 0"),
                         "srflx")
        self.assertIsNone(diag.candidate_type(""))


class WakeLimiterTests(unittest.TestCase):
    def test_gap_and_hourly_budget(self):
        t = [0.0]
        w = diag.WakeLimiter(min_gap=30, max_per_hour=600, clock=lambda: t[0])
        self.assertEqual(w.check()[0], 0)
        w.started()
        t[0] = 10
        w.stopped()
        wait, why = w.check()
        self.assertAlmostEqual(wait, 20)
        self.assertIn("minimum gap", why)
        t[0] = 40
        self.assertEqual(w.check()[0], 0)
        w.started()
        t[0] = 640
        w.stopped()
        self.assertGreaterEqual(w.live_seconds(), 600)
        wait, why = w.check()
        self.assertGreater(wait, 0)
        self.assertIn("in the last hour", why)
        t[0] = 4000                      # an hour later the budget is back
        self.assertEqual(w.check()[0], 0)

    def test_unlimited(self):
        w = diag.WakeLimiter(0, 0, clock=lambda: 5.0)
        w.started()
        w.stopped()
        self.assertEqual(w.check()[0], 0)


class FrameStatsTests(unittest.TestCase):
    def test_fps_bitrate_gaps_keyframes(self):
        t, wall = [100.0], [1000.0]
        fs = diag.FrameStats(clock=lambda: t[0], wall=lambda: wall[0])
        for i in range(50):              # 10 fps for 5 s, 5 kB per frame, key frame every 2 s
            t[0] = 100 + i * 0.1
            fs.on_frame()
            fs.on_data(5000, key=(i % 20 == 0))
        t[0] = 108.0                     # then a 3.1 s stall
        fs.on_frame()
        fs.tick(t[0])
        s = fs.snapshot(t[0])
        self.assertAlmostEqual(s["fps_in"], 51 / 8, places=1)
        self.assertGreater(s["kbps_in"], 200)
        self.assertEqual(s["stalls"], 1)
        self.assertGreaterEqual(s["max_gap_ms"], 3000)
        self.assertAlmostEqual(s["keyframe_interval_s"], 2.0, places=1)
        self.assertEqual(len(s["history"]["t"]), 1)


class CredentialTests(unittest.TestCase):
    def test_split_decodes_once(self):
        self.assertEqual(split_credentials("rtsp://admin:p%40ss%2Fw%23rd%25@10.0.0.5:554/h264Preview_01_main"),
                         ("rtsp://10.0.0.5:554/h264Preview_01_main", "admin", "p@ss/w#rd%"))
        self.assertEqual(split_credentials("rtsp://10.0.0.5/x"), ("rtsp://10.0.0.5/x", None, None))
        self.assertEqual(split_credentials("rtsp://us%20er@h/x"), ("rtsp://h/x", "us er", None))


class LogBufferTests(unittest.TestCase):
    def test_redacted_and_filtered(self):
        buf = logbuffer.LogBuffer(size=3)
        lg = logging.getLogger("camwall-test-buffer")
        lg.addHandler(buf)
        lg.setLevel(logging.INFO)
        lg.propagate = False
        lg.info("[cam:door] starting, url rtsp://admin:topsecret@10.0.0.2/x")
        lg.info("[cam:yard] ok")
        lg.warning("ring: password=abc")
        lg.info("[cam:door] receiving video")
        lines = buf.get()
        self.assertEqual(len(lines), 3)
        self.assertNotIn("topsecret", json.dumps(lines))
        self.assertNotIn("abc", lines[1]["msg"])
        self.assertEqual([x["msg"] for x in buf.get("door")], ["[cam:door] receiving video"])


class RingOptionsTests(unittest.TestCase):
    def test_parse_cameras(self):
        r = parse_ring_config({"ring": {"cameras": {"ring_aa": {"name": " Door ", "always_on": True,
                                                                  "source": "mqtt", "snapshot_seconds": 0}},
                                        "fallback_after": 5}})
        self.assertEqual(r["cameras"]["ring_aa"]["name"], "Door")
        self.assertEqual(r["cameras"]["ring_aa"]["source"], "mqtt")
        self.assertEqual(r["fallback_after"], 5)
        self.assertTrue(r["fallback"])
        for bad in ({"cameras": {"bad id": {}}}, {"cameras": {"ring_aa": {"source": "x"}}},
                    {"cameras": {"ring_aa": {"snapshot_seconds": 5}}}, {"cameras": {"ring_aa": {"zz": 1}}},
                    {"fallback_after": 0}, {"wake_min_gap_seconds": -1}, {"cameras": []}):
            with self.assertRaises(RingConfigError, msg=bad):
                parse_ring_config({"ring": bad})

    def test_registry_overrides_and_fallback(self):
        reg = Registry(prefer="mqtt")
        reg.set_source("ring", [Entry(id="ring_aa", name="Front", kind="ring", on_demand=True, battery=True,
                                      device_id="aa")])
        reg.set_source("ring-mqtt", [Entry(id="ring_aa", name="Front door", kind="ring-mqtt", on_demand=True,
                                           url="rtsp://h/aa", device_id="aa"),
                                     Entry(id="ring_bb", name="Yard", kind="ring-mqtt", on_demand=True,
                                           device_id="bb")])
        e = reg.get("ring_aa")
        self.assertEqual((e.kind, e.battery), ("ring-mqtt", True))
        reg.set_overrides({"ring_aa": {"source": "direct", "name": "Porch", "always_on": True}})
        e = reg.get("ring_aa")
        self.assertEqual((e.kind, e.name, e.on_demand), ("ring", "Porch", False))
        reg.set_fallback("ring_aa", "mqtt")
        self.assertEqual(reg.get("ring_aa").kind, "ring-mqtt")
        reg.set_fallback("ring_aa", None)
        self.assertEqual(reg.get("ring_aa").kind, "ring")
        reg.set_policy("mqtt", ["ring_bb"])
        self.assertIsNone(reg.get("ring_bb"))
        disc = {d["id"]: d for d in reg.discovered()}
        self.assertTrue(disc["ring_bb"]["excluded"])
        self.assertEqual(sorted(disc["ring_aa"]["sources"]), ["ring", "ring-mqtt"])
        self.assertEqual(reg.sources_of("ring_bb"), ["ring-mqtt"])


class FakeActions:
    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def f(*a):
            self.calls.append((name, a))
            return {"ok": True, "via": name}
        return f


class FakeBackend:
    def cameras(self):
        return []

    def discovered(self):
        return [{"id": "ring_aa", "name": "Front", "sources": ["ring"], "battery": True, "excluded": False}]

    def ring_device(self, cid, refresh=False):
        return {"info": {"model": "Stick Up Cam"}, "refreshed": refresh}

    def ring_control(self, cid, what, on):
        return {"ok": True, "what": what, "on": on}

    def snapshot_now(self, cid):
        return {"ok": True}


class ApiRouteTests(unittest.TestCase):
    def setUp(self):
        self.actions = FakeActions()
        buf = logbuffer.LogBuffer()
        buf.lines.append({"t": 1, "src": "streamer", "level": "INFO", "msg": "[cam:a] hi"})
        self.api = Api(FakeBackend(), prober=lambda u: {}, actions=self.actions, logs=buf)

    def call(self, method, path, body=b""):
        code, _h, out = self.api.handle(method, path, {}, body)
        return code, json.loads(out)

    def test_routes(self):
        self.assertEqual(self.call("GET", "/ring/discovered")[1]["cameras"][0]["id"], "ring_aa")
        for what, fn in (("retry", "retry"), ("stop", "stop"), ("wake", "wake"), ("test", "test_start")):
            self.assertEqual(self.call("POST", f"/cameras/door/{what}")[1]["via"], fn)
        self.assertEqual(self.call("GET", "/cameras/door/test")[1]["via"], "test_get")
        self.assertEqual(self.call("GET", "/cameras/door/stats")[1]["via"], "stats")
        self.assertEqual(self.call("GET", "/health")[1]["via"], "health")
        self.assertFalse(self.call("GET", "/cameras/door/device")[1]["refreshed"])
        self.assertTrue(self.call("POST", "/cameras/door/device")[1]["refreshed"])
        self.assertEqual(self.call("POST", "/cameras/door/control", b'{"what": "light", "on": true}')[1],
                         {"ok": True, "what": "light", "on": True})
        self.assertEqual(self.call("POST", "/cameras/door/control", b'{"what": "door", "on": true}')[0], 400)
        self.assertEqual(self.call("GET", "/logs?camera=a&n=5")[1]["lines"][0]["msg"], "[cam:a] hi")
        self.assertEqual(self.call("GET", "/logs?camera=../x")[0], 400)
        self.assertIsNone(self.api.handle("GET", "/cameras/bad id/stats"))
        self.assertIsNone(self.api.handle("POST", "/cameras/door/explode"))


if __name__ == "__main__":
    unittest.main()
