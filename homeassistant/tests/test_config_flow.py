"""Config flow tests."""

from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.data_entry_flow import FlowResultType

from custom_components.camwall.api import CamwallAuthError, CamwallConnectionError
from custom_components.camwall.const import CONF_ACCESS_KEY, DOMAIN

from .conftest import SERVER_ID


async def test_user_flow(hass, mock_client):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "http://CamWall.lan:8081/", CONF_PORT: 8080}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_HOST: "camwall.lan", CONF_PORT: 8081, CONF_ACCESS_KEY: ""}
    assert result["result"].unique_id == SERVER_ID
    assert result["title"] == "Camwall (camwall.lan)"
    mock_client.check_key.assert_awaited()


async def test_user_flow_old_server_without_info(hass, mock_client):
    mock_client.get_info.return_value = None
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "camwall.lan", CONF_PORT: 8080}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "camwall.lan:8080"


async def test_same_server_other_address_aborts(hass, mock_client, config_entry):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "192.168.1.20", CONF_PORT: 8080}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert config_entry.data[CONF_HOST] == "192.168.1.20"  # address updated


async def test_key_checked_with_command(hass, mock_client):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    mock_client.check_key.side_effect = CamwallAuthError("401")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "camwall.lan", CONF_PORT: 8080, CONF_ACCESS_KEY: "x"}
    )
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_errors_then_recover(hass, mock_client):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    mock_client.get_info.side_effect = CamwallConnectionError("boom")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "camwall.lan", CONF_PORT: 8080}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    mock_client.get_info.side_effect = None
    mock_client.check_key.side_effect = CamwallAuthError("401")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "camwall.lan", CONF_PORT: 8080, CONF_ACCESS_KEY: "x"}
    )
    assert result["errors"] == {"base": "invalid_auth"}
    mock_client.check_key.side_effect = None
    mock_client.get_players.side_effect = RuntimeError("?")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "camwall.lan", CONF_PORT: 8080, CONF_ACCESS_KEY: "x"}
    )
    assert result["errors"] == {"base": "unknown"}
    mock_client.get_players.side_effect = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "camwall.lan", CONF_PORT: 8080, CONF_ACCESS_KEY: " key "}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_ACCESS_KEY] == "key"


async def test_already_configured(hass, mock_client, config_entry):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "camwall.lan", CONF_PORT: 8080}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reconfigure(hass, mock_client, config_entry):
    result = await config_entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "camwall.lan", CONF_PORT: 9000, CONF_ACCESS_KEY: "new"}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert config_entry.data[CONF_ACCESS_KEY] == "new"
    assert config_entry.data[CONF_PORT] == 9000
    assert config_entry.unique_id == SERVER_ID


async def test_reconfigure_other_server_aborts(hass, mock_client, config_entry):
    from custom_components.camwall.api import CamwallInfo

    mock_client.get_info.return_value = CamwallInfo("ffffffffffffffffffffffff")
    result = await config_entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: "other.lan", CONF_PORT: 8080}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "unique_id_mismatch"
    assert config_entry.data[CONF_HOST] == "camwall.lan"


async def test_reauth(hass, mock_client, config_entry):
    result = await config_entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    mock_client.check_key.side_effect = CamwallAuthError("401")
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ACCESS_KEY: "bad"})
    assert result["errors"] == {"base": "invalid_auth"}
    mock_client.check_key.side_effect = None
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ACCESS_KEY: "good"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert config_entry.data[CONF_ACCESS_KEY] == "good"
