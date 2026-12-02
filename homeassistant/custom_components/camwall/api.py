"""Async client for the camwall audio REST/SSE API.

This module deliberately imports nothing from Home Assistant so it can be
tested on its own. It only needs aiohttp.
"""

from __future__ import annotations

import asyncio
import codecs
import json
import logging
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import aiohttp

_LOGGER = logging.getLogger(__name__)

KEY_HEADER = "X-Camwall-Key"
# Not a valid player id (those start with dev_ or profile_), used by check_key.
KEY_CHECK_PLAYER = "homeassistant-key-check"

STATE_OFFLINE = "offline"
STATE_IDLE = "idle"
STATE_PLAYING = "playing"
STATE_PAUSED = "paused"
STATE_BLOCKED = "blocked"

REASON_OFFLINE = "offline"
REASON_BLOCKED = "blocked"

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10)
# The server sends ": ping" every 15 s, so 45 s without any bytes means the
# connection is dead even if TCP has not noticed yet.
SSE_TIMEOUT = aiohttp.ClientTimeout(total=None, sock_connect=10, sock_read=45)


class CamwallError(Exception):
    """Base error for camwall."""


class CamwallConnectionError(CamwallError):
    """The server could not be reached or returned something unexpected."""


class CamwallAuthError(CamwallError):
    """The access key is missing or wrong (HTTP 401)."""


class CamwallNotFoundError(CamwallError):
    """Unknown player, sound or endpoint (HTTP 404)."""


class CamwallRequestError(CamwallError):
    """camwall refused the request as invalid (HTTP 400), e.g. a bad URL."""


@dataclass(frozen=True, slots=True)
class CamwallMedia:
    """What a player is (or was last) playing."""

    title: str | None = None
    url: str | None = None
    sound: str | None = None


@dataclass(frozen=True, slots=True)
class CamwallPlayer:
    """One audio player (a wall screen or a profile) as reported by camwall."""

    id: str
    name: str
    kind: str = "device"
    online: bool = False
    state: str = STATE_OFFLINE
    volume: float | None = None
    muted: bool = False
    media: CamwallMedia | None = None
    position: float | None = None
    duration: float | None = None
    position_at: float | None = None  # epoch seconds when position was measured
    removed: bool = False  # event-stream notice: the player no longer exists
    raw: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @classmethod
    def from_dict(cls, data: Any) -> CamwallPlayer:
        """Build a player from the JSON object; raises CamwallError if unusable."""
        if not isinstance(data, dict) or not isinstance(data.get("id"), str):
            raise CamwallError(f"Invalid player object: {data!r}")
        if data.get("removed") is True:
            return cls(id=data["id"], name=data["id"], removed=True, raw=data)
        media_raw = data.get("media")
        media = None
        if isinstance(media_raw, dict):
            media = CamwallMedia(
                title=_opt_str(media_raw.get("title")),
                url=_opt_str(media_raw.get("url")),
                sound=_opt_str(media_raw.get("sound")),
            )
        return cls(
            id=data["id"],
            name=str(data.get("name") or data["id"]),
            kind=str(data.get("kind") or "device"),
            online=bool(data.get("online", False)),
            state=str(data.get("state") or STATE_OFFLINE),
            volume=_opt_float(data.get("volume")),
            muted=bool(data.get("muted", False)),
            media=media,
            position=_opt_float(data.get("position")),
            duration=_opt_float(data.get("duration")),
            position_at=_opt_float(data.get("position_at")),
            raw=data,
        )


@dataclass(frozen=True, slots=True)
class CamwallInfo:
    """GET /api/info."""

    server_id: str
    name: str = "camwall"
    version: str | None = None


@dataclass(frozen=True, slots=True)
class CamwallPlayResult:
    """Answer to a play command."""

    delivered: int
    reason: str | None = None  # None, "offline" or "blocked"


@dataclass(frozen=True, slots=True)
class CamwallSound:
    """One entry of camwall's built-in sound library."""

    id: str
    name: str
    url: str | None = None
    volume: float | None = None


def _error_message(body: str) -> str | None:
    try:
        data = json.loads(body)
    except ValueError:
        return body.strip() or None
    if isinstance(data, dict) and isinstance(data.get("error"), str):
        return data["error"]
    return None


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _opt_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


class SSEParser:
    """Incremental Server-Sent Events parser.

    Feed it raw bytes as they arrive (chunks may split lines or even UTF-8
    sequences anywhere); it returns the data payload of each completed event.
    Comment lines (": ping") are ignored. Follows the WHATWG event-stream rules:
    lines end in CRLF, LF or CR, an empty line dispatches the event, multiple
    data lines are joined with "\\n".
    """

    def __init__(self) -> None:
        self._buffer = ""
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self._data: list[str] = []
        self._pending_cr = False
        self._first = True

    def feed(self, chunk: bytes) -> list[str]:
        text = self._decoder.decode(chunk)
        if self._first and text:
            self._first = False
            text = text.removeprefix("﻿")
        if self._pending_cr and text.startswith("\n"):
            text = text[1:]  # second half of a CRLF split across chunks
        self._pending_cr = False
        self._buffer += text
        events: list[str] = []
        while True:
            idx = _find_eol(self._buffer)
            if idx < 0:
                break
            line = self._buffer[:idx]
            if self._buffer[idx] == "\r":
                if idx + 1 < len(self._buffer):
                    skip = 2 if self._buffer[idx + 1] == "\n" else 1
                else:
                    # CR at the very end: maybe an LF follows in the next chunk.
                    skip = 1
                    self._pending_cr = True
            else:
                skip = 1
            self._buffer = self._buffer[idx + skip :]
            event = self._line(line)
            if event is not None:
                events.append(event)
        return events

    def _line(self, line: str) -> str | None:
        if line == "":
            if not self._data:
                return None
            data = "\n".join(self._data)
            self._data = []
            return data
        if line.startswith(":"):
            return None  # comment / keep-alive ping
        name, sep, value = line.partition(":")
        if sep and value.startswith(" "):
            value = value[1:]
        if name == "data":
            self._data.append(value)
        # "event", "id" and "retry" are not used by camwall.
        return None


def _find_eol(text: str) -> int:
    positions = [p for p in (text.find("\n"), text.find("\r")) if p >= 0]
    return min(positions) if positions else -1


def parse_event_players(data: str) -> list[CamwallPlayer]:
    """Turn one SSE data payload into player objects.

    Normally one event is one JSON player object. If a server ever puts
    several data: lines (one object each) in one event, parse them one by one.
    """
    try:
        return [CamwallPlayer.from_dict(json.loads(data))]
    except (ValueError, CamwallError):
        pass
    players = []
    for line in data.split("\n"):
        try:
            players.append(CamwallPlayer.from_dict(json.loads(line)))
        except (ValueError, CamwallError):
            _LOGGER.debug("Ignoring unparsable camwall event line: %.200s", line)
    return players


class CamwallClient:
    """Talks to one camwall server."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int = 8080,
        access_key: str | None = None,
    ) -> None:
        self._session = session
        self.host = host
        self.port = port
        self.access_key = access_key or None

    @property
    def base_url(self) -> str:
        host = self.host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"  # bare IPv6 address
        return f"http://{host}:{self.port}"

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.access_key:
            headers[KEY_HEADER] = self.access_key
        return headers

    def player_url(self, player_id: str, action: str) -> str:
        return f"{self.base_url}/api/audio/players/{quote(player_id, safe='')}/{action}"

    async def _request(
        self, method: str, url: str, payload: dict[str, Any] | None = None
    ) -> Any:
        try:
            async with self._session.request(
                method,
                url,
                json=payload,
                headers=self._headers(),
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                if resp.status in (401, 403):
                    raise CamwallAuthError("camwall rejected the access key")
                if resp.status >= 400:
                    body = (await resp.text())[:200]
                    message = _error_message(body) or f"HTTP {resp.status}"
                    if resp.status == 404:
                        raise CamwallNotFoundError(message)
                    if resp.status == 400:
                        raise CamwallRequestError(message)
                    raise CamwallConnectionError(
                        f"{method} {url} failed with HTTP {resp.status}: {body}"
                    )
                if resp.content_length == 0:
                    return {}
                text = await resp.text()
        except CamwallError:
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CamwallConnectionError(f"Cannot reach camwall at {url}: {err}") from err
        if not text.strip():
            return {}
        try:
            return json.loads(text)
        except ValueError as err:
            raise CamwallConnectionError(f"Invalid JSON from {url}") from err

    async def get_info(self) -> CamwallInfo | None:
        """Server identity, or None for an older camwall without /api/info."""
        try:
            data = await self._request("GET", f"{self.base_url}/api/info")
        except CamwallNotFoundError:
            return None
        if not isinstance(data, dict) or not _opt_str(data.get("server_id")):
            return None
        return CamwallInfo(
            server_id=data["server_id"],
            name=_opt_str(data.get("name")) or "camwall",
            version=_opt_str(data.get("version")),
        )

    async def check_key(self) -> None:
        """Raise CamwallAuthError if camwall would refuse our commands.

        Reading players is open even when camwall requires a key; only
        commands are checked. So send a harmless command to a player id that
        cannot exist: camwall checks the key first (401), then answers 404.
        """
        try:
            await self._request(
                "POST", self.player_url(KEY_CHECK_PLAYER, "stop"), {}
            )
        except CamwallNotFoundError:
            return

    async def get_players(self) -> list[CamwallPlayer]:
        data = await self._request("GET", f"{self.base_url}/api/audio/players")
        if not isinstance(data, dict) or not isinstance(data.get("players"), list):
            raise CamwallConnectionError("Unexpected /api/audio/players response")
        players = []
        for item in data["players"]:
            try:
                players.append(CamwallPlayer.from_dict(item))
            except CamwallError as err:
                _LOGGER.debug("Skipping player: %s", err)
        return players

    async def get_sounds(self) -> list[CamwallSound]:
        data = await self._request("GET", f"{self.base_url}/api/sounds")
        sounds = []
        if isinstance(data, dict) and isinstance(data.get("sounds"), list):
            for item in data["sounds"]:
                if isinstance(item, dict) and isinstance(item.get("id"), str):
                    sounds.append(
                        CamwallSound(
                            id=item["id"],
                            name=str(item.get("name") or item["id"]),
                            url=_opt_str(item.get("url")),
                            volume=_opt_float(item.get("volume")),
                        )
                    )
        return sounds

    async def play(
        self,
        player_id: str,
        *,
        url: str | None = None,
        sound: str | None = None,
        title: str | None = None,
        volume: float | None = None,
        loop: bool | None = None,
        announce: bool | None = None,
    ) -> CamwallPlayResult:
        if (url is None) == (sound is None):
            raise ValueError("Pass exactly one of url or sound")
        payload: dict[str, Any] = {"url": url} if url is not None else {"sound": sound}
        if title:
            payload["title"] = title
        if volume is not None:
            payload["volume"] = max(0.0, min(1.0, float(volume)))
        if loop is not None:
            payload["loop"] = bool(loop)
        if announce:
            payload["announce"] = True
        result = await self._request("POST", self.player_url(player_id, "play"), payload)
        if not isinstance(result, dict):
            result = {}
        delivered = result.get("delivered")
        delivered = delivered if isinstance(delivered, int) and not isinstance(delivered, bool) else 1
        reason = _opt_str(result.get("reason"))
        if reason is None and delivered == 0:
            reason = "offline"
        return CamwallPlayResult(delivered=delivered, reason=reason)

    async def stop(self, player_id: str) -> None:
        await self._request("POST", self.player_url(player_id, "stop"))

    async def pause(self, player_id: str) -> None:
        await self._request("POST", self.player_url(player_id, "pause"))

    async def resume(self, player_id: str) -> None:
        await self._request("POST", self.player_url(player_id, "resume"))

    async def set_volume(
        self, player_id: str, *, volume: float | None = None, muted: bool | None = None
    ) -> None:
        payload: dict[str, Any] = {}
        if volume is not None:
            payload["volume"] = max(0.0, min(1.0, float(volume)))
        if muted is not None:
            payload["muted"] = bool(muted)
        if not payload:
            raise ValueError("Pass volume and/or muted")
        await self._request("POST", self.player_url(player_id, "volume"), payload)

    async def stream_events(
        self,
        on_player: Callable[[CamwallPlayer], None],
        on_connected: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        """Open /api/audio/events once and deliver players until it ends.

        Returns normally when the server closes the stream; raises
        CamwallAuthError on 401 and CamwallConnectionError on other failures.
        """
        url = f"{self.base_url}/api/audio/events"
        headers = self._headers()
        headers["Accept"] = "text/event-stream"
        headers["Cache-Control"] = "no-cache"
        try:
            async with self._session.get(url, headers=headers, timeout=SSE_TIMEOUT) as resp:
                if resp.status in (401, 403):
                    raise CamwallAuthError("camwall rejected the access key")
                if resp.status != 200:
                    raise CamwallConnectionError(f"Event stream returned HTTP {resp.status}")
                if on_connected is not None:
                    result = on_connected()
                    if asyncio.iscoroutine(result):
                        await result
                parser = SSEParser()
                async for chunk in resp.content.iter_any():
                    for data in parser.feed(chunk):
                        for player in parse_event_players(data):
                            on_player(player)
        except CamwallError:
            raise
        except (aiohttp.ClientError, TimeoutError) as err:
            raise CamwallConnectionError(f"Event stream error: {err}") from err

    async def run_event_stream(
        self,
        on_player: Callable[[CamwallPlayer], None],
        *,
        on_connected: Callable[[], Awaitable[None] | None] | None = None,
        on_disconnected: Callable[[Exception | None], None] | None = None,
        min_backoff: float = 1.0,
        max_backoff: float = 60.0,
    ) -> None:
        """Keep the event stream open forever, reconnecting with backoff.

        Runs until cancelled. A CamwallAuthError is not retried; it propagates
        so the caller can ask the user for a new key.
        """
        backoff = min_backoff
        while True:
            connected = False

            async def _connected() -> None:
                nonlocal connected, backoff
                connected = True
                backoff = min_backoff
                if on_connected is not None:
                    result = on_connected()
                    if asyncio.iscoroutine(result):
                        await result

            error: Exception | None = None
            try:
                await self.stream_events(on_player, _connected)
            except CamwallAuthError:
                if on_disconnected is not None:
                    on_disconnected(None)
                raise
            except CamwallError as err:
                error = err
            if on_disconnected is not None:
                on_disconnected(error)
            if connected:
                _LOGGER.debug("camwall event stream closed (%s), reconnecting", error)
            else:
                _LOGGER.debug("camwall event stream unavailable: %s", error)
            delay = backoff * (0.8 + 0.4 * random.random())
            backoff = min(max_backoff, backoff * 2)
            await asyncio.sleep(delay)
