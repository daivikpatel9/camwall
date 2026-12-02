"""Camwall audio: a sound library and one audio player per screen.

Players:  dev_<device id>   one registered /device screen
          profile_<name>    every /d/<name> (permanent link) viewer of a profile
Commands go to the screens currently connected, once, as an SSE event
("event: audio") on the stream each screen already holds; they are never
replayed on reconnect. Screens report their state back.
"""
import collections
import json
import math
import os
import re
import struct
import threading
import time
import wave

SOUND_FILE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,60}\.(mp3|wav|ogg|m4a|aac)$")
SOUND_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,40}$")
MIME = {"mp3": "audio/mpeg", "wav": "audio/wav", "ogg": "audio/ogg", "m4a": "audio/mp4", "aac": "audio/aac"}
MAX_SOUND = 10 * 1024 * 1024
STATES = ("idle", "playing", "paused", "blocked")
CMDS = ("play", "stop", "pause", "resume", "volume")


def sniff(data):
    """Audio type from magic bytes, or None."""
    if len(data) < 12:
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:4] == b"OggS":
        return "ogg"
    if data[4:8] == b"ftyp":
        return "m4a"
    if data[:3] == b"ID3" or (data[0] == 0xFF and data[1] & 0xE0 == 0xE0 and data[1] & 0x06 != 0):
        return "mp3"
    if data[0] == 0xFF and data[1] & 0xF6 == 0xF0:   # ADTS AAC
        return "aac"
    return None


def _write_private(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _tone(path, notes, rate=22050, volume=0.5):
    """Write a 16-bit mono WAV of (frequency Hz, seconds) notes with soft decay."""
    frames = bytearray()
    for freq, dur in notes:
        n = int(rate * dur)
        for i in range(n):
            t = i / rate
            env = min(1.0, i / (rate * 0.005)) * math.exp(-3.0 * t / max(dur, 0.01))
            v = 0.0 if freq == 0 else math.sin(2 * math.pi * freq * t) + 0.3 * math.sin(4 * math.pi * freq * t)
            frames += struct.pack("<h", int(max(-1, min(1, v * env * volume / 1.3)) * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


DEFAULT_TONES = [
    ("chime", "Chime", [(1046.5, 0.25), (1318.5, 0.25), (1568.0, 0.6)]),
    ("ding_dong", "Ding-dong", [(1318.5, 0.55), (1046.5, 0.9)]),
    ("alert", "Alert", [(880, 0.15), (0, 0.05), (880, 0.15), (0, 0.05), (880, 0.15), (0, 0.05), (1175, 0.4)]),
    ("beep", "Beep", [(1000, 0.2)]),
]


class SoundLibrary:
    def __init__(self, data_dir, log=print):
        self.dir = data_dir / "sounds"
        self.index_path = data_dir / "sounds.json"
        self.log = log
        self.lock = threading.Lock()
        self.sounds = {}   # id -> {id, name, file, volume}

    def load(self):
        first = not self.index_path.exists()
        if not first:
            try:
                raw = json.loads(self.index_path.read_text(encoding="utf-8"))
                for s in raw if isinstance(raw, list) else []:
                    if (isinstance(s, dict) and SOUND_ID.match(str(s.get("id", ""))) and SOUND_FILE.match(str(s.get("file", "")))
                            and (self.dir / s["file"]).is_file()):
                        self.sounds[s["id"]] = {"id": s["id"], "name": str(s.get("name") or s["id"])[:60],
                                                "file": s["file"], "volume": s.get("volume")}
            except (OSError, ValueError) as e:
                self.log(f"sounds: {self.index_path.name} unreadable ({e}); starting empty")
        if first:
            self.dir.mkdir(parents=True, exist_ok=True)
            for sid, name, notes in DEFAULT_TONES:
                try:
                    _tone(self.dir / f"{sid}.wav", notes)
                    self.sounds[sid] = {"id": sid, "name": name, "file": f"{sid}.wav", "volume": None}
                except OSError as e:
                    self.log(f"sounds: could not create {sid}: {e}")
            self._save()
            self.log("sounds: created the default tones")

    def _save(self):
        _write_private(self.index_path, list(self.sounds.values()))

    def public(self, s):
        return {"id": s["id"], "name": s["name"], "url": "/sounds/" + s["file"], "volume": s["volume"],
                "type": s["file"].rsplit(".", 1)[1]}

    def listing(self):
        with self.lock:
            return [self.public(s) for s in self.sounds.values()]

    def get(self, sid):
        with self.lock:
            s = self.sounds.get(sid)
            return dict(s) if s else None

    def _slug(self, name):
        base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:36] or "sound"
        if not base[0].isalnum():
            base = "s" + base
        sid, n = base, 2
        while sid in self.sounds:
            sid = f"{base}_{n}"
            n += 1
        return sid

    def add(self, name, data, volume=None):
        if not isinstance(name, str) or not name.strip() or len(name) > 60:
            raise ValueError("name must be 1-60 characters")
        if len(data) > MAX_SOUND:
            raise ValueError("file is larger than 10 MB")
        kind = sniff(data)
        if not kind:
            raise ValueError("not an MP3, WAV, OGG or M4A/AAC file")
        vol = self._volume(volume)
        with self.lock:
            sid = self._slug(name.strip())
            fname = f"{sid}.{kind}"        # generated; the client's file name is never used
            self.dir.mkdir(parents=True, exist_ok=True)
            tmp = self.dir / f".{fname}.tmp"
            tmp.write_bytes(data)
            os.replace(tmp, self.dir / fname)
            self.sounds[sid] = {"id": sid, "name": name.strip(), "file": fname, "volume": vol}
            self._save()
            return self.public(self.sounds[sid])

    @staticmethod
    def _volume(v):
        if v in (None, ""):
            return None
        try:
            f = float(v)
        except (TypeError, ValueError):
            raise ValueError("volume must be 0..1")
        if not 0 <= f <= 1:
            raise ValueError("volume must be 0..1")
        return round(f, 3)

    def update(self, sid, data):
        with self.lock:
            s = self.sounds.get(sid)
            if not s:
                raise LookupError("no such sound")
            if "name" in data:
                n = data["name"]
                if not isinstance(n, str) or not n.strip() or len(n) > 60:
                    raise ValueError("name must be 1-60 characters")
                s["name"] = n.strip()
            if "volume" in data:
                s["volume"] = self._volume(data["volume"])
            self._save()
            return self.public(s)

    def delete(self, sid):
        with self.lock:
            s = self.sounds.pop(sid, None)
            if not s:
                return False
            try:
                (self.dir / s["file"]).unlink()
            except OSError:
                pass
            self._save()
            return True

    def serve(self, handler, fname):
        """Send /sounds/<file> with Range support."""
        if not SOUND_FILE.match(fname):
            return handler.send_json({"error": "not found"}, 404)
        path = self.dir / fname
        try:
            size = path.stat().st_size
        except OSError:
            return handler.send_json({"error": "not found"}, 404)
        start, end, status = 0, size - 1, 200
        rng = handler.headers.get("Range") or ""
        m = re.match(r"^bytes=(\d*)-(\d*)$", rng.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                handler.send_response(416)
                handler.send_header("Content-Range", f"bytes */{size}")
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
            status = 206
        with open(path, "rb") as f:
            f.seek(start)
            body = f.read(end - start + 1)
        handler.send_response(status)
        handler.send_header("Content-Type", MIME[fname.rsplit(".", 1)[1]])
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Cache-Control", "public, max-age=3600")
        if status == 206:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        handler.end_headers()
        handler.wfile.write(body)


class Subscriber:
    """One connected screen: a device stream ("device", id) or a permanent-link
    viewer's profile stream ("profile", name)."""

    def __init__(self, kind, key, cond):
        self.kind, self.key, self.cond = kind, key, cond
        self.queue = collections.deque()

    @property
    def player(self):
        return ("dev_" if self.kind == "device" else "profile_") + self.key


class AudioHub:
    def __init__(self, core, log=print):
        self.core = core
        self.log = log
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)   # wakes /api/audio/events streams
        self.version = 0
        self.subs = []
        self.seq = 0
        self.state = {}    # player id -> {state, media, position, duration, error, at}
        self.prefs = {}    # player id -> {volume, muted}  (persisted)
        self.path = core.DATA / "audio.json"

    def load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        vol = v.get("volume", 1.0)
                        self.prefs[k] = {"volume": float(vol) if isinstance(vol, (int, float)) and 0 <= vol <= 1 else 1.0,
                                         "muted": bool(v.get("muted"))}
        except (OSError, ValueError):
            pass

    # ---------------------------------------------------------- players
    def players(self):
        """All players: one per registered device, one per profile."""
        out = []
        for d in self.core.DEVICES.listing():
            out.append(("dev_" + d["id"], d.get("name") or "Screen " + d.get("code", ""), "device"))
        for n in self.core.saved_displays():
            out.append(("profile_" + n, n, "profile"))
        return out

    def _changed_locked(self):
        self.version += 1
        self.cond.notify_all()

    def poke(self):
        """Something else changed (device forgotten, profile deleted): wake
        /api/audio/events so it can send updates and removals."""
        with self.lock:
            self._changed_locked()

    def changed(self):
        with self.lock:
            self._changed_locked()
        self.core.emit()

    def player_obj(self, pid, name=None, kind=None):
        with self.lock:
            online = any(s.player == pid for s in self.subs)
            st = dict(self.state.get(pid) or {})
            pref = self.prefs.get(pid, {"volume": 1.0, "muted": False})
        if name is None:
            for p, n, k in self.players():
                if p == pid:
                    name, kind = n, k
                    break
        return {"id": pid, "name": name or pid, "kind": kind or ("device" if pid.startswith("dev_") else "profile"),
                "online": online, "state": (st.get("state") or "idle") if online else "offline",
                "volume": pref["volume"], "muted": pref["muted"], "media": st.get("media"),
                "position": st.get("position"), "duration": st.get("duration"),
                "position_at": st.get("position_at")}

    def listing(self):
        players = self.players()
        ids = {p for p, _, _ in players}
        with self.lock:   # players that no longer exist (profile deleted, device forgotten)
            for gone in [k for k in self.state if k not in ids]:
                del self.state[gone]
        return [self.player_obj(p, n, k) for p, n, k in players]

    def exists(self, pid):
        return pid == "all" or any(p == pid for p, _, _ in self.players())

    # ---------------------------------------------------------- subscribers
    def subscribe(self, kind, key, cond):
        s = Subscriber(kind, key, cond)
        with self.lock:
            self.subs.append(s)
            self._changed_locked()
        self.core.emit()
        return s

    def unsubscribe(self, s):
        with self.lock:
            if s in self.subs:
                self.subs.remove(s)
            gone = not any(x.player == s.player for x in self.subs)
            self._changed_locked()
        if gone:
            # Forget the player's state once no screen is left, a few seconds
            # later: a reloading page may report before its new stream is
            # registered, and that report must survive the old stream closing.
            t = threading.Timer(5.0, self._forget_if_gone, (s.player,))
            t.daemon = True
            t.start()
        self.core.emit()

    def _forget_if_gone(self, player):
        with self.lock:
            if any(x.player == player for x in self.subs):
                return
            self.state.pop(player, None)
            self._changed_locked()
        self.core.emit()

    def _deliver(self, match, cmd):
        """Queue cmd for matching connected screens; returns how many."""
        with self.lock:
            self.seq += 1
            cmd = dict(cmd, seq=self.seq)
            targets = [s for s in self.subs if match(s)]
            for s in targets:
                s.queue.append(cmd)
        for s in targets:
            with s.cond:
                s.cond.notify_all()
        return len(targets)

    # ---------------------------------------------------------- commands
    def resolve(self, params, sounds):
        """(url, title, sound id, volume factor) from play params; ValueError if bad."""
        sid = params.get("sound")
        if sid:
            s = sounds.get(str(sid))
            if not s:
                raise LookupError(f"no sound {sid}")
            return "/sounds/" + s["file"], params.get("title") or s["name"], s["id"], s["volume"]
        url = params.get("url")
        if not isinstance(url, str) or not url.strip():
            raise ValueError("give url or sound")
        url = url.strip()
        if not (url.startswith(("http://", "https://")) or re.match(r"^/sounds/[A-Za-z0-9_.-]+$", url)):
            raise ValueError("url must be http(s):// or /sounds/<file>")
        if len(url) > 2048:
            raise ValueError("url too long")
        return url, params.get("title") or url.rsplit("/", 1)[-1][:80], None, None

    def command(self, pid, cmd, params=None, sounds=None):
        """Send a command to a player (or "all"). Returns {"ok", "delivered"}."""
        params = params or {}
        if cmd not in CMDS:
            raise ValueError("unknown command")
        if not self.exists(pid):
            raise LookupError(f"no player {pid}")
        if cmd == "volume":
            return self.set_volume(pid, params)
        pids = [p for p, _, _ in self.players()] if pid == "all" else [pid]
        delivered = 0
        blocked_all = True
        for p in pids:
            out = {"cmd": cmd}
            media = None
            if cmd == "play":
                url, title, sid, svol = self.resolve(params, sounds)
                pref = self.prefs.get(p, {"volume": 1.0, "muted": False})
                vol = params.get("volume")
                try:
                    vol = float(vol) if vol not in (None, "") else (svol if svol is not None else 1.0)
                except (TypeError, ValueError):
                    raise ValueError("volume must be 0..1")
                if not 0 <= vol <= 1:
                    raise ValueError("volume must be 0..1")
                loop = params.get("loop")
                loop = loop is True or str(loop).lower() in ("1", "true", "yes")
                announce = params.get("announce")
                announce = announce is True or str(announce).lower() in ("1", "true", "yes")
                out.update(url=url, title=title, volume=round(vol * pref["volume"], 3), muted=pref["muted"],
                           loop=loop, announce=announce)
                media = {"title": title, "url": url, "sound": sid}
            with self.lock:
                prev = (self.state.get(p) or {}).get("state")   # screens report idle/blocked on load
            n = self._deliver(lambda s, p=p: s.player == p, out)
            delivered += n
            if not n:
                continue        # nobody received it: the player's state must not change
            if prev != "blocked":
                blocked_all = False
            with self.lock:
                if cmd == "play":
                    self.state[p] = {"state": "blocked" if prev == "blocked" else "playing", "media": media,
                                     "position": 0, "duration": None, "position_at": time.time(), "at": time.time()}
                elif cmd == "stop" and p in self.state:
                    self.state[p].update(state="idle", media=None, position=None, duration=None)
        self.changed()
        reason = None
        if cmd == "play":
            reason = "offline" if delivered == 0 else ("blocked" if blocked_all else None)
        return {"ok": True, "delivered": delivered, "reason": reason}

    def set_volume(self, pid, params):
        pids = [p for p, _, _ in self.players()] if pid == "all" else [pid]
        vol, muted = params.get("volume"), params.get("muted")
        if vol in (None, "") and muted in (None, ""):
            raise ValueError("give volume and/or muted")
        if vol not in (None, ""):
            try:
                vol = float(vol)
            except (TypeError, ValueError):
                raise ValueError("volume must be 0..1")
            if not 0 <= vol <= 1:
                raise ValueError("volume must be 0..1")
        if muted not in (None, ""):
            muted = muted is True or str(muted).lower() in ("1", "true", "yes", "on")
        delivered = 0
        with self.lock:
            for p in pids:
                pref = self.prefs.setdefault(p, {"volume": 1.0, "muted": False})
                if vol not in (None, ""):
                    pref["volume"] = round(vol, 3)
                if muted not in (None, ""):
                    pref["muted"] = muted
            _write_private(self.path, self.prefs)
            prefs = {p: dict(self.prefs[p]) for p in pids}
        for p in pids:
            delivered += self._deliver(lambda s, p=p: s.player == p,
                                       {"cmd": "volume", "volume": prefs[p]["volume"], "muted": prefs[p]["muted"]})
        self.changed()
        return {"ok": True, "delivered": delivered}

    def play_on_display(self, name, params, sounds):
        """Popup sound: every screen showing profile `name` (its permanent-link
        viewers and the devices bound to it)."""
        bound = {d["id"] for d in self.core.DEVICES.listing() if d.get("display") == name}
        try:
            url, title, sid, svol = self.resolve(params, sounds)
        except (ValueError, LookupError):
            return 0
        out = {"cmd": "play", "url": url, "title": title, "loop": False}

        def match(s):
            return (s.kind == "profile" and s.key == name) or (s.kind == "device" and s.key in bound)
        with self.lock:
            targets = [s for s in self.subs if match(s)]
            self.seq += 1
            for s in targets:
                pref = self.prefs.get(s.player, {"volume": 1.0, "muted": False})
                s.queue.append(dict(out, seq=self.seq, volume=round((svol if svol is not None else 1.0) * pref["volume"], 3),
                                    muted=pref["muted"]))
        for s in targets:
            with s.cond:
                s.cond.notify_all()
        return len(targets)

    def report(self, pid, data):
        if not isinstance(data, dict):
            raise ValueError("body must be an object")
        st = data.get("state")
        if st not in STATES:
            raise ValueError("state must be one of " + ", ".join(STATES))
        with self.lock:
            cur = self.state.setdefault(pid, {})
            cur["state"] = st
            for k in ("position", "duration"):
                v = data.get(k)
                cur[k] = round(float(v), 2) if isinstance(v, (int, float)) and v == v and v >= 0 and v != float("inf") else None
            pa = data.get("position_at")
            cur["position_at"] = round(float(pa), 3) if isinstance(pa, (int, float)) and pa > 0 else time.time()
            if st in ("playing", "paused") and isinstance(data.get("url"), str) and data["url"]:
                url = data["url"][:2048]
                media = cur.get("media") or {}
                if media.get("url") != url:   # e.g. the item restored after an announcement
                    cur["media"] = {"title": str(data.get("title") or url.rsplit("/", 1)[-1])[:120], "url": url, "sound": None}
            if st == "idle" and data.get("ended"):
                cur["media"] = None
            if isinstance(data.get("error"), str):
                cur["error"] = data["error"][:200]
            cur["at"] = time.time()
        self.changed()
        return self.player_obj(pid)
