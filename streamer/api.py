"""Internal HTTP API of the streamer for the web service (127.0.0.1 only).

Served by the size-hint listener in streamer.py next to POST /hint and
GET /status. Pure request -> response logic, unit tested without sockets.

  GET  /cameras        {"cameras": [{"id", "name", "kind", "on_demand", "has_snapshot",
                                     "state", "battery", "width", "height", "fps"}]}
  GET  /snapshot/<id>  image/jpeg with Last-Modified (304 on If-Modified-Since), or 404
  GET  /ring/status    {"mqtt": {"enabled", "connected", "cameras"},
                        "direct": {"enabled", "logged_in", "needs_2fa", "error", "cameras"}}
  POST /ring/login     {"email", "password"} -> {"ok": true} | {"needs_2fa": true} | {"error": "..."}
  POST /ring/2fa       {"code"}              -> same shapes
  POST /ring/logout    {}                    -> {"ok": true} | {"error": "..."}
  POST /reload         re-read <data>/settings.json now -> {"ok": true}
  GET  /settings/status {"applied_version_mtime": float|null, "restart_required": bool,
                         "errors": [{"path": "cameras[2].url", "message": "..."}]}
  POST /probe          {"url": "rtsp://..."} -> {"ok", "codec", "width", "height", "fps", "error"}
  POST /restart        -> {"ok": true}, then the streamer exits (code 75) and the
                       container restarts (needed after encoder changes)

Ring answers use HTTP 200 for all three result shapes (the JSON says what
happened); 400 = malformed request, 409 = direct sign-in is disabled in the
config. No response ever contains a password or token.
"""

from __future__ import annotations

import email.utils
import json
import re

ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_BODY = 65536

DISABLED_STATUS = {
    "mqtt": {"enabled": False, "connected": False, "cameras": 0},
    "direct": {"enabled": False, "logged_in": False, "needs_2fa": False, "error": None, "cameras": 0},
}


def _json(code, obj):
    return code, [("Content-Type", "application/json"), ("Cache-Control", "no-store")], json.dumps(obj).encode()


class Api:
    """backend must provide: cameras() -> list, snapshot(id) -> (bytes, mtime) | None,
    ring_status() -> dict, ring_login(email, password), ring_2fa(code), ring_logout()
    (the last three return the result dicts, or None when direct sign-in is disabled).

    control (optional) provides: reload(), settings_status() -> dict, restart().
    prober: url -> probe result dict (probe.probe)."""

    def __init__(self, backend, control=None, prober=None):
        self.b = backend
        self.control = control
        if prober is None:
            import probe
            prober = probe.probe
        self.prober = prober

    def handle(self, method: str, path: str, headers=None, body: bytes = b""):
        """-> (status, [(header, value)], body) or None if the path is not ours."""
        headers = headers or {}
        p = path.split("?", 1)[0]
        if method == "GET":
            if p == "/cameras":
                return _json(200, {"cameras": self.b.cameras()})
            if p == "/ring/status":
                return _json(200, self.b.ring_status())
            if p == "/settings/status" and self.control is not None:
                return _json(200, self.control.settings_status())
            if p.startswith("/snapshot/"):
                return self._snapshot(p[len("/snapshot/"):], headers)
            return None
        if method == "POST" and p == "/reload" and self.control is not None:
            self.control.reload()
            return _json(200, {"ok": True})
        if method == "POST" and p == "/restart" and self.control is not None:
            self.control.restart()
            return _json(200, {"ok": True})
        if method == "POST" and p == "/probe":
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                return _json(400, {"error": "body must be JSON"})
            url = data.get("url") if isinstance(data, dict) else None
            if not isinstance(url, str) or not url.strip() or len(url) > 2048:
                return _json(400, {"error": "url is required"})
            res = self.prober(url.strip())
            keys = ("ok", "codec", "width", "height", "fps", "error")
            return _json(200, {k: res.get(k) for k in keys})
        if method == "POST" and p in ("/ring/login", "/ring/2fa", "/ring/logout"):
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                return _json(400, {"error": "body must be JSON"})
            if not isinstance(data, dict):
                return _json(400, {"error": "body must be a JSON object"})
            if p == "/ring/login":
                email_, pw = data.get("email"), data.get("password")
                if not isinstance(email_, str) or not isinstance(pw, str) or not email_.strip() or not pw:
                    return _json(400, {"error": "email and password are required"})
                if len(email_) > 254 or len(pw) > 1024:
                    return _json(400, {"error": "email or password too long"})
                res = self.b.ring_login(email_, pw)
            elif p == "/ring/2fa":
                code = data.get("code")
                if isinstance(code, int):
                    code = str(code)
                if not isinstance(code, str) or not code.strip() or len(code) > 32:
                    return _json(400, {"error": "code is required"})
                res = self.b.ring_2fa(code.strip())
            else:
                res = self.b.ring_logout()
            if res is None:
                return _json(409, {"error": "direct Ring sign-in is off: turn on 'Built-in Ring sign-in' "
                                            "on the admin panel's Cameras page"})
            return _json(200, _clean_result(res))
        return None

    def _snapshot(self, cam_id, headers):
        if not ID_RE.match(cam_id):
            return _json(404, {"error": "not found"})
        snap = self.b.snapshot(cam_id)
        if snap is None:
            return _json(404, {"error": "no snapshot"})
        data, mtime = snap
        lm = email.utils.formatdate(int(mtime), usegmt=True)
        common = [("Last-Modified", lm), ("Cache-Control", "no-cache")]
        ims = headers.get("If-Modified-Since")
        if ims:
            try:
                t = email.utils.parsedate_to_datetime(ims).timestamp()
                if int(mtime) <= int(t):
                    return 304, common, b""
            except (TypeError, ValueError, IndexError, OverflowError):
                pass
        return 200, [("Content-Type", "image/jpeg")] + common, data


def _clean_result(res: dict) -> dict:
    """Only the documented keys leave the process."""
    if res.get("ok"):
        return {"ok": True}
    if res.get("needs_2fa"):
        return {"needs_2fa": True}
    return {"error": str(res.get("error") or "failed")}
