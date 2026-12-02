"""Helpers for tests against a real camwall server.

FakeScreen behaves like a wall screen showing a profile's permanent link: it
holds GET /api/displays/<name>/events, obeys "event: audio" commands, fetches
the audio URL like a browser would, and reports its state back with
POST /api/audio/players/profile_<name>/report.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import time
from typing import Any
from urllib.parse import urlsplit

import aiohttp

LIVE_URL = os.environ.get("CAMWALL_LIVE_URL")  # open admin, e.g. http://127.0.0.1:18765
KEYED_URL = os.environ.get("CAMWALL_LIVE_KEYED_URL")  # admin password set
KEYED_PASSWORD = os.environ.get("CAMWALL_LIVE_KEYED_PASSWORD")


def host_port(url: str) -> tuple[str, int]:
    parts = urlsplit(url)
    return parts.hostname or "127.0.0.1", parts.port or 8080


def new_profile_name() -> str:
    return "ha-test-" + secrets.token_hex(3)


async def create_profile(session: aiohttp.ClientSession, base: str, name: str, **kw: Any) -> None:
    async with session.put(f"{base}/api/displays/{name}", json={"tiles": []}, **kw) as resp:
        assert resp.status == 200, await resp.text()


async def delete_profile(session: aiohttp.ClientSession, base: str, name: str, **kw: Any) -> None:
    async with session.delete(f"{base}/api/displays/{name}", **kw) as resp:
        assert resp.status in (200, 404), await resp.text()


async def wait_for(predicate, timeout: float = 8.0, step: float = 0.05):
    """Poll predicate() until truthy; returns its value."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(step)


class FakeScreen:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        base: str,
        profile: str,
        *,
        blocked: bool = False,
    ) -> None:
        self.session = session
        self.base = base.rstrip("/")
        self.profile = profile
        self.player_id = f"profile_{profile}"
        self.blocked = blocked
        self.commands: list[dict[str, Any]] = []
        self.fetched: list[tuple[str, int, int, str]] = []  # url, status, bytes, content-type
        self.connected = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._media: dict[str, Any] | None = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())
        await asyncio.wait_for(self.connected.wait(), 10)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _run(self) -> None:
        url = f"{self.base}/api/displays/{self.profile}/events"
        timeout = aiohttp.ClientTimeout(total=None, sock_read=60)
        async with self.session.get(url, timeout=timeout) as resp:
            assert resp.status == 200
            self.connected.set()
            buf = b""
            event, data = None, []
            async for chunk in resp.content.iter_any():
                buf += chunk
                while b"\n" in buf:
                    raw, buf = buf.split(b"\n", 1)
                    line = raw.decode().rstrip("\r")
                    if line == "":
                        if data and event == "audio":
                            cmd = json.loads("\n".join(data))
                            self.commands.append(cmd)
                            await self._handle(cmd)
                        event, data = None, []
                    elif line.startswith(":"):
                        continue
                    elif line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].lstrip(" "))

    async def _handle(self, cmd: dict[str, Any]) -> None:
        kind = cmd.get("cmd")
        if kind == "play":
            url = cmd["url"]
            full = url if url.startswith(("http://", "https://")) else self.base + url
            async with self.session.get(full) as r:
                body = await r.read()
                self.fetched.append((full, r.status, len(body), r.headers.get("Content-Type", "")))
            if self.blocked:
                await self.report("blocked", seq=cmd.get("seq"))
                return
            self._media = {"url": url, "title": cmd.get("title")}
            await self.report("playing", position=0, duration=3.0, seq=cmd.get("seq"), **self._media)
        elif kind == "pause":
            await self.report("paused", position=1.25, duration=3.0, seq=cmd.get("seq"), **(self._media or {}))
        elif kind == "resume":
            await self.report("playing", position=1.25, duration=3.0, seq=cmd.get("seq"), **(self._media or {}))
        elif kind == "stop":
            self._media = None
            await self.report("idle", ended=True, seq=cmd.get("seq"))
        # "volume": nothing to report; camwall keeps volume itself.

    async def report(self, state: str, **fields: Any) -> dict[str, Any]:
        body = {"state": state, "position_at": time.time(), **{k: v for k, v in fields.items() if v is not None}}
        async with self.session.post(
            f"{self.base}/api/audio/players/{self.player_id}/report", json=body
        ) as r:
            assert r.status == 200, await r.text()
            return await r.json()


async def admin_login(session: aiohttp.ClientSession, base: str, password: str) -> dict[str, str]:
    """Log in to a camwall with an admin password; returns the cookie header."""
    async with session.post(f"{base}/api/login", json={"username": "admin", "password": password}) as r:
        assert r.status == 200, await r.text()
        cookie = r.headers["Set-Cookie"].split(";", 1)[0]
    return {"Cookie": cookie}
