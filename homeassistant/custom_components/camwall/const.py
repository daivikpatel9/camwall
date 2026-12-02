"""Constants for the camwall integration."""

from datetime import timedelta
from typing import Final

DOMAIN: Final = "camwall"
MANUFACTURER: Final = "camwall"

CONF_ACCESS_KEY: Final = "access_key"
DEFAULT_PORT: Final = 8080

# Full re-read of the players list while the event stream is connected
# (catches screens that were removed) and while it is down (fallback polling).
POLL_INTERVAL_PUSH: Final = timedelta(minutes=5)
POLL_INTERVAL_FALLBACK: Final = timedelta(seconds=30)

# Media ids for camwall's own sound library.
SOUND_SCHEME: Final = "camwall://"
SOUND_PREFIX: Final = "camwall://sound/"
SOUNDS_ROOT_ID: Final = "camwall://sounds"
MEDIA_TYPE_SOUND: Final = "sound"

ATTR_AUDIO_BLOCKED: Final = "audio_blocked"
ATTR_KIND: Final = "camwall_kind"

ISSUE_AUDIO_BLOCKED: Final = "audio_blocked"
