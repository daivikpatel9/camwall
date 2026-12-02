"""Error answer shape, the MQTT connection test and static file delivery.

Run with:  python -m unittest discover -s web/tests   (from the camwall folder)
"""
import gzip
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

_TMP = tempfile.TemporaryDirectory()
os.environ["CAMWALL_DATA"] = _TMP.name           # never the real data/ folder
os.environ.setdefault("CAMWALL_QUIET", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import ha_mqtt  # noqa: E402
import server   # noqa: E402


class ErrorShapeTests(unittest.TestCase):
    def test_plain_error_gets_code_message_hint(self):
        out = server.error_shape({"error": "the streaming service is not running (it may be restarting)"}, 502)
        self.assertEqual(out["code"], "streamer_unavailable")
        self.assertTrue(out["message"].startswith("The streaming service"))
        self.assertEqual(out["error"], out["message"])
        self.assertIn("hint", out)

    def test_never_bare_error_or_null(self):
        for bad in (None, "", "error", "null", "undefined", "failed"):
            out = server.error_shape({"error": bad}, 500)
            self.assertNotIn(out["message"].lower(), ("error", "null", "undefined", "none", "failed", ""))
            self.assertEqual(out["code"], "server_error")
        self.assertEqual(server.error_shape({}, 404)["code"], "not_found")

    def test_success_untouched(self):
        ok = {"ok": True, "error": None, "x": 1}
        self.assertIs(server.error_shape(ok, 200), ok)
        self.assertEqual(server.error_shape([1, 2], 200), [1, 2])

    def test_explicit_code_and_hint_kept(self):
        out = server.api_error("nope", code="custom", hint="do this", status=409)
        self.assertEqual((out["code"], out["hint"], out["message"]), ("custom", "do this", "Nope"))
        out = server.api_error("", status=400)
        self.assertEqual(out["message"], "The request failed (HTTP 400).")


class FakeBroker:
    """Answers one MQTT CONNECT with a fixed CONNACK return code (or closes)."""

    def __init__(self, rc=0, close=False, junk=False):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.port = self.sock.getsockname()[1]
        self.rc, self.close, self.junk = rc, close, junk
        self.packet = b""
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        c, _ = self.sock.accept()
        c.settimeout(3)
        try:
            self.packet = c.recv(4096)
            if self.junk:
                c.sendall(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            elif not self.close:
                c.sendall(bytes([0x20, 2, 0, self.rc]))
                c.recv(16)
        except OSError:
            pass
        finally:
            c.close()
            self.sock.close()


class MqttTestTests(unittest.TestCase):
    def test_ok_sends_credentials(self):
        b = FakeBroker(0)
        r = ha_mqtt.test_connection("127.0.0.1", b.port, "ha", "s3cr#t", timeout=3)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["code"], "ok")
        self.assertIn(b"s3cr#t", b.packet)               # sent to the broker...
        self.assertNotIn("s3cr#t", str(r))               # ...never echoed back
        self.assertEqual(b.packet[0], 0x10)

    def test_wrong_password(self):
        b = FakeBroker(4)
        r = ha_mqtt.test_connection("127.0.0.1", b.port, "ha", "x", timeout=3)
        self.assertEqual((r["ok"], r["code"], r["stage"]), (False, "auth_failed", "auth"))
        self.assertTrue(r["message"] and r["hint"])

    def test_closed_and_not_mqtt(self):
        self.assertEqual(ha_mqtt.test_connection("127.0.0.1", FakeBroker(close=True).port, timeout=3)["code"], "closed")
        self.assertEqual(ha_mqtt.test_connection("127.0.0.1", FakeBroker(junk=True).port, timeout=3)["code"], "not_mqtt")

    def test_refused_and_input(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.assertEqual(ha_mqtt.test_connection("127.0.0.1", port, timeout=6)["code"], "refused")
        self.assertEqual(ha_mqtt.test_connection("", 1883)["code"], "host_missing")
        self.assertEqual(ha_mqtt.test_connection("x", "abc")["code"], "bad_port")
        self.assertEqual(ha_mqtt.test_connection("x", 70000)["code"], "bad_port")
        self.assertEqual(ha_mqtt.test_connection("no-such-host.invalid", 1883)["code"], "dns")

    def test_server_uses_saved_password_only_for_same_host_and_user(self):
        server.SETTINGS.update({"mqtt": {"enabled": False, "host": "127.0.0.1", "port": 1883,
                                         "username": "ha", "password": "saved-pw"}})
        b = FakeBroker(0)
        r = server.mqtt_test({"host": "127.0.0.1", "port": b.port, "username": "ha", "password": "***"})
        self.assertTrue(r["ok"], r)
        self.assertIn(b"saved-pw", b.packet)
        b = FakeBroker(0)
        server.mqtt_test({"host": "127.0.0.1", "port": b.port, "username": "other", "password": ""})
        self.assertNotIn(b"saved-pw", b.packet)
        self.assertEqual(server.mqtt_test({"host": "", "port": 1})["stage"], "input")


class StaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if server.AUTH is None:
            server.AUTH = server.auth_mod.Auth(server.DATA, log=lambda *a: None)
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_gzip_etag_304(self):
        st, h, body = self.get("/static/style.css", {"Accept-Encoding": "gzip"})
        self.assertEqual(st, 200)
        self.assertEqual(h.get("Content-Encoding"), "gzip")
        self.assertIn(b"body.admin", gzip.decompress(body))
        etag = h["ETag"]
        self.assertEqual(h["Cache-Control"], "no-cache")
        st, h2, body = self.get("/static/style.css", {"If-None-Match": etag})
        self.assertEqual((st, body), (304, b""))
        st, h3, body = self.get("/static/style.css")
        self.assertIsNone(h3.get("Content-Encoding"))
        self.assertIn(b"body.admin", body)

    def test_versioned_assets_cached_for_good(self):
        st, h, page = self.get("/login")
        self.assertEqual(st, 200)
        self.assertRegex(page.decode(), r'href="/static/style\.css\?v=[0-9a-f]{10}"')
        self.assertEqual(h["Cache-Control"], "no-cache")
        st, h, _ = self.get("/static/style.css?v=abc")
        self.assertIn("immutable", h["Cache-Control"])

    def test_error_answers_are_shaped(self):
        st, h, body = self.get("/static/nope.css")
        self.assertEqual(st, 404)
        self.assertIn(b'"code": "not_found"', body)


if __name__ == "__main__":
    unittest.main()
