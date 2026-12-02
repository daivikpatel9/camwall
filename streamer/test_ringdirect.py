"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)

A fake of the ring_doorbell API surface ringdirect.py uses (names and
signatures as in ring_doorbell 0.9.14)."""

import asyncio
import json
import logging
import os
import stat
import sys
import tempfile
import threading
import time
import types
import unittest
from dataclasses import dataclass

from manager import RING_DEFAULTS
from ringdirect import RingDirect, TokenStore
from test_catalog import fake_jpeg

PASSWORD = "hunter2-secret"
CODE = "123456"


@dataclass
class Msg:   # ring_doorbell.webrtcstream.RingWebRtcMessage
    answer: str = None
    candidate: str = None
    sdp_m_line_index: int = None
    error_code: str = None
    error_message: str = None
    session_id: str = None


class World:
    def __init__(self):
        self.twofa = True
        self.refresh_ok = True
        self.network_ok = True
        self.devices = []
        self.tokens_issued = 0
        self.closed = []
        self.candidates = []
        self.offers = []


def make_lib(world):
    lib = types.SimpleNamespace()

    class AuthenticationError(Exception):
        pass

    class Requires2FAError(AuthenticationError):   # subclass, to check the except order
        pass

    class Auth:
        def __init__(self, user_agent, token=None, token_updater=None, hardware_id=None):
            self.token, self.updater, self.hardware_id = token, token_updater, hardware_id

        async def async_fetch_token(self, username, password, otp_code=None):
            if not world.network_ok:
                raise OSError("network down")
            if username != "me@example.com" or password != PASSWORD:
                raise AuthenticationError("invalid_grant")
            if world.twofa and otp_code is None:
                raise Requires2FAError()
            if world.twofa and otp_code != CODE:
                raise AuthenticationError("bad code")
            world.tokens_issued += 1
            self.token = {"access_token": "A", "refresh_token": f"R{world.tokens_issued}", "expires_in": 3600}
            self.updater(self.token)
            return self.token

        async def async_close(self):
            pass

    class Ring:
        def __init__(self, auth):
            self.auth = auth

        async def async_update_data(self):
            if not world.network_ok:
                raise OSError("network down")
            if not world.refresh_ok:
                raise AuthenticationError("refresh failed")
            self.auth.token = dict(self.auth.token, refresh_token="R-refreshed")
            self.auth.updater(self.auth.token)

        async def async_update_devices(self):
            await self.async_update_data()

        def devices(self):
            return types.SimpleNamespace(video_devices=list(world.devices))

    lib.Auth, lib.Ring = Auth, Ring
    lib.AuthenticationError, lib.Requires2FAError = AuthenticationError, Requires2FAError
    return lib


class Dev:
    def __init__(self, world, name, device_id, battery=False):
        self.world, self.name, self.device_id, self._battery = world, name, device_id, battery
        self.battery_life = 80 if battery else None
        self.snapshots = 0

    def has_capability(self, c):
        return c == "battery" and self._battery

    async def async_get_snapshot(self, retries=3, delay=1, filename=None):
        self.snapshots += 1
        return fake_jpeg(640, 360)

    async def generate_async_webrtc_stream(self, sdp_offer, session_id, on_message_callback, *, keep_alive_timeout=300):
        assert keep_alive_timeout is None
        self.world.offers.append((self.device_id, session_id, sdp_offer))
        loop = asyncio.get_running_loop()
        loop.call_later(0.01, on_message_callback, Msg(answer="v=0 answer"))
        loop.call_later(0.02, on_message_callback, Msg(candidate="candidate:1 1 UDP 1 1.2.3.4 5 typ host", sdp_m_line_index=1))

    async def on_webrtc_candidate(self, session_id, candidate, multi_line_index):
        self.world.candidates.append((session_id, candidate, multi_line_index))

    async def close_webrtc_stream(self, session_id):
        self.world.closed.append(session_id)


def wait_for(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


class DirectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.world = World()
        self.world.devices = [Dev(self.world, "Front Door", "AABBCCDDEEFF"),
                              Dev(self.world, "Garden", "112233445566", battery=True)]
        self.entries, self.snaps = [], []
        self.store = TokenStore(os.path.join(self.d, "ring_token.json"))
        self.rd = None

    def tearDown(self):
        if self.rd:
            self.rd.stop()
            self.rd.thread.join(2)
        self.tmp.cleanup()

    def make(self, **cfg):
        self.rd = RingDirect(dict(RING_DEFAULTS, **cfg), self.store, self.entries.append,
                             lambda *a: self.snaps.append(a), snapshot_age=lambda cid: None,
                             cache_path=os.path.join(self.d, "ring_direct_cache.json"),
                             lib=make_lib(self.world))
        self.rd.start()
        # no background ticks: the tests drive refreshes and snapshots themselves
        # (the initial connect with a saved token still runs)
        self.rd._stopping = True
        return self.rd

    def token_file(self):
        with open(os.path.join(self.d, "ring_token.json")) as f:
            return json.load(f)

    def test_login_with_2fa_saves_token_privately(self):
        rd = self.make()
        with self.assertLogs("camwall", logging.DEBUG) as logs:
            self.assertEqual(rd.login("me@example.com", PASSWORD), {"needs_2fa": True})
            st = rd.status()
            self.assertTrue(st["needs_2fa"])
            self.assertFalse(st["logged_in"])
            self.assertEqual(rd.submit_2fa("000000"), {"error": "Ring did not accept the verification code"})
            self.assertTrue(rd.status()["needs_2fa"])            # may try the code again
            self.assertEqual(rd.submit_2fa(CODE), {"ok": True})
        st = rd.status()
        self.assertEqual(st, {"enabled": True, "logged_in": True, "needs_2fa": False, "error": None, "cameras": 2})
        tok = self.token_file()
        self.assertEqual(tok["token"]["refresh_token"], "R-refreshed")
        self.assertTrue(tok["hardware_id"])
        if sys.platform != "win32":
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.d, "ring_token.json")).st_mode), 0o600)
        text = "\n".join(logs.output) + json.dumps(st)
        for secret in (PASSWORD, "R1", "R-refreshed"):
            self.assertNotIn(secret, text)
        self.assertIsNone(rd._pending)                           # password forgotten
        ids = sorted(e.id for e in self.entries[-1])
        self.assertEqual(ids, ["ring_112233445566", "ring_aabbccddeeff"])
        garden = [e for e in self.entries[-1] if e.name == "Garden"][0]
        self.assertTrue(garden.battery)
        self.assertEqual(garden.kind, "ring")

    def test_wrong_password_and_network(self):
        rd = self.make()
        self.assertEqual(rd.login("me@example.com", "nope"),
                         {"error": "Ring did not accept the e-mail address or password"})
        self.world.network_ok = False
        self.assertIn("could not reach Ring", rd.login("me@example.com", PASSWORD)["error"])
        self.assertIn("no sign-in is waiting", rd.submit_2fa(CODE)["error"])
        self.assertFalse(os.path.exists(os.path.join(self.d, "ring_token.json")) and
                         "token" in self.token_file())

    def test_saved_token_then_revoked(self):
        self.store.save_token({"refresh_token": "old"})
        rd = self.make()
        self.assertTrue(wait_for(lambda: rd.status()["logged_in"] and self.entries and len(self.entries[-1]) == 2))
        rd.stop()
        rd.thread.join(2)
        # Ring revoked the client: no crash, a clear error, cameras stay listed (as error)
        self.world.refresh_ok = False
        rd2 = self.rd = RingDirect(dict(RING_DEFAULTS), self.store, self.entries.append, lambda *a: None,
                                   cache_path=os.path.join(self.d, "ring_direct_cache.json"),
                                   lib=make_lib(self.world))
        rd2.start()
        self.assertTrue(wait_for(lambda: rd2.status()["error"]))
        st = rd2.status()
        self.assertFalse(st["logged_in"])
        self.assertIn("sign in again", st["error"])
        self.assertEqual(st["cameras"], 2)
        self.assertIsNotNone(rd2.is_ready("ring_aabbccddeeff"))

    def test_logout(self):
        rd = self.make()
        self.world.twofa = False
        self.assertEqual(rd.login("me@example.com", PASSWORD), {"ok": True})
        hw = self.token_file()["hardware_id"]
        self.assertEqual(rd.logout(), {"ok": True})
        self.assertNotIn("token", self.token_file())
        self.assertEqual(self.token_file()["hardware_id"], hw)   # same "authorized device" next time
        self.assertEqual(self.entries[-1], [])
        self.assertEqual(rd.status()["cameras"], 0)

    def test_webrtc_session(self):
        rd = self.make()
        self.world.twofa = False
        rd.login("me@example.com", PASSWORD)
        got = []
        sid = rd.webrtc_start("ring_aabbccddeeff", "v=0 offer", lambda k, d: got.append((k, d)))
        rd.webrtc_candidate(sid, "candidate:local", 0)
        self.assertTrue(wait_for(lambda: len(got) >= 2 and self.world.candidates))
        self.assertEqual(got[0], ("answer", "v=0 answer"))
        self.assertEqual(got[1][0], "candidate")
        self.assertEqual(got[1][1][1], 1)
        self.assertEqual(self.world.offers[0][1:], (sid, "v=0 offer"))
        self.assertEqual(self.world.candidates[0], (sid, "candidate:local", 0))
        self.assertEqual(rd._live, {"ring_aabbccddeeff": 1})
        rd.webrtc_close("ring_aabbccddeeff", sid)
        self.assertTrue(wait_for(lambda: self.world.closed == [sid]))
        self.assertEqual(rd._live, {})
        with self.assertRaises(RuntimeError):
            rd.webrtc_start("ring_unknown", "v=0", lambda k, d: None)

    def test_snapshots_wired_interval_battery_once_skip_live(self):
        rd = self.make(snapshot_seconds=60, battery_snapshot_seconds=0)
        self.world.twofa = False
        rd.login("me@example.com", PASSWORD)
        front, garden = self.world.devices

        def tick(now):
            asyncio.run_coroutine_threadsafe(rd._snapshots(now), rd.loop).result(5)
        for t in range(0, 300, 5):     # 5 minutes of 5 s ticks
            tick(10_000 + t)
        self.assertEqual(garden.snapshots, 1)        # battery: once, no interval
        self.assertEqual(front.snapshots, 5)         # wired: every 60 s
        rd._live["ring_aabbccddeeff"] = 1
        for t in range(300, 600, 5):
            tick(10_000 + t)
        self.assertEqual(front.snapshots, 5)         # not while a live view is open
        self.assertEqual(self.snaps[0][0], "ring_aabbccddeeff")


class TokenStoreTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as d:
            s = TokenStore(os.path.join(d, "t.json"))
            self.assertIsNone(s.token())
            hw = s.hardware_id()
            self.assertEqual(hw, s.hardware_id())
            s.save_token({"refresh_token": "x"})
            self.assertEqual(TokenStore(os.path.join(d, "t.json")).token(), {"refresh_token": "x"})
            s.clear_token()
            self.assertIsNone(s.token())
            self.assertEqual(s.hardware_id(), hw)


if __name__ == "__main__":
    unittest.main()
