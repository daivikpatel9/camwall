"""Setup, entity, push and service tests."""

import asyncio
from unittest.mock import patch

import pytest
from homeassistant.components import media_source
from homeassistant.components.media_player import (
    ATTR_MEDIA_ANNOUNCE,
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_EXTRA,
    ATTR_MEDIA_VOLUME_LEVEL,
    ATTR_MEDIA_VOLUME_MUTED,
    SERVICE_PLAY_MEDIA,
    MediaPlayerEntityFeature,
)
from homeassistant.components.media_player import (
    DOMAIN as MP_DOMAIN,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_SUPPORTED_FEATURES,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_STOP,
    SERVICE_VOLUME_MUTE,
    SERVICE_VOLUME_SET,
    STATE_UNAVAILABLE,
)
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir

from custom_components.camwall.api import (
    CamwallAuthError,
    CamwallConnectionError,
    CamwallPlayer,
    CamwallPlayResult,
)
from custom_components.camwall.const import DOMAIN
from custom_components.camwall.diagnostics import async_get_config_entry_diagnostics

from .conftest import player

ENTITY = "media_player.kitchen"


def find_device(hass, entry, ident):
    for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id):
        if (DOMAIN, ident) in device.identifiers:
            return device
    return None


async def setup(hass, entry):
    await async_process_ha_core_config(hass, {"internal_url": "http://192.168.1.2:8123"})
    result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result


async def test_setup_entities_and_devices(hass, mock_client, config_entry):
    mock_client.get_players.return_value = [
        player(state="playing", volume=0.3, media={"title": "Chime", "url": "/sounds/c.mp3", "sound": "c"},
               position=1, duration=4),
        player("profile_hall", name="Hall", kind="profile", online=False, state="offline"),
    ]
    await setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert mock_client.stream.started.is_set()

    state = hass.states.get(ENTITY)
    assert state.state == "playing"
    assert state.attributes["volume_level"] == 0.3
    assert state.attributes["media_title"] == "Chime"
    assert state.attributes["media_duration"] == 4
    assert state.attributes["media_position"] == 1
    assert state.attributes["audio_blocked"] is False
    feats = state.attributes[ATTR_SUPPORTED_FEATURES]
    for f in (
        MediaPlayerEntityFeature.PLAY_MEDIA, MediaPlayerEntityFeature.STOP, MediaPlayerEntityFeature.PAUSE,
        MediaPlayerEntityFeature.PLAY, MediaPlayerEntityFeature.VOLUME_SET, MediaPlayerEntityFeature.VOLUME_MUTE,
        MediaPlayerEntityFeature.BROWSE_MEDIA, MediaPlayerEntityFeature.MEDIA_ANNOUNCE,
    ):
        assert feats & f
    assert hass.states.get("media_player.hall").state == STATE_UNAVAILABLE

    ent_reg = er.async_get(hass)
    assert ent_reg.async_get(ENTITY).unique_id == f"{config_entry.entry_id}-dev_kitchen"
    dr.async_get(hass)
    hub = find_device(hass, config_entry, config_entry.entry_id)
    screen = find_device(hass, config_entry, f"{config_entry.entry_id}-dev_kitchen")
    assert hub is not None and screen is not None
    assert screen.via_device_id == hub.id
    assert hub.name == "Camwall" and hub.sw_version == "2026.12"
    assert screen.name == "Kitchen" and screen.model == "Wall screen"


async def test_setup_retry_and_auth(hass, mock_client, config_entry):
    mock_client.get_players.side_effect = CamwallConnectionError("down")
    await setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_RETRY


async def test_setup_auth_failed_starts_reauth(hass, mock_client, config_entry):
    mock_client.get_players.side_effect = CamwallAuthError("401")
    await setup(hass, config_entry)
    assert config_entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_push_updates_and_dynamic_players(hass, mock_client, config_entry):
    await setup(hass, config_entry)
    stream = mock_client.stream
    assert hass.states.get(ENTITY).state == "idle"

    # Push: state change of an existing player.
    stream.on_player(player(state="paused", volume=0.8, muted=True))
    await hass.async_block_till_done()
    s = hass.states.get(ENTITY)
    assert s.state == "paused" and s.attributes["volume_level"] == 0.8 and s.attributes["is_volume_muted"]

    # Push: a new screen appears.
    stream.on_player(player("dev_lobby", name="Lobby"))
    await hass.async_block_till_done()
    assert hass.states.get("media_player.lobby").state == "idle"

    # Offline -> unavailable.
    stream.on_player(player("dev_lobby", name="Lobby", online=False, state="offline"))
    await hass.async_block_till_done()
    assert hass.states.get("media_player.lobby").state == STATE_UNAVAILABLE

    # The event stream says lobby was removed -> entity and device go at once.
    stream.on_player(CamwallPlayer.from_dict({"id": "dev_lobby", "removed": True}))
    await hass.async_block_till_done()
    assert hass.states.get("media_player.lobby") is None
    assert er.async_get(hass).async_get("media_player.lobby") is None
    assert find_device(hass, config_entry, f"{config_entry.entry_id}-dev_lobby") is None
    assert hass.states.get(ENTITY) is not None

    # A full refresh that no longer lists a player also removes it.
    stream.on_player(player("dev_attic", name="Attic"))
    await hass.async_block_till_done()
    assert hass.states.get("media_player.attic") is not None
    mock_client.get_players.return_value = [player()]
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get("media_player.attic") is None
    assert find_device(hass, config_entry, f"{config_entry.entry_id}-dev_attic") is None


async def test_position_at(hass, mock_client, config_entry):
    await setup(hass, config_entry)
    mock_client.stream.on_player(
        player(state="playing", media={"title": "x", "url": "http://h/x.mp3"}, position=12.5,
               duration=60, position_at=1767225600.0)
    )
    await hass.async_block_till_done()
    s = hass.states.get(ENTITY)
    assert s.attributes["media_position"] == 12
    assert s.attributes["media_position_updated_at"].isoformat() == "2026-01-01T00:00:00+00:00"


async def test_legacy_unique_id_migrated(hass, mock_client):
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    from .conftest import SERVER_ID

    entry = MockConfigEntry(
        domain=DOMAIN, title="camwall (camwall.lan)", unique_id="camwall.lan:8080",
        data={"host": "camwall.lan", "port": 8080, "access_key": ""},
    )
    entry.add_to_hass(hass)
    await setup(hass, entry)
    assert entry.unique_id == SERVER_ID


async def test_play_reasons(hass, mock_client, config_entry):
    await setup(hass, config_entry)
    mock_client.play.return_value = CamwallPlayResult(0, "offline")
    with pytest.raises(HomeAssistantError) as err:
        await play(hass, "camwall://sound/doorbell")
    assert err.value.translation_key == "play_offline"
    mock_client.play.return_value = CamwallPlayResult(1, "blocked")
    with pytest.raises(HomeAssistantError) as err:
        await play(hass, "camwall://sound/doorbell")
    assert err.value.translation_key == "play_blocked"
    mock_client.play.return_value = CamwallPlayResult(0, None)
    with pytest.raises(HomeAssistantError):
        await play(hass, "camwall://sound/doorbell")


async def test_blocked_creates_and_clears_issue(hass, mock_client, config_entry, caplog):
    await setup(hass, config_entry)
    stream = mock_client.stream
    stream.on_player(player(state="blocked"))
    await hass.async_block_till_done()
    s = hass.states.get(ENTITY)
    assert s.state == "idle" and s.attributes["audio_blocked"] is True
    issue_id = f"audio_blocked_{config_entry.entry_id}_dev_kitchen"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    assert issue is not None and issue.translation_placeholders == {"name": "Kitchen"}
    assert "tap" in caplog.text
    stream.on_player(player(state="playing", media={"title": "x"}))
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_simple_services(hass, mock_client, config_entry):
    await setup(hass, config_entry)
    for service, data in (
        (SERVICE_MEDIA_STOP, {}),
        (SERVICE_MEDIA_PAUSE, {}),
        (SERVICE_MEDIA_PLAY, {}),
        (SERVICE_VOLUME_SET, {ATTR_MEDIA_VOLUME_LEVEL: 0.4}),
        (SERVICE_VOLUME_MUTE, {ATTR_MEDIA_VOLUME_MUTED: True}),
    ):
        await hass.services.async_call(MP_DOMAIN, service, {ATTR_ENTITY_ID: ENTITY, **data}, blocking=True)
    mock_client.stop.assert_awaited_once_with("dev_kitchen")
    mock_client.pause.assert_awaited_once_with("dev_kitchen")
    mock_client.resume.assert_awaited_once_with("dev_kitchen")
    assert mock_client.set_volume.await_args_list[0].kwargs == {"volume": 0.4}
    assert mock_client.set_volume.await_args_list[1].kwargs == {"muted": True}

    mock_client.stop.side_effect = CamwallConnectionError("gone")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(MP_DOMAIN, SERVICE_MEDIA_STOP, {ATTR_ENTITY_ID: ENTITY}, blocking=True)


async def play(hass, content_id, content_type="music", **extra):
    await hass.services.async_call(
        MP_DOMAIN,
        SERVICE_PLAY_MEDIA,
        {ATTR_ENTITY_ID: ENTITY, ATTR_MEDIA_CONTENT_ID: content_id, ATTR_MEDIA_CONTENT_TYPE: content_type, **extra},
        blocking=True,
    )


async def test_play_media_variants(hass, mock_client, config_entry):
    await setup(hass, config_entry)

    await play(hass, "https://example.com/a%20b.mp3")
    assert mock_client.play.await_args.kwargs["url"] == "https://example.com/a%20b.mp3"
    assert mock_client.play.await_args.kwargs["title"] == "a b.mp3"

    await play(hass, "camwall://sound/doorbell")
    assert mock_client.play.await_args.kwargs["sound"] == "doorbell"

    await play(hass, "doorbell", "sound", **{ATTR_MEDIA_EXTRA: {"volume": 0.9, "loop": False}})
    kw = mock_client.play.await_args.kwargs
    assert kw["sound"] == "doorbell" and kw["volume"] == 0.9 and kw["loop"] is False

    await play(hass, "/sounds/doorbell.mp3")
    assert mock_client.play.await_args.kwargs["url"] == "/sounds/doorbell.mp3"

    # TTS path: tts.speak -> play_media(media-source://tts/..., announce=True)
    with patch(
        "homeassistant.components.media_source.async_resolve_media",
        return_value=media_source.PlayMedia("/api/tts_proxy/abc.mp3", "audio/mpeg"),
    ) as resolve:
        await play(hass, "media-source://tts/tts.demo?message=Hi", **{ATTR_MEDIA_ANNOUNCE: True})
    assert resolve.call_args.args[1] == "media-source://tts/tts.demo?message=Hi"
    assert resolve.call_args.args[2] == ENTITY
    kw = mock_client.play.await_args.kwargs
    assert kw["url"] == "http://192.168.1.2:8123/api/tts_proxy/abc.mp3"
    assert kw["title"] == "Announcement"
    assert kw["announce"] is True

    # Local media needs a signed URL.
    with patch(
        "homeassistant.components.media_source.async_resolve_media",
        return_value=media_source.PlayMedia("/media/local/bell.mp3", "audio/mpeg"),
    ):
        await play(hass, "media-source://media_source/local/bell.mp3")
    url = mock_client.play.await_args.kwargs["url"]
    assert url.startswith("http://192.168.1.2:8123/media/local/bell.mp3?authSig=")

    with pytest.raises(HomeAssistantError):
        await play(hass, "rtsp://cam/stream")


async def test_browse(hass, mock_client, config_entry, hass_ws_client, tmp_path):
    (tmp_path / "bell.mp3").write_bytes(b"x")
    (tmp_path / "photo.jpg").write_bytes(b"x")
    await setup(hass, config_entry)
    # media_source keeps a reference to this dict, so change it in place.
    hass.config.media_dirs.clear()
    hass.config.media_dirs["local"] = str(tmp_path)
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "media_player/browse_media", "entity_id": ENTITY})
    msg = await client.receive_json()
    assert msg["success"], msg
    titles = [c["title"] for c in msg["result"]["children"]]
    root_children = msg["result"]["children"]
    assert len(titles) == 2, titles  # camwall sounds + HA media (one source here)
    local = root_children[1]
    assert local["media_content_id"].startswith("media-source://media_source")
    await client.send_json(
        {"id": 3, "type": "media_player/browse_media", "entity_id": ENTITY,
         "media_content_id": local["media_content_id"], "media_content_type": local["media_content_type"]}
    )
    msg = await client.receive_json()
    assert msg["success"], msg
    names = [c["title"] for c in msg["result"]["children"]]
    assert names == ["bell.mp3"], names  # photo.jpg filtered out (audio only)
    assert titles[0] == "Camwall sounds"

    await client.send_json(
        {"id": 4, "type": "media_player/browse_media", "entity_id": ENTITY,
         "media_content_id": "camwall://sounds", "media_content_type": "sound"}
    )
    msg = await client.receive_json()
    assert msg["success"], msg
    child = msg["result"]["children"][0]
    assert child["media_content_id"] == "camwall://sound/doorbell" and child["can_play"]


async def test_diagnostics_redacts_key(hass, mock_client, config_entry):
    await setup(hass, config_entry)
    diag = await async_get_config_entry_diagnostics(hass, config_entry)
    assert diag["entry"]["data"]["access_key"] == "**REDACTED**"
    assert "dev_kitchen" in diag["players"]
    assert "s3cret" not in repr(diag)


async def test_unload_cancels_stream(hass, mock_client, config_entry):
    await setup(hass, config_entry)
    assert await hass.config_entries.async_unload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert config_entry.state is ConfigEntryState.NOT_LOADED
    assert mock_client.stream.cancelled


async def test_stream_auth_error_starts_reauth(hass, mock_client, config_entry):
    async def bad_stream(on_player, **kw):
        raise CamwallAuthError("401")

    mock_client.run_event_stream = bad_stream
    await setup(hass, config_entry)
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert any(f["context"]["source"] == "reauth" for f in flows)


async def test_real_tts_say_end_to_end(hass, mock_client, config_entry):
    """Real tts + media_source: same play_media call shape as tts.speak."""
    from homeassistant.setup import async_setup_component

    await setup(hass, config_entry)
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "tts", {"tts": {"platform": "demo"}})
    await hass.async_block_till_done()
    await hass.services.async_call(
        "tts", "demo_say", {ATTR_ENTITY_ID: ENTITY, "message": "Someone is at the door"}, blocking=True
    )
    kw = mock_client.play.await_args.kwargs
    assert kw["url"].startswith("http://192.168.1.2:8123/api/tts_proxy/"), kw
    assert kw["url"].endswith(".mp3")
    assert kw["title"] == "Announcement"
    assert "sound" not in kw


async def test_poll_interval_follows_stream(hass, mock_client, config_entry):
    from custom_components.camwall.const import (
        POLL_INTERVAL_FALLBACK,
        POLL_INTERVAL_PUSH,
    )

    await setup(hass, config_entry)
    coordinator = config_entry.runtime_data
    assert coordinator.push_connected and coordinator.update_interval == POLL_INTERVAL_PUSH
    mock_client.stream.on_disconnected(CamwallConnectionError("lost"))
    await hass.async_block_till_done()
    assert not coordinator.push_connected and coordinator.update_interval == POLL_INTERVAL_FALLBACK
    # The coordinator re-reads the list right away to see if the server is gone.
    await asyncio.sleep(0)
    await hass.async_block_till_done()
