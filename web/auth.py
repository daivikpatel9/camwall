"""Admin login for camwall (stdlib only).

Credentials come from the config file's [admin] table, or the
CAMWALL_ADMIN_USER / CAMWALL_ADMIN_PASSWORD environment variables, which win
when set (see camwall_config.py). After a successful
login the browser gets a long-lived cookie "<session id>.<expiry>.<hmac>"
signed with HMAC-SHA256 using a random key kept in CAMWALL_DATA/secret.key,
so a server restart does not log the admin out. Logging out revokes the
session id (kept in CAMWALL_DATA/sessions_revoked.json until it expires);
changing the password (in the config or the environment) signs every session out. If no password is set (or it is still
"change-me") the admin pages are open and every admin page shows a warning.

The optional HTTP trigger key (show / popup triggers) is kept in
CAMWALL_DATA/access.json.
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

COOKIE = "camwall_admin"
LIFETIME = 180 * 86400
DEFAULT_PASSWORD = "change-me"


def _write_private(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


class Auth:
    def __init__(self, data_dir, log=print):
        self.data_dir = data_dir
        self.log = log
        self.username = "admin"
        self.password = ""
        self.lock = threading.Lock()
        self.revoked_path = data_dir / "sessions_revoked.json"
        self.revoked = self._load_revoked()   # session id -> expiry (signed out)
        self.key = self._load_key()
        self.access_path = data_dir / "access.json"
        self.access = self._load_access()

    # ---------------------------------------------------------- setup
    def configure(self, cfg, via="file"):
        """cfg: the effective config (config file with the CAMWALL_ADMIN_*
        environment variables applied). via: where the password is set,
        "env" or "file" (only changes the advice in the log)."""
        admin = (cfg or {}).get("admin") or {}
        self.username = str(admin.get("username") or "admin")
        self.password = str(admin.get("password") or "")
        if self.open_mode:
            how = ("Set the CAMWALL_ADMIN_PASSWORD environment variable (on Unraid: the container's "
                   "'Admin password' field) and restart." if via == "env"
                   else "Set [admin] password in the config file and restart.")
            self.log("auth: no admin password set (or still 'change-me'): the admin pages are OPEN. " + how)

    @property
    def open_mode(self):
        return not self.password or self.password == DEFAULT_PASSWORD

    def _load_key(self):
        path = self.data_dir / "secret.key"
        try:
            key = bytes.fromhex(path.read_text().strip())
            if len(key) >= 32:
                return key
        except (OSError, ValueError):
            pass
        key = secrets.token_bytes(32)
        _write_private(path, key.hex())
        return key

    def _load_access(self):
        try:
            a = json.loads(self.access_path.read_text(encoding="utf-8"))
            if isinstance(a, dict) and isinstance(a.get("trigger_key"), str) and len(a["trigger_key"]) >= 16:
                return {"trigger_key_required": bool(a.get("trigger_key_required")), "trigger_key": a["trigger_key"]}
        except (OSError, ValueError):
            pass
        a = {"trigger_key_required": False, "trigger_key": secrets.token_urlsafe(24)}
        _write_private(self.access_path, json.dumps(a))
        return a

    def set_access(self, required=None, regenerate=False):
        with self.lock:
            if required is not None:
                self.access["trigger_key_required"] = bool(required)
            if regenerate:
                self.access["trigger_key"] = secrets.token_urlsafe(24)
            _write_private(self.access_path, json.dumps(self.access))
            return dict(self.access)

    # ---------------------------------------------------------- sessions
    def _sign(self, sid, exp):
        # The password is part of the signed message: changing it in the
        # config signs every existing session out.
        pw = hashlib.sha256(self.password.encode()).hexdigest()
        msg = f"{sid}.{exp}.{self.username}.{pw}".encode()
        return hmac.new(self.key, msg, hashlib.sha256).hexdigest()

    def check_login(self, username, password):
        """Constant-time check. Returns a cookie value or None."""
        if self.open_mode:
            return None
        ok_user = hmac.compare_digest(str(username or "").encode(), self.username.encode())
        ok_pass = hmac.compare_digest(str(password or "").encode(), self.password.encode())
        if not (ok_user and ok_pass):
            return None
        sid = secrets.token_urlsafe(18)
        exp = int(time.time()) + LIFETIME
        return f"{sid}.{exp}.{self._sign(sid, exp)}"

    def valid(self, cookie_value):
        if self.open_mode:
            return True
        try:
            sid, exp, sig = (cookie_value or "").split(".")
            exp_i = int(exp)
        except ValueError:
            return False
        if exp_i < time.time() or sid in self.revoked:
            return False
        return hmac.compare_digest(sig, self._sign(sid, exp_i))

    def logout(self, cookie_value):
        if not self.valid(cookie_value) or self.open_mode:
            return
        sid, exp = cookie_value.split(".")[:2]
        with self.lock:
            self.revoked[sid] = int(exp)
            now = time.time()
            self.revoked = {k: v for k, v in self.revoked.items() if v > now}
            try:   # kept across restarts, so a signed-out cookie stays dead
                _write_private(self.revoked_path, json.dumps(self.revoked))
            except OSError as e:
                self.log(f"auth: cannot save {self.revoked_path.name}: {e}")

    def _load_revoked(self):
        try:
            raw = json.loads(self.revoked_path.read_text(encoding="utf-8"))
            now = time.time()
            return {k: int(v) for k, v in raw.items() if isinstance(v, (int, float)) and v > now}
        except (OSError, ValueError, AttributeError, TypeError):
            return {}

    def cookie_header(self, value, clear=False):
        if clear:
            return f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"
        return f"{COOKIE}={value}; Max-Age={LIFETIME}; Path=/; HttpOnly; SameSite=Lax"

    def trigger_ok(self, key):
        if not self.access.get("trigger_key_required"):
            return True
        return isinstance(key, str) and hmac.compare_digest(key.encode(), self.access["trigger_key"].encode())
