"""Web service configured by environment variables, with and without config.toml.

Starts web/server.py in subprocesses on free ports, each with its own
temporary config and data folder (stdlib only, no streamer needed):

    python web/tests/test_envconfig.py            (or: python -I ... )
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

WEB = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(WEB, "server.py")
CONFIG_VARS = ("CAMWALL_ADMIN_USER", "CAMWALL_ADMIN_PASSWORD", "CAMWALL_WEB_PORT", "CAMWALL_SIGNALLING_PORT",
               "CAMWALL_HINT_PORT", "CAMWALL_SIGNALLING_URL", "CAMWALL_HINT_URL", "CAMWALL_QUIET", "PUID", "PGID")
ENV_PW = "Env-Secret-pw-81723"
FILE_PW = "File-Secret-pw-55190"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class Web:
    """One web/server.py process."""

    def __init__(self, tmp, config_text=None, env=None, port=None):
        self.dir = tempfile.mkdtemp(dir=tmp)
        self.config = os.path.join(self.dir, "config", "config.toml")
        if config_text is not None:
            os.makedirs(os.path.dirname(self.config))
            with open(self.config, "w", encoding="utf-8") as f:
                f.write(config_text)
        self.data = os.path.join(self.dir, "data")
        self.port = port or free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        e = {k: v for k, v in os.environ.items() if k not in CONFIG_VARS}
        # Nothing listens on the hint port: the streamer is simply "not running". The web port is
        # always a free one (never the default 8080, which may be in use), unless a test blanks it.
        e.update(CAMWALL_CONFIG=self.config, CAMWALL_DATA=self.data, PYTHONDONTWRITEBYTECODE="1",
                 CAMWALL_HINT_PORT=str(free_port()), CAMWALL_WEB_PORT=str(self.port))
        e.update(env or {})
        self.env = e
        self.log = os.path.join(self.dir, "server.log")
        self.responses = []      # every body and header block seen, for the "password never sent" check

    def start(self, expect_up=True):
        self.logf = open(self.log, "w")
        self.proc = subprocess.Popen([sys.executable, "-B", SERVER], env=self.env, stdout=self.logf,
                                     stderr=subprocess.STDOUT)
        if not expect_up:
            return self.proc.wait(timeout=20)
        for _ in range(150):
            if self.proc.poll() is not None:
                raise AssertionError(f"server exited with {self.proc.returncode}: {self.read_log()}")
            try:
                urllib.request.urlopen(self.base + "/api/info", timeout=1).close()
                return self
            except OSError:
                time.sleep(0.1)
        raise AssertionError("server did not start: " + self.read_log())

    def stop(self):
        if getattr(self, "proc", None) and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        if getattr(self, "logf", None):
            self.logf.close()

    def read_log(self):
        try:
            with open(self.log, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def req(self, method, path, body=None, cookie=None):
        h = {}
        if cookie:
            h["Cookie"] = cookie
        if body is not None:
            h["Content-Type"] = "application/json"
        r = urllib.request.Request(self.base + path, method=method, headers=h,
                                   data=json.dumps(body).encode() if body is not None else None)
        try:
            with OPENER.open(r, timeout=30) as res:
                status, raw, headers = res.status, res.read(), res.headers
        except urllib.error.HTTPError as e:
            status, raw, headers = e.code, e.read(), e.headers
            e.close()
        self.responses.append(raw.decode("utf-8", "replace") + "\n" + str(headers))
        try:
            data = json.loads(raw)
        except ValueError:
            data = raw
        return status, data, headers

    def login(self, user, password):
        st, body, headers = self.req("POST", "/api/login", {"username": user, "password": password})
        cookie = headers.get("Set-Cookie", "").split(";")[0] if st == 200 else None
        return st, cookie

    def setup_step(self, cookie=None):
        st, body, _ = self.req("GET", "/api/setup", cookie=cookie)
        assert st == 200, (st, body)
        return next(s for s in body["steps"] if s["id"] == "password")

    def tour(self, cookie=None):
        """Visit the pages and APIs that talk about the login."""
        for path in ("/api/auth", "/api/config", "/api/setup", "/api/info", "/api/settings", "/admin", "/login",
                     "/static/admin.js", "/static/index.js"):
            self.req("GET", path, cookie=cookie)


class EnvConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="camwall-envtest-")
        self.servers = []

    def tearDown(self):
        for s in self.servers:
            s.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def web(self, *a, **kw):
        w = Web(self.tmp, *a, **kw)
        self.servers.append(w)
        return w

    def assertNeverSent(self, w, *secrets):
        w.tour()
        blob = "\n".join(w.responses)
        for s in secrets:
            self.assertNotIn(s, blob)

    def test_no_file_env_password_requires_login(self):
        w = self.web(env={"CAMWALL_ADMIN_PASSWORD": ENV_PW}).start()
        self.assertIn("no config file at", w.read_log())
        st, auth, _ = w.req("GET", "/api/auth")
        self.assertEqual(auth, {"open_mode": False, "logged_in": False, "admin": False})
        self.assertEqual(w.req("GET", "/api/settings")[0], 401)
        self.assertEqual(w.login("admin", "wrong")[0], 401)
        self.assertEqual(w.login("someone", ENV_PW)[0], 401)
        st, cookie = w.login("admin", ENV_PW)
        self.assertEqual(st, 200)
        self.assertEqual(w.req("GET", "/api/settings", cookie=cookie)[0], 200)
        step = w.setup_step(cookie)
        self.assertEqual((step["done"], step["via"]), (True, "env"))
        w.tour(cookie)
        self.assertNeverSent(w, ENV_PW)

        # A new password in the environment signs existing sessions out, as a file change does.
        w.stop()
        w.env["CAMWALL_ADMIN_PASSWORD"] = ENV_PW + "-2"
        w.start()
        self.assertEqual(w.req("GET", "/api/settings", cookie=cookie)[0], 401)
        st, cookie2 = w.login("admin", ENV_PW + "-2")
        self.assertEqual(st, 200)
        # ... and the same password again keeps them signed in.
        w.stop()
        w.start()
        self.assertEqual(w.req("GET", "/api/settings", cookie=cookie2)[0], 200)

    def test_env_user(self):
        w = self.web(env={"CAMWALL_ADMIN_PASSWORD": ENV_PW, "CAMWALL_ADMIN_USER": "boss"}).start()
        self.assertEqual(w.login("admin", ENV_PW)[0], 401)
        self.assertEqual(w.login("boss", ENV_PW)[0], 200)

    def test_no_file_no_env_is_open(self):
        w = self.web(env={"CAMWALL_ADMIN_PASSWORD": "  "}).start()   # blank = not set
        st, auth, _ = w.req("GET", "/api/auth")
        self.assertEqual((auth["open_mode"], auth["password_via"]), (True, "env"))
        self.assertEqual(w.req("GET", "/api/settings")[0], 200)
        self.assertIn("CAMWALL_ADMIN_PASSWORD", w.read_log())          # the log says how to close it
        step = w.setup_step()
        self.assertEqual((step["done"], step["via"], step["variable"]), (False, "env", "CAMWALL_ADMIN_PASSWORD"))
        self.assertNotIn("config", step)

    def test_env_change_me_is_open(self):
        w = self.web(env={"CAMWALL_ADMIN_PASSWORD": "change-me"}).start()
        st, auth, _ = w.req("GET", "/api/auth")
        self.assertEqual((auth["open_mode"], auth["password_via"]), (True, "env"))

    def test_env_overrides_file(self):
        port, sig = free_port(), free_port()
        w = self.web(config_text=f'[admin]\nusername = "admin"\npassword = "{FILE_PW}"\n\n'
                                 f'[server]\nweb_port = {free_port()}\nsignalling_port = 9001\n'
                                 f'signalling_url = "wss://file.example/sig"\n',
                     env={"CAMWALL_ADMIN_PASSWORD": ENV_PW, "CAMWALL_WEB_PORT": str(port),
                          "CAMWALL_SIGNALLING_PORT": str(sig), "CAMWALL_SIGNALLING_URL": "wss://env.example/sig"},
                     port=port).start()          # start() only succeeds if it listens on the env port
        self.assertEqual(w.login("admin", FILE_PW)[0], 401)
        st, cookie = w.login("admin", ENV_PW)
        self.assertEqual(st, 200)
        st, cfg, _ = w.req("GET", "/api/config")
        self.assertEqual((cfg["signalling_port"], cfg["signalling_url"]), (sig, "wss://env.example/sig"))
        self.assertEqual(w.setup_step(cookie)["via"], "env")
        self.assertNeverSent(w, ENV_PW, FILE_PW)

    def test_ports_from_file_and_from_env_without_file(self):
        port = free_port()
        # CAMWALL_WEB_PORT blank = not set: the file's web_port counts.
        w = self.web(config_text=f"[server]\nweb_port = {port}\nsignalling_port = 9555\n",
                     env={"CAMWALL_WEB_PORT": ""}, port=port).start()
        self.assertEqual(w.req("GET", "/api/config")[1]["signalling_port"], 9555)
        w2 = self.web(env={"CAMWALL_SIGNALLING_PORT": "9666"}).start()   # web port: CAMWALL_WEB_PORT
        self.assertEqual(w2.req("GET", "/api/config")[1]["signalling_port"], 9666)

    def test_file_password_checklist_points_at_file(self):
        w = self.web(config_text='[admin]\nusername = "admin"\npassword = "change-me"\n').start()
        st, auth, _ = w.req("GET", "/api/auth")
        self.assertEqual((auth["open_mode"], auth["password_via"]), (True, "file"))
        step = w.setup_step()
        self.assertEqual((step["via"], step["line"], step["line_text"]), ("file", 3, 'password = "change-me"'))
        self.assertEqual(step["config"], w.config)

    def test_file_password_set_is_never_echoed(self):
        w = self.web(config_text=f'[admin]\nusername = "admin"\npassword = "{FILE_PW}"\n').start()
        st, cookie = w.login("admin", FILE_PW)
        self.assertEqual(st, 200)
        step = w.setup_step(cookie)
        self.assertEqual((step["done"], step["via"], step["line_text"]), (True, "file", 'password = "…"'))
        w.tour(cookie)
        self.assertNeverSent(w, FILE_PW)

    def test_invalid_file_is_fatal_even_with_env(self):
        w = self.web(config_text='[admin]\npassword = "unterminated\n', env={"CAMWALL_ADMIN_PASSWORD": ENV_PW})
        self.assertEqual(w.start(expect_up=False), 2)
        self.assertIn("not valid TOML", w.read_log())

    def test_invalid_env_port_is_fatal(self):
        w = self.web(env={"CAMWALL_SIGNALLING_PORT": "eighty"})
        self.assertEqual(w.start(expect_up=False), 2)
        self.assertIn("CAMWALL_SIGNALLING_PORT", w.read_log())


if __name__ == "__main__":
    unittest.main(verbosity=2)
