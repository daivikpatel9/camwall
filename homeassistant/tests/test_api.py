"""Tests for custom_components/camwall/api.py against a fake camwall server.

Loads api.py by path so it runs with only aiohttp + pytest-asyncio installed.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sys

import aiohttp
import pytest
from aiohttp import web

API_PATH = os.environ.get(
    "CAMWALL_API",
    os.path.join(os.path.dirname(__file__), "..", "custom_components", "camwall", "api.py"),
)
spec = importlib.util.spec_from_file_location("camwall_api", API_PATH)
api = importlib.util.module_from_spec(spec)
sys.modules["camwall_api"] = api
spec.loader.exec_module(api)

KEY = "s3cret"

PLAYERS = [
    {
        "id": "dev_kitchen",
        "name": "Kitchen",
        "kind": "device",
        "online": True,
        "state": "playing",
        "volume": 0.5,
        "muted": False,
        "media": {"title": "Chime", "url": "/sounds/chime.mp3", "sound": "chime"},
        "position": 1.5,
        "duration": 3,
    },
    {
        "id": "profile_Hall way",
        "name": "Hall way",
        "kind": "profile",
        "online": False,
        "state": "offline",
        "volume": 1,
        "muted": True,
        "media": None,
        "position": None,
        "duration": None,
    },
]


class FakeCamwall:
    def __init__(self, key: str | None = None) -> None:
        self.key = key
        self.requests: list[tuple[str, str, dict | None, dict]] = []
        self.sse_connections = 0
        self.sse_scripts: list[list[bytes]] = []
        self.app = web.Application(middlewares=[self.auth])
        self.app.router.add_get("/api/audio/players", self.players)
        self.app.router.add_post("/api/audio/players/{id}/{action}", self.action)
        self.app.router.add_get("/api/audio/events", self.events)
        self.app.router.add_get("/api/sounds", self.sounds)
        self.app.router.add_get("/api/info", self.info)
        self.play_answer = {"ok": True, "delivered": 1, "reason": None}

    @web.middleware
    async def auth(self, request, handler):
        if self.key and request.headers.get("X-Camwall-Key") != self.key:
            return web.json_response({"error": "unauthorized"}, status=401)
        return await handler(request)

    async def players(self, request):
        return web.json_response({"players": PLAYERS})

    async def sounds(self, request):
        return web.json_response(
            {"sounds": [{"id": "chime", "name": "Chime", "url": "/sounds/chime.mp3", "volume": None}]}
        )

    async def info(self, request):
        return web.json_response({"server_id": "abcdef0123456789abcdef01", "name": "Camwall", "version": "2026.12"})

    async def action(self, request):
        if request.match_info["id"] not in {p["id"] for p in PLAYERS}:
            return web.json_response({"error": "no player"}, status=404)
        body = await request.read()
        payload = json.loads(body) if body else None
        self.requests.append(
            (request.match_info["id"], request.match_info["action"], payload, dict(request.headers))
        )
        if request.match_info["action"] == "play":
            return web.json_response(self.play_answer)
        return web.json_response({"ok": True})

    async def events(self, request):
        self.sse_connections += 1
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        script = self.sse_scripts.pop(0) if self.sse_scripts else []
        for chunk in script:
            if chunk == b"<sleep>":
                await asyncio.sleep(0.05)
                continue
            await resp.write(chunk)
        await resp.write_eof()
        return resp


@pytest.fixture
async def server():
    fake = FakeCamwall()
    runner = web.AppRunner(fake.app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    fake.port = port
    yield fake
    await runner.cleanup()


@pytest.fixture
async def session():
    async with aiohttp.ClientSession() as s:
        yield s


async def test_get_players(server, session):
    client = api.CamwallClient(session, "127.0.0.1", server.port)
    players = await client.get_players()
    assert [p.id for p in players] == ["dev_kitchen", "profile_Hall way"]
    k = players[0]
    assert k.state == "playing" and k.volume == 0.5 and k.media.sound == "chime"
    assert k.position == 1.5 and k.duration == 3.0
    assert players[1].media is None and players[1].muted is True and not players[1].online


async def test_get_sounds(server, session):
    client = api.CamwallClient(session, "127.0.0.1", server.port)
    sounds = await client.get_sounds()
    assert sounds == [api.CamwallSound("chime", "Chime", "/sounds/chime.mp3", None)]


async def test_commands_and_key_header(server, session):
    server.key = KEY
    client = api.CamwallClient(session, "127.0.0.1", server.port, KEY)
    res = await client.play("profile_Hall way", url="http://ha:8123/x.mp3", title="T", volume=1.7, loop=False)
    assert res == api.CamwallPlayResult(1, None)
    await client.play("dev_kitchen", sound="chime")
    await client.stop("dev_kitchen")
    await client.pause("dev_kitchen")
    await client.resume("dev_kitchen")
    await client.set_volume("dev_kitchen", volume=0.25)
    await client.set_volume("dev_kitchen", muted=True)
    got = [(r[0], r[1], r[2]) for r in server.requests]
    assert got == [
        ("profile_Hall way", "play", {"url": "http://ha:8123/x.mp3", "title": "T", "volume": 1.0, "loop": False}),
        ("dev_kitchen", "play", {"sound": "chime"}),
        ("dev_kitchen", "stop", None),
        ("dev_kitchen", "pause", None),
        ("dev_kitchen", "resume", None),
        ("dev_kitchen", "volume", {"volume": 0.25}),
        ("dev_kitchen", "volume", {"muted": True}),
    ]
    assert all(r[3].get("X-Camwall-Key") == KEY for r in server.requests)


async def test_no_key_header_when_unset(server, session):
    client = api.CamwallClient(session, "127.0.0.1", server.port, "")
    await client.stop("dev_kitchen")
    assert "X-Camwall-Key" not in server.requests[0][3]


async def test_401(server, session):
    server.key = KEY
    for key in (None, "wrong"):
        client = api.CamwallClient(session, "127.0.0.1", server.port, key)
        with pytest.raises(api.CamwallAuthError):
            await client.get_players()
        with pytest.raises(api.CamwallAuthError):
            await client.stop("dev_kitchen")
        with pytest.raises(api.CamwallAuthError):
            await client.stream_events(lambda p: None)


async def test_cannot_connect(session):
    client = api.CamwallClient(session, "127.0.0.1", 1)
    with pytest.raises(api.CamwallConnectionError):
        await client.get_players()


async def test_bad_json(session):
    async def handler(request):
        return web.Response(text="<html>nope</html>")

    app = web.Application()
    app.router.add_get("/api/audio/players", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        with pytest.raises(api.CamwallConnectionError):
            await api.CamwallClient(session, "127.0.0.1", port).get_players()
    finally:
        await runner.cleanup()


def test_sse_parser_partial_lines_pings_crlf():
    p = api.SSEParser()
    obj = json.dumps(PLAYERS[0]).encode()
    stream = b"\xef\xbb\xbf: ping\n\n" + b"data: " + obj + b"\r\n\r\n" + b": ping\r" + b"data:" + obj + b"\r\r"
    stream += "data: {\"id\":\"dev_é\",\"name\":\"Café\"}\n\n".encode()
    out = []
    # Feed one byte at a time: splits lines, CRLF pairs and UTF-8 sequences.
    for i in range(len(stream)):
        out.extend(p.feed(stream[i : i + 1]))
    assert len(out) == 3
    assert json.loads(out[0])["id"] == "dev_kitchen"
    assert json.loads(out[1])["id"] == "dev_kitchen"
    assert json.loads(out[2])["name"] == "Café"


def test_sse_parser_multiline_and_incomplete():
    p = api.SSEParser()
    assert p.feed(b"data: {\"id\": \"a\",\ndata: \"name\": \"A\"}\n") == []
    assert p.feed(b"\n") == ['{"id": "a",\n"name": "A"}']
    assert [x.id for x in api.parse_event_players('{"id": "a",\n"name": "A"}')] == ["a"]
    # Two objects in one event (one per data line) still parse.
    assert [x.id for x in api.parse_event_players('{"id":"a"}\n{"id":"b"}')] == ["a", "b"]
    assert api.parse_event_players("garbage") == []
    # An unterminated event is not dispatched.
    assert p.feed(b"data: {\"id\":\"x\"}\n") == []


async def test_stream_events(server, session):
    obj = json.dumps(PLAYERS[0]).encode()
    server.sse_scripts.append(
        [b": ping\n\n", b"data: " + obj[:10], b"<sleep>", obj[10:] + b"\n", b"\n", b"data: not json\n\n"]
    )
    got = []
    connected = []
    client = api.CamwallClient(session, "127.0.0.1", server.port)
    await client.stream_events(got.append, lambda: connected.append(True))
    assert connected == [True]
    assert [p.id for p in got] == ["dev_kitchen"]


async def test_run_event_stream_reconnects(server, session):
    a = json.dumps({**PLAYERS[0], "state": "paused"}).encode()
    b = json.dumps({**PLAYERS[0], "state": "idle"}).encode()
    server.sse_scripts += [[b"data: " + a + b"\n\n"], [b"data: " + b + b"\n\n"]]
    got: list = []
    events: list = []
    client = api.CamwallClient(session, "127.0.0.1", server.port)

    task = asyncio.create_task(
        client.run_event_stream(
            got.append,
            on_connected=lambda: events.append("up"),
            on_disconnected=lambda err: events.append("down"),
            min_backoff=0.01,
            max_backoff=0.02,
        )
    )
    for _ in range(200):
        if len(got) >= 2:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [p.state for p in got[:2]] == ["paused", "idle"]
    assert server.sse_connections >= 2
    assert events[:4] == ["up", "down", "up", "down"]


async def test_run_event_stream_stops_on_401(server, session):
    server.key = KEY
    client = api.CamwallClient(session, "127.0.0.1", server.port, "bad")
    with pytest.raises(api.CamwallAuthError):
        await asyncio.wait_for(client.run_event_stream(lambda p: None, min_backoff=0.01), 5)


async def test_run_event_stream_retries_when_down(session):
    client = api.CamwallClient(session, "127.0.0.1", 1)
    errors = []
    task = asyncio.create_task(
        client.run_event_stream(lambda p: None, on_disconnected=errors.append, min_backoff=0.01, max_backoff=0.02)
    )
    # Windows takes ~2 s to report "connection refused", so allow time.
    for _ in range(1500):
        if len(errors) >= 3:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(errors) >= 3 and all(isinstance(e, api.CamwallConnectionError) for e in errors)


def test_base_url_ipv6_and_quoting():
    c = api.CamwallClient(None, "fe80::1", 8080)
    assert c.base_url == "http://[fe80::1]:8080"
    assert c.player_url("profile_a/b c", "play").endswith("/api/audio/players/profile_a%2Fb%20c/play")


async def test_info_check_key_reasons(server, session):
    client = api.CamwallClient(session, "127.0.0.1", server.port)
    info = await client.get_info()
    assert info == api.CamwallInfo("abcdef0123456789abcdef01", "Camwall", "2026.12")
    await client.check_key()  # 404 for the probe id means the key is fine
    server.key = KEY
    with pytest.raises(api.CamwallAuthError):
        await client.check_key()
    await api.CamwallClient(session, "127.0.0.1", server.port, KEY).check_key()
    server.key = None
    server.play_answer = {"ok": True, "delivered": 0, "reason": "offline"}
    assert await client.play("dev_kitchen", sound="x", announce=True) == api.CamwallPlayResult(0, "offline")
    assert server.requests[-1][2] == {"sound": "x", "announce": True}
    server.play_answer = {"ok": True, "delivered": 0}
    assert (await client.play("dev_kitchen", sound="x")).reason == "offline"
    with pytest.raises(api.CamwallNotFoundError):
        await client.play("dev_nope", sound="x")


async def test_info_missing_on_old_server(session):
    app = web.Application()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        assert await api.CamwallClient(session, "127.0.0.1", port).get_info() is None
    finally:
        await runner.cleanup()


def test_removed_event_and_position_at():
    removed = api.parse_event_players('{"id": "profile_x", "removed": true}')
    assert removed[0].removed and removed[0].id == "profile_x"
    p = api.CamwallPlayer.from_dict({**PLAYERS[0], "position_at": 1767225600.5})
    assert p.position_at == 1767225600.5 and not p.removed
