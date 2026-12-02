"""Coordinator: players list from REST, live changes from the SSE stream."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    CamwallAuthError,
    CamwallClient,
    CamwallError,
    CamwallInfo,
    CamwallPlayer,
)
from .const import DOMAIN, POLL_INTERVAL_FALLBACK, POLL_INTERVAL_PUSH

_LOGGER = logging.getLogger(__name__)

type CamwallConfigEntry = ConfigEntry[CamwallCoordinator]


class CamwallCoordinator(DataUpdateCoordinator[dict[str, CamwallPlayer]]):
    """Keeps the players of one camwall server.

    data maps player id -> CamwallPlayer. A full list is read at setup, on
    every (re)connect of the event stream and on a slow timer; the event
    stream patches single players in between.
    """

    config_entry: CamwallConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: CamwallConfigEntry, client: CamwallClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=POLL_INTERVAL_FALLBACK,
            always_update=False,
        )
        self.client = client
        self.push_connected = False
        self.hub_device_id: str | None = None  # device registry id of the server
        self.info: CamwallInfo | None = None  # /api/info, None on older servers

    async def _async_update_data(self) -> dict[str, CamwallPlayer]:
        try:
            players = await self.client.get_players()
        except CamwallAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except CamwallError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
                translation_placeholders={"error": str(err)},
            ) from err
        return {player.id: player for player in players if not player.removed}

    @callback
    def start_push(self) -> None:
        """Start the event stream task; it is cancelled when the entry unloads."""
        self.config_entry.async_create_background_task(
            self.hass, self._async_run_push(), name=f"{DOMAIN} event stream"
        )

    async def _async_run_push(self) -> None:
        try:
            await self.client.run_event_stream(
                self._handle_player_event,
                on_connected=self._async_push_connected,
                on_disconnected=self._handle_push_disconnected,
            )
        except CamwallAuthError:
            _LOGGER.warning("camwall rejected the access key on the event stream")
            self.config_entry.async_start_reauth(self.hass)

    async def _async_push_connected(self) -> None:
        _LOGGER.debug("camwall event stream connected")
        self.push_connected = True
        self.update_interval = POLL_INTERVAL_PUSH
        # Resync: changes may have been missed while the stream was down.
        await self.async_request_refresh()

    @callback
    def _handle_push_disconnected(self, error: Exception | None) -> None:
        was_connected = self.push_connected
        self.push_connected = False
        self.update_interval = POLL_INTERVAL_FALLBACK
        if was_connected:
            _LOGGER.debug("camwall event stream lost: %s", error)
            # Find out quickly whether the server itself is gone.
            self.config_entry.async_create_task(
                self.hass, self.async_request_refresh(), f"{DOMAIN} resync"
            )

    @callback
    def _handle_player_event(self, player: CamwallPlayer) -> None:
        if self.data is None:
            return
        if player.removed:
            if player.id not in self.data:
                return
            data = dict(self.data)
            del data[player.id]  # the platform listener removes entity + device
            self.async_set_updated_data(data)
            return
        if self.data.get(player.id) == player:
            return
        data = dict(self.data)
        data[player.id] = player
        self.async_set_updated_data(data)
