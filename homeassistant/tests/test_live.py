"""Tests against a REAL camwall server (skipped unless one is given).

    CAMWALL_LIVE_URL=http://127.0.0.1:18765            admin open (no password)
    CAMWALL_LIVE_KEYED_URL=http://127.0.0.1:18766      admin password set
    CAMWALL_LIVE_KEYED_PASSWORD=...                    that password

Wall screens are simulated by live_screen.FakeScreen.
"""

from __future__ import annotations

import asyncio

import aiohttp
import pytest
from homeassistant.components.media_player import (
    ATTR_MEDIA_ANNOUNCE,
    ATTR_MEDIA_CONTENT_ID,
    ATTR_MEDIA_CONTENT_TYPE,
    ATTR_MEDIA_EXTRA,
    ATTR_MEDIA_VOLUME_LEVEL,
    ATTR_MEDIA_VOLUME_MUTED,
    SERVICE_PLAY_MEDIA,
)
from homeassistant.components.media_player import (
    DOMAIN as MP_DOMAIN,
)
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    CONF_HOST,
    CONF_PORT,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_STOP,
    SERVICE_VOLUME_MUTE,
    SERVICE_VOLUME_SET,
    STATE_UNAVAILABLE,
)
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.camwall.api import (
    CamwallAuthError,
    CamwallClient,
    CamwallNotFoundError,
    CamwallPlayer,
    CamwallRequestError,
)
from custom_components.camwall.const import CONF_ACCESS_KEY, DOMAIN

from .live_screen import (
    KEYED_PASSWORD,
    KEYED_URL,
    LIVE_URL,
    FakeScreen,
    admin_login,
    create_profile,
    delete_profile,
    host_port,
    new_profile_name,
    wait_for,
)

live = pytest.mark.skipif(not LIVE_URL, reason="set CAMWALL_LIVE_URL to a running camwall")
keyed = pytest.mark.skipif(
    not (KEYED_URL and KEYED_PASSWORD),
    reason="set CAMWALL_LIVE_KEYED_URL and CAMWALL_LIVE_KEYED_PASSWORD",
)


# ---------------------------------------------------------------- client only


@live
async def test_client_against_live_server():
    host, port = host_port(LIVE_URL)
    async with aiohttp.ClientSession() as session:
        client = CamwallClient(session, host, port)
        info = await client.get_info()
        assert info is not None and len(info.server_id) == 24 and info.version
        await client.check_key()  # admin open: key not enforced

        name = new_profile_name()
        pid = f"profile_{name}"
        events: list[CamwallPlayer] = []
        stream = asyncio.create_task(
            client.run_event_stream(events.append, min_backoff=0.2, max_backoff=1)
        )
        screen = FakeScreen(session, LIVE_URL, name)
        try:
            await create_profile(session, LIVE_URL, name)
            # Discovery: an offline player appears on the stream and in the list.
            await wait_for(lambda: any(e.id == pid and e.state == "offline" for e in events))
            assert any(p.id == pid for p in await client.get_players())

            # Offline: play is not delivered.
            res = await client.play(pid, sound="chime")
            assert (res.delivered, res.reason) == (0, "offline")

            await screen.start()
            first_online = await wait_for(
                lambda: next((e for e in events if e.id == pid and e.online), None)
            )
            print("first online event after an offline play:", first_online.state, first_online.media)

            # play url -> the screen gets it, fetches it, reports playing.
            res = await client.play(pid, url=f"{LIVE_URL}/sounds/beep.wav", title="Beep!")
            assert (res.delivered, res.reason) == (1, None)
            await wait_for(lambda: screen.commands and screen.commands[-1]["cmd"] == "play")
            cmd = screen.commands[-1]
            assert cmd["title"] == "Beep!" and cmd["announce"] is False
            await wait_for(lambda: screen.fetched)
            assert screen.fetched[-1][1] == 200
            playing = await wait_for(
                lambda: next(
                    (e for e in reversed(events)
                     if e.id == pid and e.state == "playing" and e.media and e.media.title == "Beep!"),
                    None,
                )
            )
            assert playing.position_at

            # sound + announce + per-play volume x player volume
            await client.set_volume(pid, volume=0.5)
            await client.play(pid, sound="ding_dong", volume=0.8, announce=True)
            cmd = await wait_for(lambda: [c for c in screen.commands if c.get("announce")])
            assert cmd[-1]["url"] == "/sounds/ding_dong.wav" and cmd[-1]["volume"] == 0.4

            # pause / resume / stop round trips via the screen's reports
            await client.pause(pid)
            await wait_for(lambda: any(e.id == pid and e.state == "paused" for e in events[-3:]))
            await client.resume(pid)
            await wait_for(lambda: events[-1].id == pid and events[-1].state == "playing")
            await client.stop(pid)
            await wait_for(lambda: events[-1].id == pid and events[-1].state == "idle")

            # volume / mute round trip
            await client.set_volume(pid, volume=0.3, muted=True)
            await wait_for(lambda: any(e.id == pid and e.volume == 0.3 and e.muted for e in events))
            await client.set_volume(pid, muted=False)
            await wait_for(lambda: events[-1].id == pid and not events[-1].muted)
            vol_cmd = [c for c in screen.commands if c["cmd"] == "volume"][-1]
            assert (vol_cmd["volume"], vol_cmd["muted"]) == (0.3, False)

            # errors
            with pytest.raises(CamwallRequestError):
                await client.play(pid, url="ftp://nope")
            with pytest.raises(CamwallNotFoundError):
                await client.play(pid, sound="no_such_sound")
            with pytest.raises(CamwallNotFoundError):
                await client.stop("profile_does-not-exist")

            # profile deleted -> "removed" on the stream
            await screen.stop()
            await delete_profile(session, LIVE_URL, name)
            await wait_for(lambda: any(e.id == pid and e.removed for e in events))
        finally:
            await screen.stop()
            stream.cancel()
            await delete_profile(session, LIVE_URL, name)


@live
async def test_client_blocked_reason():
    host, port = host_port(LIVE_URL)
    async with aiohttp.ClientSession() as session:
        client = CamwallClient(session, host, port)
        name = new_profile_name()
        pid = f"profile_{name}"
        screen = FakeScreen(session, LIVE_URL, name, blocked=True)
        try:
            await create_profile(session, LIVE_URL, name)
            await screen.start()
            await client.play(pid, sound="chime")  # first play: screen reports blocked
            await wait_for(lambda: screen.commands)
            await wait_for_state(client, pid, "blocked")
            res = await client.play(pid, sound="chime")
            assert res.reason == "blocked" and res.delivered == 1
        finally:
            await screen.stop()
            await delete_profile(session, LIVE_URL, name)


async def wait_for_state(client: CamwallClient, pid: str, state: str) -> None:
    for _ in range(100):
        if any(p.id == pid and p.state == state for p in await client.get_players()):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{pid} never reached {state}")


@keyed
async def test_client_key_enforced():
    host, port = host_port(KEYED_URL)
    async with aiohttp.ClientSession() as session:
        auth = await admin_login(session, KEYED_URL, KEYED_PASSWORD)
        async with session.put(
            f"{KEYED_URL}/api/access", json={"trigger_key_required": True}, headers=auth
        ) as r:
            key = (await r.json())["trigger_key"]
        try:
            await CamwallClient(session, host, port, key).check_key()
            for bad in (None, "wrong-key"):
                client = CamwallClient(session, host, port, bad)
                with pytest.raises(CamwallAuthError):
                    await client.check_key()
                with pytest.raises(CamwallAuthError):
                    await client.play("all", sound="chime")
                await client.get_players()  # reads stay open
        finally:
            async with session.put(
                f"{KEYED_URL}/api/access", json={"trigger_key_required": False}, headers=auth
            ):
                pass
        await CamwallClient(session, host, port, None).check_key()


# ---------------------------------------------------------------- Home Assistant


async def _add_entry(hass, base: str, key: str = ""):
    host, port = host_port(base)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_KEY: key}
    )
    return result


async def _wait_state(hass, entity_id, predicate, timeout=8.0):
    return await wait_for(
        lambda: (s := hass.states.get(entity_id)) is not None and predicate(s) and s, timeout
    )


async def _call(hass, service, entity_id, **data):
    await hass.services.async_call(MP_DOMAIN, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True)


@live
async def test_ha_against_live_server(hass, hass_client_no_auth):
    # Serve HA's HTTP app on a real port and use it as the internal URL, so
    # the fake screen can fetch TTS audio the way a tablet would.
    assert await async_setup_component(hass, "http", {})
    http_client = await hass_client_no_auth()
    internal = f"http://127.0.0.1:{http_client.port}"
    await async_process_ha_core_config(hass, {"internal_url": internal})

    async with aiohttp.ClientSession() as session:
        name = new_profile_name()
        entity_id = f"media_player.{name.replace('-', '_')}"
        screen = FakeScreen(session, LIVE_URL, name)
        await create_profile(session, LIVE_URL, name)
        try:
            result = await _add_entry(hass, LIVE_URL)
            assert result["type"] is FlowResultType.CREATE_ENTRY, result
            async with session.get(f"{LIVE_URL}/api/info") as r:
                server_id = (await r.json())["server_id"]
            entry = result["result"]
            assert entry.unique_id == server_id
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED

            # Same server again -> already configured.
            again = await _add_entry(hass, LIVE_URL)
            assert again["type"] is FlowResultType.ABORT

            # Discovery: profile player exists, offline -> unavailable.
            await _wait_state(hass, entity_id, lambda s: s.state == STATE_UNAVAILABLE)
            hub = next(
                d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
                if (DOMAIN, entry.entry_id) in d.identifiers
            )
            assert hub.name == "Camwall" and hub.sw_version

            # Offline -> unavailable, so HA itself skips service calls to it; the
            # "offline" reason path is exercised directly on the entity instead.
            ent = hass.data["entity_components"]["media_player"].get_entity(entity_id)
            with pytest.raises(HomeAssistantError) as err:
                await ent.async_play_media("sound", "camwall://sound/chime")
            assert err.value.translation_key == "play_offline"

            # Screen connects -> push -> available. (camwall currently shows it as
            # "playing" the sound from the undelivered offline play above.)
            await screen.start()
            await _wait_state(hass, entity_id, lambda s: s.state != STATE_UNAVAILABLE)

            # Play a camwall sound.
            await _call(hass, SERVICE_PLAY_MEDIA, entity_id,
                        **{ATTR_MEDIA_CONTENT_ID: "camwall://sound/chime", ATTR_MEDIA_CONTENT_TYPE: "sound",
                           ATTR_MEDIA_EXTRA: {"volume": 0.5}})
            # camwall marks it playing at once; the screen's report adds duration.
            s = await _wait_state(
                hass, entity_id,
                lambda s: s.state == "playing" and s.attributes.get("media_duration") == 3,
            )
            assert s.attributes["media_title"] == "Chime"
            assert s.attributes["media_duration"] == 3
            assert s.attributes["media_position_updated_at"] is not None
            assert screen.commands[-1]["url"] == "/sounds/chime.wav"
            assert screen.commands[-1]["volume"] == 0.5

            # Plain URL.
            await _call(hass, SERVICE_PLAY_MEDIA, entity_id,
                        **{ATTR_MEDIA_CONTENT_ID: f"{LIVE_URL}/sounds/beep.wav", ATTR_MEDIA_CONTENT_TYPE: "music"})
            await wait_for(lambda: screen.commands[-1].get("url") == f"{LIVE_URL}/sounds/beep.wav")

            # Pause / play / stop.
            await _call(hass, SERVICE_MEDIA_PAUSE, entity_id)
            await _wait_state(hass, entity_id, lambda s: s.state == "paused")
            await _call(hass, SERVICE_MEDIA_PLAY, entity_id)
            await _wait_state(hass, entity_id, lambda s: s.state == "playing")
            await _call(hass, SERVICE_MEDIA_STOP, entity_id)
            await _wait_state(hass, entity_id, lambda s: s.state == "idle")

            # Volume / mute round trip.
            await _call(hass, SERVICE_VOLUME_SET, entity_id, **{ATTR_MEDIA_VOLUME_LEVEL: 0.35})
            await _wait_state(hass, entity_id, lambda s: s.attributes.get("volume_level") == 0.35)
            await _call(hass, SERVICE_VOLUME_MUTE, entity_id, **{ATTR_MEDIA_VOLUME_MUTED: True})
            await _wait_state(hass, entity_id, lambda s: s.attributes.get("is_volume_muted") is True)
            await _call(hass, SERVICE_VOLUME_MUTE, entity_id, **{ATTR_MEDIA_VOLUME_MUTED: False})
            await _wait_state(hass, entity_id, lambda s: s.attributes.get("is_volume_muted") is False)
            await _call(hass, SERVICE_VOLUME_SET, entity_id, **{ATTR_MEDIA_VOLUME_LEVEL: 1.0})

            # TTS through the real tts + media_source path, announce=True.
            assert await async_setup_component(hass, "homeassistant", {})
            assert await async_setup_component(hass, "tts", {"tts": {"platform": "demo"}})
            await hass.async_block_till_done()
            await hass.services.async_call(
                "tts", "demo_say", {ATTR_ENTITY_ID: entity_id, "message": "Someone is at the door"},
                blocking=True,
            )
            cmd = await wait_for(lambda: [c for c in screen.commands if c.get("announce")])
            assert cmd[-1]["url"].startswith(f"{internal}/api/tts_proxy/")
            assert cmd[-1]["title"] == "Announcement"
            fetched = await wait_for(lambda: [f for f in screen.fetched if "/api/tts_proxy/" in f[0]])
            url, status, size, ctype = fetched[-1]
            assert status == 200 and size > 1000 and ctype.startswith("audio/"), fetched[-1]

            # Announce flag also on a plain play.
            await _call(hass, SERVICE_PLAY_MEDIA, entity_id,
                        **{ATTR_MEDIA_CONTENT_ID: "camwall://sound/beep", ATTR_MEDIA_CONTENT_TYPE: "sound",
                           ATTR_MEDIA_ANNOUNCE: True})
            await wait_for(lambda: screen.commands[-1].get("url") == "/sounds/beep.wav"
                           and screen.commands[-1].get("announce") is True)

            # Profile deleted -> entity and device removed at once (push).
            await screen.stop()
            await delete_profile(session, LIVE_URL, name)
            await wait_for(lambda: hass.states.get(entity_id) is None)
            assert er.async_get(hass).async_get(entity_id) is None

            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
        finally:
            await screen.stop()
            await delete_profile(session, LIVE_URL, name)


@live
async def test_ha_blocked_screen(hass):
    await async_process_ha_core_config(hass, {"internal_url": "http://127.0.0.1:8123"})
    async with aiohttp.ClientSession() as session:
        name = new_profile_name()
        entity_id = f"media_player.{name.replace('-', '_')}"
        screen = FakeScreen(session, LIVE_URL, name, blocked=True)
        await create_profile(session, LIVE_URL, name)
        try:
            await screen.start()
            result = await _add_entry(hass, LIVE_URL)
            entry = result["result"]
            await hass.async_block_till_done()
            await _wait_state(hass, entity_id, lambda s: s.state == "idle")
            # The first play gets delivered; the screen reports "blocked".
            await _call(hass, SERVICE_PLAY_MEDIA, entity_id,
                        **{ATTR_MEDIA_CONTENT_ID: "camwall://sound/chime", ATTR_MEDIA_CONTENT_TYPE: "sound"})
            s = await _wait_state(hass, entity_id, lambda s: s.attributes.get("audio_blocked") is True)
            assert s.state == "idle"
            with pytest.raises(HomeAssistantError) as err:
                await _call(hass, SERVICE_PLAY_MEDIA, entity_id,
                            **{ATTR_MEDIA_CONTENT_ID: "camwall://sound/chime", ATTR_MEDIA_CONTENT_TYPE: "sound"})
            assert err.value.translation_key == "play_blocked"
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
        finally:
            await screen.stop()
            await delete_profile(session, LIVE_URL, name)


@keyed
async def test_ha_key_on_off(hass):
    async with aiohttp.ClientSession() as session:
        auth = await admin_login(session, KEYED_URL, KEYED_PASSWORD)
        async with session.put(
            f"{KEYED_URL}/api/access", json={"trigger_key_required": True}, headers=auth
        ) as r:
            key = (await r.json())["trigger_key"]
        try:
            result = await _add_entry(hass, KEYED_URL, "wrong")
            assert result["errors"] == {"base": "invalid_auth"}
            result = await _add_entry(hass, KEYED_URL, "")
            assert result["errors"] == {"base": "invalid_auth"}
            result = await _add_entry(hass, KEYED_URL, key)
            assert result["type"] is FlowResultType.CREATE_ENTRY
            entry = result["result"]
            await hass.async_block_till_done()

            # Key rotated on the camwall side -> next command fails, reauth starts.
            async with session.put(
                f"{KEYED_URL}/api/access", json={"regenerate": True}, headers=auth
            ) as r:
                new_key = (await r.json())["trigger_key"]
            name = new_profile_name()
            await create_profile(session, KEYED_URL, name, headers=auth)
            entity_id = f"media_player.{name.replace('-', '_')}"
            try:
                await wait_for(lambda: hass.states.get(entity_id) is not None)
                # No screen is attached, so the entity is unavailable and HA would
                # skip a service call; call the entity directly.
                ent = hass.data["entity_components"]["media_player"].get_entity(entity_id)
                with pytest.raises(HomeAssistantError) as err:
                    await ent.async_media_stop()
                assert err.value.translation_key == "invalid_auth"
                await hass.async_block_till_done()
                flows = [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == "reauth"]
                assert flows
                result = await hass.config_entries.flow.async_configure(
                    flows[0]["flow_id"], {CONF_ACCESS_KEY: new_key}
                )
                assert result["reason"] == "reauth_successful"
                await hass.async_block_till_done()
                ent = hass.data["entity_components"]["media_player"].get_entity(entity_id)
                await ent.async_media_stop()  # works with the new key
            finally:
                await delete_profile(session, KEYED_URL, name, headers=auth)
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
        finally:
            async with session.put(
                f"{KEYED_URL}/api/access", json={"trigger_key_required": False}, headers=auth
            ):
                pass
