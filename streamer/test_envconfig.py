"""Configuration by environment variables (camwall_config.py), as the
streamer and the entrypoint see it. python -m unittest discover -s streamer"""
import importlib.util
import os
import tempfile
import unittest
from collections import namedtuple
from unittest import mock

import streamer
import camwall_config  # put on sys.path by streamer.py

HERE = os.path.dirname(os.path.abspath(__file__))
ENV_VARS = list(camwall_config.ADMIN_ENV.values()) + list(camwall_config.SERVER_ENV.values()) + ["PUID", "PGID"]


def clean_env(**kw):
    """os.environ without any CAMWALL_* config variable, plus kw."""
    env = {k: v for k, v in os.environ.items() if k not in ENV_VARS}
    env.update(kw)
    return mock.patch.dict(os.environ, env, clear=True)


def entrypoint():
    spec = importlib.util.spec_from_file_location("camwall_entrypoint_env", os.path.join(HERE, "..", "entrypoint.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class EnvConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "config.toml")

    def write(self, text):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_missing_file_is_defaults(self):
        with clean_env():
            cfg = streamer.load_config(self.path)
        self.assertEqual(cfg["server"], {"web_port": 8080, "signalling_port": 8443, "hint_port": 8445})
        self.assertEqual(cfg["cameras"], [])

    def test_env_ports_win_over_file(self):
        self.write("[server]\nweb_port = 9000\nsignalling_port = 9001\nhint_port = 9002\n")
        env = {"CAMWALL_WEB_PORT": "18080", "CAMWALL_HINT_PORT": " 18445 ", "CAMWALL_SIGNALLING_PORT": ""}
        cfg = streamer.load_config(self.path, environ=env)
        # empty variable = not set: the file's value stays
        self.assertEqual(cfg["server"], {"web_port": 18080, "signalling_port": 9001, "hint_port": 18445})

    def test_env_ports_without_file(self):
        cfg = streamer.load_config(self.path, environ={"CAMWALL_SIGNALLING_PORT": "9443"})
        self.assertEqual(cfg["server"]["signalling_port"], 9443)

    def test_bad_env_port_is_an_error(self):
        for bad in ("x", "0", "70000", "-1", "80.5"):
            with self.assertRaises(streamer.ConfigError, msg=bad):
                streamer.load_config(self.path, environ={"CAMWALL_WEB_PORT": bad})

    def test_invalid_toml_still_fatal(self):
        self.write('[admin]\npassword = "unterminated\n')
        with self.assertRaises(streamer.ConfigError):
            streamer.load_config(self.path, environ={"CAMWALL_ADMIN_PASSWORD": "pw"})
        with clean_env(CAMWALL_ADMIN_PASSWORD="pw"):
            self.assertEqual(streamer.main(["--config", self.path, "--data", self.tmp.name, "--check-config"]), 2)

    def test_check_config_without_file(self):
        with clean_env():
            self.assertEqual(streamer.main(["--config", self.path, "--data", self.tmp.name, "--check-config"]), 0)

    def test_admin_precedence(self):
        self.write('[admin]\nusername = "fileuser"\npassword = "filepw"\n')
        raw, exists = camwall_config.load(self.path, {})
        self.assertTrue(exists)
        self.assertEqual(raw["admin"], {"username": "fileuser", "password": "filepw"})
        raw, _ = camwall_config.load(self.path, {"CAMWALL_ADMIN_PASSWORD": "envpw", "CAMWALL_ADMIN_USER": "   "})
        self.assertEqual(raw["admin"], {"username": "fileuser", "password": "envpw"})
        raw, _ = camwall_config.load(self.path + ".missing", {"CAMWALL_ADMIN_USER": "boss"})
        self.assertEqual(raw["admin"], {"username": "boss"})
        raw, _ = camwall_config.load(self.path, {"CAMWALL_SIGNALLING_URL": " wss://x/signalling "})
        self.assertEqual(raw["server"]["signalling_url"], "wss://x/signalling")

    def test_password_source(self):
        src = camwall_config.password_source
        self.assertEqual(src(self.path, {}), "env")                        # no file: use the environment
        self.write('[admin]\nusername = "a"\npassword = "change-me"\n')
        self.assertEqual(src(self.path, {}), "file")
        self.assertEqual(src(self.path, {"CAMWALL_ADMIN_PASSWORD": "x"}), "env")
        self.assertEqual(src(self.path, {"CAMWALL_ADMIN_PASSWORD": ""}), "file")
        self.write("[server]\nweb_port = 8080\n")                           # file without a password line
        self.assertEqual(src(self.path, {}), "env")
        self.write("not toml [")
        self.assertEqual(src(self.path, {}), "file")


class Entrypoint(unittest.TestCase):
    PW = namedtuple("PW", "pw_uid pw_gid pw_dir")(1000, 1000, "/home/camwall")

    def test_read_config_missing_and_env(self):
        mod = entrypoint()
        with tempfile.TemporaryDirectory() as d, clean_env(CAMWALL_WEB_PORT="8090"):
            cfg = mod.read_config(os.path.join(d, "nope.toml"))
        self.assertEqual(camwall_config.validated_server(cfg)["web_port"], 8090)

    def test_main_rejects_invalid_toml_and_bad_port(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.toml")
            with open(p, "w") as f:
                f.write("[admin\n")
            mod = entrypoint()
            mod.CONFIG = p
            with clean_env():
                self.assertEqual(mod.main(), 2)
            mod.CONFIG = os.path.join(d, "missing.toml")
            with clean_env(CAMWALL_SIGNALLING_PORT="nope"):
                self.assertEqual(mod.main(), 2)

    def test_run_as(self):
        mod = entrypoint()
        self.assertEqual(mod.run_as(self.PW, {}), (1000, 1000, "/home/camwall"))
        self.assertEqual(mod.run_as(self.PW, {"PUID": "99", "PGID": "100"}), (99, 100, "/home/camwall"))
        self.assertEqual(mod.run_as(self.PW, {"PUID": "", "PGID": "100"}), (1000, 100, "/home/camwall"))
        for bad in ({"PUID": "nobody"}, {"PGID": "-5"}):
            with self.assertRaises(camwall_config.ConfigError):
                mod.run_as(self.PW, bad)


if __name__ == "__main__":
    unittest.main()
