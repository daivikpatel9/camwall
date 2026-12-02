"""Fixtures for camwall integration tests."""

from __future__ import annotations

import asyncio
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_HOST, CONF_PORT
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.camwall.api import (
    CamwallInfo,
    CamwallPlayer,
    CamwallPlayResult,
    CamwallSound,
)
from custom_components.camwall.const import CONF_ACCESS_KEY, DOMAIN


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


if sys.platform == "win32":
    # Windows-only test workaround: asyncio's event loop needs a TCP
    # socketpair here (no Unix sockets), which the HA test plugin blocks.
    import pytest_socket

    pytest_socket.disable_socket = lambda *args, **kwargs: None


SERVER_ID = "0123456789abcdef01234567"


def player(pid: str = "dev_kitchen", **kw) -> CamwallPlayer:
    base = {
        "id": pid,
        "name": kw.pop("name", "Kitchen"),
        "kind": "device",
        "online": True,
        "state": "idle",
        "volume": 0.5,
        "muted": False,
        "media": None,
        "position": None,
        "duration": None,
    }
    base.update(kw)
    return CamwallPlayer.from_dict(base)


class FakeStream:
    """Stands in for CamwallClient.run_event_stream."""

    def __init__(self) -> None:
        self.on_player = None
        self.started = asyncio.Event()
        self.cancelled = False

    async def __call__(self, on_player, *, on_connected=None, on_disconnected=None, **kw):
        self.on_player = on_player
        self.on_connected = on_connected
        self.on_disconnected = on_disconnected
        if on_connected:
            await on_connected()
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


@pytest.fixture
def mock_client():
    client = MagicMock()
    client.base_url = "http://camwall.lan:8080"
    client.get_players = AsyncMock(return_value=[player()])
    client.get_sounds = AsyncMock(
        return_value=[CamwallSound("doorbell", "Doorbell", "/sounds/doorbell.mp3", None)]
    )
    client.get_info = AsyncMock(return_value=CamwallInfo(SERVER_ID, "Camwall", "2026.12"))
    client.check_key = AsyncMock()
    client.play = AsyncMock(return_value=CamwallPlayResult(1, None))
    client.stop = AsyncMock()
    client.pause = AsyncMock()
    client.resume = AsyncMock()
    client.set_volume = AsyncMock()
    client.stream = FakeStream()
    client.run_event_stream = client.stream
    with (
        patch("custom_components.camwall.CamwallClient", return_value=client),
        patch("custom_components.camwall.config_flow.CamwallClient", return_value=client),
    ):
        yield client


@pytest.fixture
def config_entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="camwall (camwall.lan)",
        unique_id=SERVER_ID,
        data={CONF_HOST: "camwall.lan", CONF_PORT: 8080, CONF_ACCESS_KEY: "s3cret"},
    )
    entry.add_to_hass(hass)
    return entry
