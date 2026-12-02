"""Quick RTSP connection test for the admin UI's "Test" button.

Pure Python, no GStreamer: RTSP 1.0 over TCP (rtsps:// over TLS without
certificate checks, as cameras use self-signed certificates), DESCRIBE with
Basic or Digest authentication (RFC 2617/7616, MD5, qop=auth or none), then
the SDP's video codec. For H.264 the picture size and frame rate come from the
SPS in sprop-parameter-sets when the camera includes it (ITU-T H.264 7.3.2.1.1
and Annex E); otherwise they are null.

probe(url) -> {"ok", "codec", "width", "height", "fps", "error"}
Never logs or returns the password; logs show host and path only.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re
import socket
import ssl
import time
from urllib.parse import unquote, urlsplit

log = logging.getLogger("camwall")

TIMEOUT = 10.0
UA = "camwall-probe"


class ProbeError(Exception):
    pass


def _result(ok=False, codec=None, width=None, height=None, fps=None, error=None):
    return {"ok": ok, "codec": codec, "width": width, "height": height, "fps": fps, "error": error}


def safe_target(url: str) -> str:
    """host[:port]/path, for logs."""
    try:
        u = urlsplit(url)
        host = u.hostname or "?"
        port = f":{u.port}" if u.port else ""
        return f"{host}{port}{u.path or '/'}"
    except ValueError:
        return "(unparsable URL)"


# --------------------------------------------------------------------------
# H.264 SPS
# --------------------------------------------------------------------------

class _Bits:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def u(self, n: int) -> int:
        v = 0
        for _ in range(n):
            byte = self.pos >> 3
            if byte >= len(self.data):
                raise ValueError("SPS too short")
            v = (v << 1) | ((self.data[byte] >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return v

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise ValueError("bad exp-Golomb code")
        return (1 << zeros) - 1 + (self.u(zeros) if zeros else 0)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def _unescape(nal: bytes) -> bytes:
    """Remove emulation-prevention bytes (00 00 03 -> 00 00)."""
    out, zeros = bytearray(), 0
    for b in nal:
        if zeros >= 2 and b == 3:
            zeros = 0
            continue
        out.append(b)
        zeros = zeros + 1 if b == 0 else 0
    return bytes(out)


HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


def parse_h264_sps(nal: bytes) -> tuple[int, int, float | None]:
    """SPS NAL unit (with its 1-byte header) -> (width, height, fps or None)."""
    if not nal or (nal[0] & 0x1F) != 7:
        raise ValueError("not an SPS")
    b = _Bits(_unescape(nal[1:]))
    profile = b.u(8)
    b.u(8)                      # constraint flags + reserved
    b.u(8)                      # level
    b.ue()                      # seq_parameter_set_id
    chroma = 1
    sep_planes = 0
    if profile in HIGH_PROFILES:
        chroma = b.ue()
        if chroma == 3:
            sep_planes = b.u(1)
        b.ue()                  # bit_depth_luma_minus8
        b.ue()                  # bit_depth_chroma_minus8
        b.u(1)                  # qpprime_y_zero_transform_bypass_flag
        if b.u(1):              # seq_scaling_matrix_present_flag
            for i in range(8 if chroma != 3 else 12):
                if b.u(1):
                    size, last, nxt = (16 if i < 6 else 64), 8, 8
                    for _ in range(size):
                        if nxt:
                            nxt = (last + b.se() + 256) % 256
                        last = nxt or last
    b.ue()                      # log2_max_frame_num_minus4
    poc = b.ue()
    if poc == 0:
        b.ue()
    elif poc == 1:
        b.u(1)
        b.se()
        b.se()
        for _ in range(b.ue()):
            b.se()
    b.ue()                      # max_num_ref_frames
    b.u(1)                      # gaps_in_frame_num_value_allowed_flag
    w_mbs = b.ue() + 1
    h_map = b.ue() + 1
    frame_mbs_only = b.u(1)
    if not frame_mbs_only:
        b.u(1)                  # mb_adaptive_frame_field_flag
    b.u(1)                      # direct_8x8_inference_flag
    crop = [0, 0, 0, 0]
    if b.u(1):
        crop = [b.ue() for _ in range(4)]   # left, right, top, bottom
    width = w_mbs * 16
    height = (2 - frame_mbs_only) * h_map * 16
    if chroma == 0 or sep_planes:
        cux, cuy = 1, 2 - frame_mbs_only
    else:
        sub_w = 1 if chroma == 3 else 2
        sub_h = 2 if chroma == 1 else 1
        cux, cuy = sub_w, sub_h * (2 - frame_mbs_only)
    width -= cux * (crop[0] + crop[1])
    height -= cuy * (crop[2] + crop[3])
    fps = None
    try:
        if b.u(1):              # vui_parameters_present_flag
            if b.u(1):          # aspect_ratio_info_present_flag
                if b.u(8) == 255:
                    b.u(16)
                    b.u(16)
            if b.u(1):          # overscan_info_present_flag
                b.u(1)
            if b.u(1):          # video_signal_type_present_flag
                b.u(3)
                b.u(1)
                if b.u(1):
                    b.u(24)
            if b.u(1):          # chroma_loc_info_present_flag
                b.ue()
                b.ue()
            if b.u(1):          # timing_info_present_flag
                units, scale = b.u(32), b.u(32)
                if units and scale:
                    f = scale / (2.0 * units)
                    if 0.5 <= f <= 300:
                        fps = round(f, 3)
    except ValueError:
        pass
    if width <= 0 or height <= 0:
        raise ValueError("bad SPS size")
    return width, height, fps


# --------------------------------------------------------------------------
# SDP
# --------------------------------------------------------------------------

def parse_sdp(sdp: str) -> dict:
    """-> {"codec": "h264"|"h265"|other lower-case name|None, "width", "height", "fps"}"""
    out = {"codec": None, "width": None, "height": None, "fps": None}
    video, pts, rtpmap, fmtp, framerate = False, [], {}, {}, None
    for line in sdp.splitlines():
        line = line.strip()
        if line.startswith("m="):
            if video and pts:
                break           # first video section only
            parts = line[2:].split()
            video = bool(parts) and parts[0] == "video"
            pts = parts[3:] if video else []
            continue
        if not video:
            continue
        m = re.match(r"a=rtpmap:(\d+)\s+([^/\s]+)", line)
        if m:
            rtpmap[m.group(1)] = m.group(2).upper()
        m = re.match(r"a=fmtp:(\d+)\s+(.*)", line)
        if m:
            fmtp[m.group(1)] = m.group(2)
        m = re.match(r"a=framerate:\s*([\d.]+)", line)
        if m:
            framerate = float(m.group(1))
    if not pts:
        return out
    pt = next((p for p in pts if p in rtpmap), pts[0])
    name = rtpmap.get(pt)
    if name is None and pt == "26":
        name = "JPEG"
    codec = {"H264": "h264", "H265": "h265", "HEVC": "h265"}.get(name or "", (name or "").lower() or None)
    out["codec"] = codec
    if codec == "h264":
        m = re.search(r"sprop-parameter-sets=([^;\s]+)", fmtp.get(pt, ""))
        if m:
            for ps in m.group(1).split(","):
                try:
                    nal = base64.b64decode(ps + "=" * (-len(ps) % 4))
                    if nal and (nal[0] & 0x1F) == 7:
                        out["width"], out["height"], out["fps"] = parse_h264_sps(nal)
                        break
                except (ValueError, base64.binascii.Error):
                    continue
    if out["fps"] is None and framerate:
        out["fps"] = framerate
    return out


# --------------------------------------------------------------------------
# RTSP
# --------------------------------------------------------------------------

def _parse_challenges(values: list[str]) -> list[tuple[str, dict]]:
    out = []
    for v in values:
        m = re.match(r"\s*(\w+)\s*(.*)", v)
        if not m:
            continue
        params = dict((k.lower(), a if a else b) for k, a, b in
                      re.findall(r'(\w+)\s*=\s*(?:"([^"]*)"|([^,\s]+))', m.group(2)))
        out.append((m.group(1).lower(), params))
    return out


def digest_header(user, password, method, uri, ch: dict, nc: int = 1, cnonce: str | None = None) -> str:
    realm, nonce = ch.get("realm", ""), ch.get("nonce", "")
    algo = ch.get("algorithm", "MD5")
    if algo.upper() not in ("MD5", "MD5-SESS"):
        raise ProbeError(f"the camera wants digest algorithm {algo}, which the test does not support")

    def h(s):
        return hashlib.md5(s.encode("utf-8")).hexdigest()
    cnonce = cnonce or os.urandom(8).hex()
    ha1 = h(f"{user}:{realm}:{password}")
    if algo.upper() == "MD5-SESS":
        ha1 = h(f"{ha1}:{nonce}:{cnonce}")
    ha2 = h(f"{method}:{uri}")
    qops = [q.strip() for q in ch.get("qop", "").split(",") if q.strip()]
    parts = [f'username="{user}"', f'realm="{realm}"', f'nonce="{nonce}"', f'uri="{uri}"']
    if "auth" in qops:
        ncs = f"{nc:08x}"
        resp = h(f"{ha1}:{nonce}:{ncs}:{cnonce}:auth:{ha2}")
        parts += [f'response="{resp}"', "qop=auth", f"nc={ncs}", f'cnonce="{cnonce}"']
    else:
        parts.append(f'response="{h(f"{ha1}:{nonce}:{ha2}")}"')
    if "opaque" in ch:
        parts.append(f'opaque="{ch["opaque"]}"')
    if "algorithm" in ch:
        parts.append(f"algorithm={algo}")
    return "Digest " + ", ".join(parts)


class _Conn:
    def __init__(self, host, port, tls, deadline):
        self.deadline = deadline
        self.sock = socket.create_connection((host, port), timeout=self._left())
        if tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self.sock = ctx.wrap_socket(self.sock, server_hostname=host)
        self.buf = b""
        self.cseq = 0

    def _left(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise socket.timeout()
        return left

    def _read_until(self, pred):
        while not pred():
            self.sock.settimeout(self._left())
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ProbeError("the camera closed the connection")
            self.buf += chunk
            if len(self.buf) > 1 << 20:
                raise ProbeError("answer too large")

    def request(self, method, uri, headers):
        self.cseq += 1
        lines = [f"{method} {uri} RTSP/1.0", f"CSeq: {self.cseq}", f"User-Agent: {UA}"]
        lines += [f"{k}: {v}" for k, v in headers.items()]
        self.sock.settimeout(self._left())
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("utf-8"))
        while True:
            self._read_until(lambda: b"\r\n\r\n" in self.buf)
            head, self.buf = self.buf.split(b"\r\n\r\n", 1)
            text = head.decode("iso-8859-1")
            if text.startswith("$") or not text.startswith("RTSP/"):
                continue        # not a response (interleaved data or a server request)
            first, *rest = text.split("\r\n")
            m = re.match(r"RTSP/\d\.\d\s+(\d{3})\s*(.*)", first)
            if not m:
                raise ProbeError("the server does not speak RTSP")
            hdrs: dict[str, list[str]] = {}
            for line in rest:
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs.setdefault(k.strip().lower(), []).append(v.strip())
            n = int((hdrs.get("content-length") or ["0"])[0] or 0)
            self._read_until(lambda: len(self.buf) >= n)
            body, self.buf = self.buf[:n], self.buf[n:]
            return int(m.group(1)), m.group(2), hdrs, body

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def probe(url: str, timeout: float = TIMEOUT) -> dict:
    target = safe_target(url) if isinstance(url, str) else "?"
    try:
        res = _probe(url, timeout)
    except ProbeError as e:
        res = _result(error=str(e))
    except (socket.timeout, TimeoutError):
        res = _result(error=f"no answer within {int(timeout)} s: wrong address, or the camera is offline "
                            "or not reachable from the camwall server")
    except ConnectionRefusedError:
        res = _result(error="connection refused: nothing answers on that port (wrong port, or RTSP is "
                            "turned off in the camera)")
    except socket.gaierror:
        res = _result(error="unknown host name")
    except ssl.SSLError:
        res = _result(error="TLS (rtsps://) handshake failed; try rtsp://")
    except OSError as e:
        res = _result(error=f"cannot connect: {e.strerror or type(e).__name__}")
    if res["ok"]:
        log.info("probe %s: %s %sx%s", target, res["codec"], res["width"], res["height"])
    else:
        log.info("probe %s: failed: %s", target, res["error"])
    return res


def _probe(url, timeout):
    if not isinstance(url, str) or not url.startswith(("rtsp://", "rtsps://")):
        raise ProbeError("the address must start with rtsp://")
    try:
        u = urlsplit(url.strip())
        port = u.port
    except ValueError:
        raise ProbeError("the address is not a valid URL")
    if not u.hostname:
        raise ProbeError("the address has no host")
    tls = u.scheme == "rtsps"
    port = port or (322 if tls else 554)
    user = unquote(u.username) if u.username else None
    password = unquote(u.password) if u.password else ""
    host_part = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    uri = f"{u.scheme}://{host_part}:{port}{u.path or '/'}" + (f"?{u.query}" if u.query else "")
    deadline = time.monotonic() + timeout
    conn = _Conn(u.hostname, port, tls, deadline)
    try:
        base = {"Accept": "application/sdp"}
        code, reason, hdrs, body = conn.request("DESCRIBE", uri, base)
        if code == 401:
            if user is None:
                raise ProbeError("the camera wants a username and password (401): add them to the address "
                                 "as rtsp://user:password@...")
            chs = _parse_challenges(hdrs.get("www-authenticate", []))
            digest = next((p for s, p in chs if s == "digest"), None)
            if digest is not None:
                auth = digest_header(user, password, "DESCRIBE", uri, digest)
            elif any(s == "basic" for s, _ in chs):
                auth = "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()
            else:
                raise ProbeError("the camera asks for an authentication method the test does not support")
            code, reason, hdrs, body = conn.request("DESCRIBE", uri, dict(base, Authorization=auth))
            if code == 401:
                raise ProbeError("wrong username or password (401)")
        if code == 404:
            raise ProbeError("the camera does not know this path (404): check the part after the port")
        if code == 403:
            raise ProbeError("access denied (403): this user may not view the stream")
        if code != 200:
            raise ProbeError(f"the camera answered {code} {reason}".strip())
        sdp = body.decode("utf-8", "replace")
        info = parse_sdp(sdp)
        if info["codec"] is None:
            raise ProbeError("the camera answered, but offers no video stream")
        if info["codec"] not in ("h264", "h265"):
            return _result(codec=None, error=f"the stream is {info['codec'].upper()}; camwall needs H.264 or "
                                             "H.265 (change the camera's video encoding)")
        return _result(ok=True, **info)
    finally:
        conn.close()
