"""Media player entities: one per camwall audio player (wall screen or profile)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote, urlsplit

from homeassistant.components import media_source
from homeassistant.components.media_player import (
    ATTR_MEDIA_ANNOUNCE,
    ATTR_MEDIA_EXTRA,
    BrowseError,
    BrowseMedia,
    MediaClass,
    MediaPlayerDeviceClass,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    async_process_play_media_url,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api import (
    REASON_BLOCKED,
    STATE_BLOCKED,
    STATE_OFFLINE,
    STATE_PAUSED,
    STATE_PLAYING,
    CamwallAuthError,
    CamwallError,
    CamwallPlayer,
    CamwallPlayResult,
)
from .const import (
    ATTR_AUDIO_BLOCKED,
    ATTR_KIND,
    DOMAIN,
    ISSUE_AUDIO_BLOCKED,
    MANUFACTURER,
    MEDIA_TYPE_SOUND,
    SOUND_PREFIX,
    SOUND_SCHEME,
    SOUNDS_ROOT_ID,
)
from .coordinator import CamwallConfigEntry, CamwallCoordinator

_LOGGER = logging.getLogger(__name__)

# Commands go over HTTP to one server; no need to serialize them.
PARALLEL_UPDATES = 0

SUPPORTED_FEATURES = (
    MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
)

_HAS_VIA_DEVICE_ID = "via_device_id" in DeviceInfo.__annotations__

# Players whose "blocked" state was already logged in this HA run.
_BLOCKED_LOGGED: set[str] = set()


def _device_identifier(entry_id: str, player_id: str) -> str:
    return f"{entry_id}-{player_id}"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: CamwallConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add a media player per camwall player; follow the list as it changes."""
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def _sync_players() -> None:
        current = set(coordinator.data or {})
        new = current - known
        if new:
            known.update(new)
            async_add_entities(CamwallMediaPlayer(coordinator, pid) for pid in sorted(new))
        gone = known - current
        if gone:
            dev_reg = dr.async_get(hass)
            gone_idents = {(DOMAIN, _device_identifier(entry.entry_id, pid)) for pid in gone}
            for pid in gone:
                known.discard(pid)
                _async_delete_blocked_issue(hass, entry.entry_id, pid)
            # async_get_device(identifiers=...) is deprecated since 2026.8;
            # scanning this entry's devices works on old and new versions.
            for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
                if device.identifiers & gone_idents:
                    # Removing the device also removes its entity.
                    dev_reg.async_remove_device(device.id)

    _sync_players()
    entry.async_on_unload(coordinator.async_add_listener(_sync_players))


def _issue_id(entry_id: str, player_id: str) -> str:
    return f"{ISSUE_AUDIO_BLOCKED}_{entry_id}_{player_id}"


@callback
def _async_delete_blocked_issue(hass: HomeAssistant, entry_id: str, player_id: str) -> None:
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry_id, player_id))


class CamwallMediaPlayer(CoordinatorEntity[CamwallCoordinator], MediaPlayerEntity):
    """A camwall wall screen (or screen profile) that can play audio."""

    _attr_has_entity_name = True
    _attr_name = None  # the entity is the device's main feature
    _attr_translation_key = "screen"
    _attr_device_class = MediaPlayerDeviceClass.SPEAKER
    _attr_supported_features = SUPPORTED_FEATURES
    _attr_media_content_type = MediaType.MUSIC

    def __init__(self, coordinator: CamwallCoordinator, player_id: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._player_id = player_id
        self._attr_unique_id = _device_identifier(entry.entry_id, player_id)
        player = self._player
        kind = player.kind if player else "device"
        name = player.name if player else player_id
        device_info = DeviceInfo(
            identifiers={(DOMAIN, _device_identifier(entry.entry_id, player_id))},
            manufacturer=MANUFACTURER,
            model="Screen profile (all its screens)" if kind == "profile" else "Wall screen",
            name=name,
            configuration_url=coordinator.client.base_url,
        )
        # HA 2026.8 replaced DeviceInfo "via_device" (identifier tuple) with
        # "via_device_id" (registry id); "via_device" stops working in 2027.8.
        if _HAS_VIA_DEVICE_ID:
            if coordinator.hub_device_id:
                device_info["via_device_id"] = coordinator.hub_device_id
        else:
            device_info["via_device"] = (DOMAIN, entry.entry_id)  # type: ignore[typeddict-unknown-key]
        self._attr_device_info = device_info
        self._last_position: tuple[float | None, float | None] | None = None
        self._update_from_player()

    @property
    def _player(self) -> CamwallPlayer | None:
        return (self.coordinator.data or {}).get(self._player_id)

    @property
    def available(self) -> bool:
        player = self._player
        return (
            super().available
            and player is not None
            and player.online
            and player.state != STATE_OFFLINE
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        if self._player is None:
            return  # about to be removed by _sync_players
        self._update_from_player()
        super()._handle_coordinator_update()

    def _update_from_player(self) -> None:
        player = self._player
        if player is None:
            return
        if player.state == STATE_PLAYING:
            self._attr_state = MediaPlayerState.PLAYING
        elif player.state == STATE_PAUSED:
            self._attr_state = MediaPlayerState.PAUSED
        else:  # idle, blocked (offline is reported as unavailable)
            self._attr_state = MediaPlayerState.IDLE
        self._attr_volume_level = player.volume
        self._attr_is_volume_muted = player.muted
        media = player.media
        active = player.state in (STATE_PLAYING, STATE_PAUSED)
        if media is not None and active:
            self._attr_media_title = media.title or media.sound or _url_title(media.url)
            self._attr_media_content_id = media.url or (
                f"{SOUND_PREFIX}{media.sound}" if media.sound else None
            )
        else:
            self._attr_media_title = None
            self._attr_media_content_id = None
        self._attr_media_duration = int(player.duration) if active and player.duration else None
        if active and player.position is not None:
            measured = (player.position, player.position_at)
            if measured != self._last_position:
                self._attr_media_position = int(player.position)
                # camwall says when the position was measured (positions do
                # not tick); fall back to "now" for servers that do not.
                self._attr_media_position_updated_at = (
                    dt_util.utc_from_timestamp(player.position_at)
                    if player.position_at
                    else dt_util.utcnow()
                )
            self._last_position = measured
        else:
            self._attr_media_position = None
            self._attr_media_position_updated_at = None
            self._last_position = None
        self._attr_extra_state_attributes = {
            ATTR_AUDIO_BLOCKED: player.state == STATE_BLOCKED,
            ATTR_KIND: player.kind,
        }
        self._track_blocked(player)

    def _track_blocked(self, player: CamwallPlayer) -> None:
        if self.hass is None:
            return
        entry = self.coordinator.config_entry
        issue_id = _issue_id(entry.entry_id, player.id)
        if player.state == STATE_BLOCKED:
            if issue_id not in _BLOCKED_LOGGED:
                _BLOCKED_LOGGED.add(issue_id)
                _LOGGER.warning(
                    "camwall screen '%s' cannot play sound until someone taps the "
                    "screen once (browser autoplay rule). Fix it for good by allowing "
                    "autoplay in the kiosk browser (Fully Kiosk: 'Autoplay Audio' / "
                    "'Autoplay Videos'; Chrome: --autoplay-policy=no-user-gesture-required)",
                    player.name,
                )
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_AUDIO_BLOCKED,
                translation_placeholders={"name": player.name},
            )
        elif player.state == STATE_PLAYING:
            # Sound worked, so the block is gone.
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        if (player := self._player) is not None:
            self._track_blocked(player)

    async def _call(self, coro_factory: Callable[[], Any]) -> Any:
        try:
            result = await coro_factory()
        except CamwallAuthError as err:
            self.coordinator.config_entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="invalid_auth"
            ) from err
        except CamwallError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        if not self.coordinator.push_connected:
            await self.coordinator.async_request_refresh()
        return result

    async def _play(self, **params: Any) -> None:
        """Send a play command; fail loudly if no screen can play it."""
        result: CamwallPlayResult = await self._call(
            lambda: self.coordinator.client.play(self._player_id, **params)
        )
        player = self._player
        name = player.name if player else self._player_id
        if result.reason == REASON_BLOCKED:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="play_blocked",
                translation_placeholders={"name": name},
            )
        if result.reason is not None or result.delivered == 0:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="play_offline",
                translation_placeholders={"name": name},
            )

    async def async_media_play(self) -> None:
        await self._call(lambda: self.coordinator.client.resume(self._player_id))

    async def async_media_pause(self) -> None:
        await self._call(lambda: self.coordinator.client.pause(self._player_id))

    async def async_media_stop(self) -> None:
        await self._call(lambda: self.coordinator.client.stop(self._player_id))

    async def async_set_volume_level(self, volume: float) -> None:
        await self._call(
            lambda: self.coordinator.client.set_volume(self._player_id, volume=volume)
        )

    async def async_mute_volume(self, mute: bool) -> None:
        await self._call(
            lambda: self.coordinator.client.set_volume(self._player_id, muted=mute)
        )

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Play a URL, a media-source item (TTS, local media) or a camwall sound.

        Optional "extra" keys: title, volume (0..1, this play only), loop.
        With announce, camwall pauses what is playing, plays this, then
        resumes.
        """
        extra: dict[str, Any] = kwargs.get(ATTR_MEDIA_EXTRA) or {}
        announce = bool(kwargs.get(ATTR_MEDIA_ANNOUNCE))
        title = extra.get("title")
        volume = extra.get("volume")
        loop = extra.get("loop")
        if volume is not None:
            try:
                volume = float(volume)
            except (TypeError, ValueError) as err:
                raise HomeAssistantError(f"Invalid volume {volume!r}") from err

        common = {"title": title, "volume": volume, "loop": loop, "announce": announce}
        sound = _sound_id(media_type, media_id)
        if sound is not None:
            await self._play(sound=sound, **common)
            return

        if media_source.is_media_source_id(media_id):
            try:
                play_item = await media_source.async_resolve_media(
                    self.hass, media_id, self.entity_id
                )
            except media_source.MediaSourceError as err:
                raise HomeAssistantError(str(err)) from err
            media_id = play_item.url
            if title is None and not announce:
                title = _url_title(media_id)
        elif media_id.startswith("/sounds/"):
            # A path inside camwall's own sound folder: camwall serves it.
            await self._play(url=media_id, **common)
            return

        # Relative HA paths -> absolute URL the tablet can fetch (signed if
        # the path needs auth). Uses HA's internal URL first.
        url = async_process_play_media_url(self.hass, media_id)
        if not url.startswith(("http://", "https://")):
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="unsupported_media",
                translation_placeholders={"media_id": media_id},
            )
        if title is None:
            title = "Announcement" if announce else _url_title(url)
        common["title"] = title
        await self._play(url=url, **common)

    async def async_browse_media(
        self,
        media_content_type: MediaType | str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        """Root: camwall sounds + Home Assistant media sources (audio only)."""
        if media_content_id in (None, ""):
            children = [_sounds_folder()]
            try:
                ms_root = await media_source.async_browse_media(
                    self.hass, None, content_filter=_audio_only
                )
            except BrowseError:
                ms_root = None
            if ms_root is not None:
                if ms_root.domain is None and ms_root.children:
                    # Several sources: list them directly next to our sounds.
                    children.extend(ms_root.children)
                else:
                    children.append(ms_root)
            return BrowseMedia(
                media_class=MediaClass.DIRECTORY,
                media_content_id="",
                media_content_type="",
                title="camwall",
                can_play=False,
                can_expand=True,
                children=children,
                children_media_class=MediaClass.DIRECTORY,
            )
        if media_content_id == SOUNDS_ROOT_ID:
            try:
                sounds = await self.coordinator.client.get_sounds()
            except CamwallError as err:
                raise BrowseError(f"Cannot read camwall sounds: {err}") from err
            folder = _sounds_folder()
            folder.children = [
                BrowseMedia(
                    media_class=MediaClass.MUSIC,
                    media_content_id=f"{SOUND_PREFIX}{sound.id}",
                    media_content_type=MEDIA_TYPE_SOUND,
                    title=sound.name,
                    can_play=True,
                    can_expand=False,
                )
                for sound in sounds
            ]
            return folder
        if media_source.is_media_source_id(media_content_id):
            return await media_source.async_browse_media(
                self.hass, media_content_id, content_filter=_audio_only
            )
        raise BrowseError(f"Unknown media id {media_content_id}")


def _sounds_folder() -> BrowseMedia:
    return BrowseMedia(
        media_class=MediaClass.DIRECTORY,
        media_content_id=SOUNDS_ROOT_ID,
        media_content_type=MEDIA_TYPE_SOUND,
        title="Camwall sounds",
        can_play=False,
        can_expand=True,
        children_media_class=MediaClass.MUSIC,
    )


def _audio_only(item: BrowseMedia) -> bool:
    return item.media_content_type.startswith("audio/")


def _sound_id(media_type: str, media_id: str) -> str | None:
    if media_id.startswith(SOUND_PREFIX):
        return unquote(media_id[len(SOUND_PREFIX) :]) or None
    if media_id.startswith(SOUND_SCHEME):
        return None
    if media_type == MEDIA_TYPE_SOUND and "/" not in media_id and ":" not in media_id:
        return media_id or None
    return None


def _url_title(url: str | None) -> str | None:
    if not url:
        return None
    path = urlsplit(url).path
    name = unquote(path.rsplit("/", 1)[-1])
    return name or None
