"""The camwall integration: wall screens as media players."""

from __future__ import annotations

import logging

from homeassistant.const import CONF_HOST, CONF_PORT, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import CamwallClient, CamwallError, CamwallInfo
from .const import CONF_ACCESS_KEY, DOMAIN, MANUFACTURER
from .coordinator import CamwallConfigEntry, CamwallCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [Platform.MEDIA_PLAYER]


async def async_setup_entry(hass: HomeAssistant, entry: CamwallConfigEntry) -> bool:
    """Set up camwall from a config entry."""
    client = CamwallClient(
        async_get_clientsession(hass),
        entry.data[CONF_HOST],
        entry.data[CONF_PORT],
        entry.data.get(CONF_ACCESS_KEY),
    )
    coordinator = CamwallCoordinator(hass, entry, client)
    # Raises ConfigEntryNotReady / ConfigEntryAuthFailed as appropriate.
    await coordinator.async_config_entry_first_refresh()
    try:
        coordinator.info = await client.get_info()
    except CamwallError as err:
        raise ConfigEntryNotReady(f"camwall /api/info failed: {err}") from err
    _async_migrate_unique_id(hass, entry, coordinator.info)
    entry.runtime_data = coordinator

    info = coordinator.info
    hub = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        manufacturer=MANUFACTURER,
        model="camwall server",
        name=info.name if info else entry.title,
        sw_version=info.version if info else None,
        configuration_url=client.base_url,
    )
    coordinator.hub_device_id = hub.id

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.start_push()
    return True


@callback
def _async_migrate_unique_id(
    hass: HomeAssistant, entry: CamwallConfigEntry, info: CamwallInfo | None
) -> None:
    """Entries made before camwall had /api/info use host:port; switch to server_id."""
    if info is None or entry.unique_id == info.server_id:
        return
    other = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, info.server_id)
    if other is not None and other.entry_id != entry.entry_id:
        _LOGGER.warning(
            "camwall server %s is set up twice (%s and %s); remove one of them",
            info.server_id,
            other.title,
            entry.title,
        )
        return
    hass.config_entries.async_update_entry(entry, unique_id=info.server_id)


async def async_unload_entry(hass: HomeAssistant, entry: CamwallConfigEntry) -> bool:
    """Unload a config entry (the event stream task is cancelled by HA)."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: CamwallConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Allow deleting a screen's device from the UI once camwall no longer lists it."""
    coordinator = entry.runtime_data
    for domain, identifier in device.identifiers:
        if domain != DOMAIN:
            continue
        if identifier == entry.entry_id:
            return False  # the hub device
        player_id = identifier.removeprefix(f"{entry.entry_id}-")
        if player_id in (coordinator.data or {}):
            return False
    return True
