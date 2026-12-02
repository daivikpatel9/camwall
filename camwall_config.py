"""The admin login and ports, from the environment and/or config.toml (stdlib only).

Shared by entrypoint.py, web/server.py and streamer/streamer.py, so all
three processes see the same effective values. Precedence for each value:
an environment variable that is set and non-empty, then the config file,
then the default.

    CAMWALL_ADMIN_USER        [admin]  username         admin
    CAMWALL_ADMIN_PASSWORD    [admin]  password         (empty: admin pages open)
    CAMWALL_WEB_PORT          [server] web_port         8080
    CAMWALL_SIGNALLING_PORT   [server] signalling_port  8443
    CAMWALL_HINT_PORT         [server] hint_port        8445
    CAMWALL_SIGNALLING_URL    [server] signalling_url   ""

The config file is optional: a missing file means "environment and
defaults". A file that exists but is not valid TOML raises ConfigError, so
a typo never silently leaves the admin pages open.
"""
import os
import tomllib

ADMIN_ENV = {"username": "CAMWALL_ADMIN_USER", "password": "CAMWALL_ADMIN_PASSWORD"}
SERVER_ENV = {"web_port": "CAMWALL_WEB_PORT", "signalling_port": "CAMWALL_SIGNALLING_PORT",
              "hint_port": "CAMWALL_HINT_PORT", "signalling_url": "CAMWALL_SIGNALLING_URL"}
PORTS = {"web_port": 8080, "signalling_port": 8443, "hint_port": 8445}


class ConfigError(ValueError):
    pass


def env_value(name, environ=None):
    """The variable's value if it is set and not blank, else None."""
    v = (os.environ if environ is None else environ).get(name)
    return v if v is not None and v.strip() else None


def read_file(path):
    """(raw dict, exists). Missing file -> ({}, False); invalid -> ConfigError."""
    try:
        with open(path, "rb") as f:
            # utf-8-sig: Windows editors may save the file with a byte-order mark
            return tomllib.loads(f.read().decode("utf-8-sig")), True
    except FileNotFoundError:
        return {}, False
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"{path} is not valid TOML: {e}")


def apply_env(raw, environ=None):
    """A copy of the parsed config with [admin] and [server] overridden by the
    environment. Ports from the environment are validated here; ports from the
    file are checked by validated_server()."""
    out = dict(raw or {})
    for table, names in (("admin", ADMIN_ENV), ("server", SERVER_ENV)):
        cur = out.get(table, {})
        if not isinstance(cur, dict):
            raise ConfigError(f"[{table}] must be a table")
        cur = dict(cur)
        for key, var in names.items():
            v = env_value(var, environ)
            if v is None:
                continue
            if key in PORTS:
                try:
                    p = int(v.strip())
                except ValueError:
                    p = 0
                if not 0 < p < 65536:
                    raise ConfigError(f"{var} must be a port number (1-65535), not {v!r}")
                cur[key] = p
            elif key == "password":
                cur[key] = v
            else:
                cur[key] = v.strip()
        out[table] = cur
    return out


def validated_server(raw):
    """{web_port, signalling_port, hint_port} from an apply_env() result, checked."""
    srv = raw.get("server", {})
    if not isinstance(srv, dict):
        raise ConfigError("[server] must be a table")
    out = {}
    for k, d in PORTS.items():
        v = srv.get(k, d)
        if isinstance(v, bool) or not isinstance(v, int) or not (0 < v < 65536):
            raise ConfigError(f"[server] {k} must be a port number")
        out[k] = v
    return out


def load(path, environ=None):
    """(effective config, file exists). Raises ConfigError for an invalid file
    or an invalid port in the environment."""
    raw, exists = read_file(path)
    return apply_env(raw, environ), exists


def password_source(path, environ=None):
    """Where the admin password is (or should be) set: "env" or "file".

    "env" when CAMWALL_ADMIN_PASSWORD is set, or when there is no config file
    (or it has no [admin] password line): then the environment is the way to
    set it. "file" only when the config file has a password entry."""
    if env_value(ADMIN_ENV["password"], environ) is not None:
        return "env"
    try:
        raw, exists = read_file(path)
    except ConfigError:
        return "file"
    admin = raw.get("admin") if exists else None
    return "file" if isinstance(admin, dict) and "password" in admin else "env"
