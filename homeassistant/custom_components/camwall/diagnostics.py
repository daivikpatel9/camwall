"""Diagnostics for camwall (the access key is redacted)."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_ACCESS_KEY
from .coordinator import CamwallConfigEntry

TO_REDACT = {CONF_ACCESS_KEY}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: CamwallConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    players = {
        pid: {k: v for k, v in asdict(p).items() if k != "raw"}
        for pid, p in (coordinator.data or {}).items()
    }
    return {
        "entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "event_stream_connected": coordinator.push_connected,
        "last_update_success": coordinator.last_update_success,
        "players": players,
    }
