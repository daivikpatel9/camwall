"""Config flow for camwall."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import CamwallAuthError, CamwallClient, CamwallError, CamwallInfo
from .const import CONF_ACCESS_KEY, DEFAULT_PORT, DOMAIN

_LOGGER = logging.getLogger(__name__)

KEY_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


def _schema(defaults: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, vol.UNDEFINED)): str,
            vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): vol.All(
                vol.Coerce(int), vol.Range(min=1, max=65535)
            ),
            vol.Optional(CONF_ACCESS_KEY): KEY_SELECTOR,
        }
    )


def _normalize(user_input: Mapping[str, Any]) -> dict[str, Any]:
    """Accept "camwall.lan", "http://camwall.lan:8080/" and similar."""
    host = str(user_input[CONF_HOST]).strip()
    port = int(user_input[CONF_PORT])
    if "://" in host:
        parts = urlsplit(host)
        host = parts.hostname or host
        if parts.port:
            port = parts.port
    host = host.strip("/").strip("[]").lower()
    key = str(user_input.get(CONF_ACCESS_KEY) or "").strip()
    return {CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_KEY: key}


def _legacy_unique_id(data: Mapping[str, Any]) -> str:
    """Fallback for camwall servers without /api/info."""
    return f"{data[CONF_HOST]}:{data[CONF_PORT]}"


class CamwallConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for camwall."""

    VERSION = 1

    async def _async_validate(
        self, data: Mapping[str, Any]
    ) -> tuple[dict[str, str], CamwallInfo | None]:
        """Check the server and the key; returns (errors, server info)."""
        client = CamwallClient(
            async_get_clientsession(self.hass),
            data[CONF_HOST],
            data[CONF_PORT],
            data.get(CONF_ACCESS_KEY),
        )
        info: CamwallInfo | None = None
        try:
            info = await client.get_info()
            await client.get_players()
            # Reading players is open even when a key is required, so test
            # the key with a command camwall checks it on.
            await client.check_key()
        except CamwallAuthError:
            return {"base": "invalid_auth"}, info
        except CamwallError as err:
            _LOGGER.debug("camwall validation failed: %s", err)
            return {"base": "cannot_connect"}, info
        except Exception:
            _LOGGER.exception("Unexpected error talking to camwall")
            return {"base": "unknown"}, info
        return {}, info

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _normalize(user_input)
            self._async_abort_entries_match(
                {CONF_HOST: data[CONF_HOST], CONF_PORT: data[CONF_PORT]}
            )
            errors, info = await self._async_validate(data)
            if not errors:
                await self.async_set_unique_id(
                    info.server_id if info else _legacy_unique_id(data)
                )
                self._abort_if_unique_id_configured(
                    updates={CONF_HOST: data[CONF_HOST], CONF_PORT: data[CONF_PORT]}
                )
                name = info.name if info else "camwall"
                return self.async_create_entry(
                    title=f"{name} ({data[CONF_HOST]})", data=data
                )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                _schema(user_input or {}), user_input or {}
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change host, port or access key of an existing entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _normalize(user_input)
            self._async_abort_entries_match(
                {CONF_HOST: data[CONF_HOST], CONF_PORT: data[CONF_PORT]}
            )
            errors, info = await self._async_validate(data)
            if not errors:
                if info is None:
                    unique_id = _legacy_unique_id(data)
                elif entry.unique_id in (info.server_id, _legacy_unique_id(entry.data)):
                    unique_id = info.server_id
                else:
                    # The address now points at a different camwall server.
                    return self.async_abort(reason="unique_id_mismatch")
                return self.async_update_reload_and_abort(
                    entry, unique_id=unique_id, data_updates=data
                )
        defaults = user_input or entry.data
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                _schema(defaults), {CONF_ACCESS_KEY: defaults.get(CONF_ACCESS_KEY, "")}
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """camwall answered 401: ask for the (new) access key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**entry.data, CONF_ACCESS_KEY: str(user_input.get(CONF_ACCESS_KEY) or "").strip()}
            errors, _info = await self._async_validate(data)
            if not errors:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Optional(CONF_ACCESS_KEY): KEY_SELECTOR}),
            description_placeholders={"host": f"{entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}"},
            errors=errors,
        )
