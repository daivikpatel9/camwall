"""Run with:  python -m unittest discover -s streamer -v   (from the camwall folder)

probe.py against a fake RTSP server (Basic, Digest, 401, 404, timeout,
refused), and the H.264 SPS parser against SPS units built bit by bit here."""

import base64
import hashlib
import logging
import re
import socket
import threading
import unittest

from probe import parse_h264_sps, parse_sdp, probe

SECRET = "s3cr3t:pa@ss"
SECRET_Q = "s3cr3t%3Apa%40ss"


class BitWriter:
    def __init__(self):
        self.bits = []

    def u(self, n, v):
        self.bits += [(v >> (n - 1 - i)) & 1 for i in range(n)]

    def ue(self, v):
        v += 1
        n = v.bit_length()
        self.bits += [0] * (n - 1)
        self.u(n, v)

    def se(self, v):
        self.ue(2 * v - 1 if v > 0 else -2 * v)

    def bytes(self):
        bits = self.bits + [1]                 # rbsp_stop_one_bit
        bits += [0] * (-len(bits) % 8)
        raw = bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))
        out, zeros = bytearray(), 0            # emulation prevention
        for b in raw:
            if zeros >= 2 and b <= 3:
                out.append(3)
                zeros = 0
            out.append(b)
            zeros = zeros + 1 if b == 0 else 0
        return bytes(out)


def make_sps(width, height, profile=100, fps=None, interlaced=False, scaling=False):
    w = BitWriter()
    w.u(8, profile)
    w.u(8, 0)
    w.u(8, 40)
    w.ue(0)                                    # sps id
    if profile in (100, 110, 122, 244):
        w.ue(1)                                # 4:2:0
        w.ue(0)
        w.ue(0)
        w.u(1, 0)
        w.u(1, 1 if scaling else 0)
        if scaling:
            for i in range(8):
                w.u(1, 1 if i == 0 else 0)
                if i == 0:
                    for _ in range(16):
                        w.se(0)                # delta 0 for all coefficients ...
    w.ue(0)                                    # log2_max_frame_num_minus4
    w.ue(0)                                    # poc type 0
    w.ue(2)
    w.ue(1)                                    # max_num_ref_frames
    w.u(1, 0)
    mbs_w = (width + 15) // 16
    frame_mbs_only = 0 if interlaced else 1
    rows = (height + 15) // 16
    map_units = rows // 2 if interlaced else rows
    if interlaced and map_units * 32 < height:
        map_units += 1
    w.ue(mbs_w - 1)
    w.ue(map_units - 1)
    w.u(1, frame_mbs_only)
    if not frame_mbs_only:
        w.u(1, 0)
    w.u(1, 1)                                  # direct_8x8
    cw = mbs_w * 16 - width
    ch = (2 - frame_mbs_only) * map_units * 16 - height
    if cw or ch:
        w.u(1, 1)
        w.ue(0)
        w.ue(cw // 2)
        w.ue(0)
        w.ue(ch // (2 * (2 - frame_mbs_only)))
    else:
        w.u(1, 0)
    if fps:
        w.u(1, 1)                              # vui
        w.u(1, 1)
        w.u(8, 255)                            # extended SAR
        w.u(16, 1)
        w.u(16, 1)
        w.u(1, 0)                              # overscan
        w.u(1, 1)                              # video signal type
        w.u(3, 5)
        w.u(1, 0)
        w.u(1, 1)
        w.u(24, 0x010101)
        w.u(1, 0)                              # chroma loc
        w.u(1, 1)                              # timing
        w.u(32, 1000)
        w.u(32, int(fps * 2000))
        w.u(1, 1)
    else:
        w.u(1, 0)
    return bytes([0x67]) + w.bytes()


class SpsTests(unittest.TestCase):
    def test_sizes(self):
        for (wd, ht, prof, fps, inter) in [(1920, 1080, 100, 25, False), (2560, 1440, 100, 15, False),
                                           (1280, 720, 66, None, False), (640, 360, 77, 30, False),
                                           (704, 576, 100, None, True), (3840, 2160, 100, 20, False)]:
            self.assertEqual(parse_h264_sps(make_sps(wd, ht, prof, fps, inter)), (wd, ht, float(fps) if fps else None))

    def test_scaling_matrix(self):
        self.assertEqual(parse_h264_sps(make_sps(1920, 1080, 100, 25, scaling=True))[:2], (1920, 1080))

    def test_rejects_non_sps(self):
        with self.assertRaises(ValueError):
            parse_h264_sps(b"\x68\xee\x3c\x80")


def sdp_h264(sps, fps_line=False):
    sp = base64.b64encode(sps).decode() + "," + base64.b64encode(b"\x68\xee\x3c\x80").decode()
    return ("v=0\r\no=- 0 0 IN IP4 0.0.0.0\r\ns=cam\r\nt=0 0\r\n"
            "m=audio 0 RTP/AVP 97\r\na=rtpmap:97 MPEG4-GENERIC/16000\r\n"
            "m=video 0 RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
            f"a=fmtp:96 packetization-mode=1;profile-level-id=640028;sprop-parameter-sets={sp}\r\n"
            + ("a=framerate:12\r\n" if fps_line else "") + "a=control:track1\r\n")


SDP_H265 = ("v=0\r\ns=cam\r\nm=video 0 RTP/AVP 98\r\na=rtpmap:98 H265/90000\r\n"
            "a=fmtp:98 sprop-vps=QAEMAf//;sprop-sps=QgEBAWAAAAMAsAAAAwAAAwB4oAPAgBDlja5JMvTcBAQEAg==\r\n")


class SdpTests(unittest.TestCase):
    def test_h264_with_sps(self):
        info = parse_sdp(sdp_h264(make_sps(2560, 1440, 100, 25)))
        self.assertEqual(info, {"codec": "h264", "width": 2560, "height": 1440, "fps": 25.0})

    def test_h265_and_framerate_line(self):
        self.assertEqual(parse_sdp(SDP_H265), {"codec": "h265", "width": None, "height": None, "fps": None})
        info = parse_sdp(sdp_h264(make_sps(640, 360), fps_line=True))
        self.assertEqual(info["fps"], 12.0)

    def test_no_video(self):
        self.assertIsNone(parse_sdp("v=0\r\nm=audio 0 RTP/AVP 0\r\n")["codec"])


class FakeRtsp:
    """mode: open | basic | digest | notfound | silent | close | mjpeg"""

    def __init__(self, mode, sdp, user="admin", password=SECRET):
        self.mode, self.sdp, self.user, self.password = mode, sdp, user, password
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.requests = []
        self.nonce = "dcd98b7102dd2f0e8b11d0f600bfb0c093"
        threading.Thread(target=self.serve, daemon=True).start()

    def close(self):
        self.sock.close()

    def serve(self):
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self.handle, args=(c,), daemon=True).start()

    def handle(self, c):
        buf = b""
        with c:
            while True:
                try:
                    data = c.recv(4096)
                except OSError:
                    return
                if not data:
                    return
                buf += data
                while b"\r\n\r\n" in buf:
                    req, buf = buf.split(b"\r\n\r\n", 1)
                    text = req.decode()
                    self.requests.append(text)
                    if self.mode == "silent":
                        continue
                    if self.mode == "close":
                        return
                    c.sendall(self.respond(text).encode())

    def respond(self, text):
        first = text.split("\r\n")[0]
        method, uri = first.split()[:2]
        cseq = re.search(r"CSeq: (\d+)", text).group(1)
        hdr = dict(l.split(": ", 1) for l in text.split("\r\n")[1:] if ": " in l)
        auth = hdr.get("Authorization", "")

        def resp(code, reason, extra="", body=""):
            return (f"RTSP/1.0 {code} {reason}\r\nCSeq: {cseq}\r\n{extra}"
                    f"Content-Length: {len(body.encode())}\r\n\r\n{body}")
        if self.mode == "notfound":
            return resp(404, "Stream Not Found")
        if self.mode == "basic":
            want = "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
            if auth != want:
                return resp(401, "Unauthorized", 'WWW-Authenticate: Basic realm="cam"\r\n')
        if self.mode == "digest":
            ok = False
            if auth.startswith("Digest "):
                p = dict(re.findall(r'(\w+)="?([^",]+)"?', auth[7:]))
                h = lambda s: hashlib.md5(s.encode()).hexdigest()   # noqa: E731
                ha1 = h(f"{self.user}:cam:{self.password}")
                ha2 = h(f"{method}:{p.get('uri')}")
                want = h(f"{ha1}:{self.nonce}:{p.get('nc')}:{p.get('cnonce')}:auth:{ha2}")
                ok = p.get("response") == want and p.get("username") == self.user and p.get("uri") == uri
            if not ok:
                return resp(401, "Unauthorized",
                            'WWW-Authenticate: Basic realm="cam"\r\n'
                            f'WWW-Authenticate: Digest realm="cam", nonce="{self.nonce}", qop="auth", '
                            'algorithm=MD5\r\n')
        if self.mode == "mjpeg":
            return resp(200, "OK", "Content-Type: application/sdp\r\n",
                        "v=0\r\nm=video 0 RTP/AVP 26\r\n")
        return resp(200, "OK", "Content-Type: application/sdp\r\n", self.sdp)


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.close()

    def server(self, mode, sdp=None, **kw):
        s = FakeRtsp(mode, sdp or sdp_h264(make_sps(1920, 1080, 100, 25)), **kw)
        self.servers.append(s)
        return s

    def run_probe(self, url, timeout=5.0):
        with self.assertLogs("camwall", logging.INFO) as cm:
            res = probe(url, timeout=timeout)
        logs = "\n".join(cm.output)
        self.assertNotIn("pa@ss", logs)
        self.assertNotIn(SECRET_Q, logs)
        self.assertNotIn("s3cr3t", logs)
        self.assertNotIn("s3cr3t", str(res))
        return res, logs

    def test_open(self):
        s = self.server("open")
        res, logs = self.run_probe(f"rtsp://127.0.0.1:{s.port}/h264Preview_01_main")
        self.assertEqual(res, {"ok": True, "codec": "h264", "width": 1920, "height": 1080, "fps": 25.0, "error": None})
        self.assertIn(f"127.0.0.1:{s.port}/h264Preview_01_main", logs)
        self.assertTrue(s.requests[0].startswith(f"DESCRIBE rtsp://127.0.0.1:{s.port}/h264Preview_01_main RTSP/1.0"))

    def test_basic(self):
        s = self.server("basic")
        res, _ = self.run_probe(f"rtsp://admin:{SECRET_Q}@127.0.0.1:{s.port}/main")
        self.assertTrue(res["ok"], res)
        res, _ = self.run_probe(f"rtsp://admin:wrong@127.0.0.1:{s.port}/main")
        self.assertEqual(res["error"], "wrong username or password (401)")
        res, _ = self.run_probe(f"rtsp://127.0.0.1:{s.port}/main")
        self.assertIn("wants a username and password", res["error"])

    def test_digest_preferred(self):
        s = self.server("digest", sdp=SDP_H265)
        res, _ = self.run_probe(f"rtsp://admin:{SECRET_Q}@127.0.0.1:{s.port}/Streaming/Channels/101?transport=tcp")
        self.assertEqual((res["ok"], res["codec"], res["width"]), (True, "h265", None))
        self.assertIn("Authorization: Digest ", s.requests[1])
        self.assertNotIn("s3cr3t", s.requests[1])                   # digest never sends the password
        res, _ = self.run_probe(f"rtsp://admin:nope@127.0.0.1:{s.port}/x")
        self.assertIn("401", res["error"])

    def test_404(self):
        s = self.server("notfound")
        res, _ = self.run_probe(f"rtsp://127.0.0.1:{s.port}/wrong")
        self.assertFalse(res["ok"])
        self.assertIn("404", res["error"])
        self.assertIn("path", res["error"])

    def test_timeout(self):
        s = self.server("silent")
        res, _ = self.run_probe(f"rtsp://admin:{SECRET_Q}@127.0.0.1:{s.port}/main", timeout=0.5)
        self.assertFalse(res["ok"])
        self.assertIn("no answer within", res["error"])

    def test_refused_and_closed_and_bad_url(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        res, _ = self.run_probe(f"rtsp://127.0.0.1:{port}/x")
        self.assertIn("refused", res["error"])
        s = self.server("close")
        res, _ = self.run_probe(f"rtsp://127.0.0.1:{s.port}/x")
        self.assertIn("closed the connection", res["error"])
        res, _ = self.run_probe("http://127.0.0.1/x")
        self.assertIn("rtsp://", res["error"])

    def test_unsupported_codec(self):
        s = self.server("mjpeg")
        res, _ = self.run_probe(f"rtsp://127.0.0.1:{s.port}/x")
        self.assertFalse(res["ok"])
        self.assertIn("JPEG", res["error"])


if __name__ == "__main__":
    unittest.main()
