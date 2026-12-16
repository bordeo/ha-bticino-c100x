"""Shared names for the BTicino Classe 100X integration.

This is the only module that imports ``legrand_constants`` (Legrand/BTicino
application identifiers, not covered by the MIT licence). Other modules read
those values through :func:`legrand` at call time, which keeps them in one
file and lets tests swap them for dummies.
"""

from __future__ import annotations

from typing import Any, Final

from . import legrand_constants as _legrand

DOMAIN: Final = "bticino_c100x"
VERSION: Final = "0.4.0"
USER_AGENT_SIP: Final = f"ha-bticino-c100x/{VERSION}"

# Config entry data keys
CONF_HOME_ID: Final = "home_id"
CONF_GATEWAY_ID: Final = "gateway_id"
CONF_LOCK_IDS: Final = "lock_ids"
CONF_ACCESS_TOKEN: Final = "access_token"
CONF_REFRESH_TOKEN: Final = "refresh_token"
CONF_TOKEN_EXPIRES_AT: Final = "token_expires_at"

# Options
CONF_AUDIO_GAIN_DB: Final = "audio_gain_db"
CONF_TURN_KEY_ID: Final = "cloudflare_turn_key_id"
CONF_TURN_API_TOKEN: Final = "cloudflare_turn_api_token"
DEFAULT_AUDIO_GAIN_DB: Final = 12
AUDIO_GAIN_MIN: Final = -12
AUDIO_GAIN_MAX: Final = 24

# Events, signals, URLs
EVENT_RING: Final = f"{DOMAIN}_ring"
TRIGGER_RING: Final = "ring"
CARD_FILENAME: Final = "bticino-c100x-card.js"
CARD_URL: Final = f"/{DOMAIN}/{CARD_FILENAME}"
STORAGE_VERSION: Final = 1

MANUFACTURER: Final = "BTicino"
DEVICE_MODEL: Final = "Classe 100X (firmware 1.x)"

RING_WINDOW_SECONDS: Final = 5.0
RING_MEMORY: Final = 100

# Session states and allowlisted media error codes (03 §7)
STATE_IDLE: Final = "idle"
STATE_CONNECTING: Final = "connecting"
STATE_STREAMING: Final = "streaming"
STATE_ENDING: Final = "ending"
STATE_ERROR: Final = "error"

# Stable last_error codes exposed to the UI; anything else becomes "internal".
_ERROR_CODE_TEXT = """
    internal
    sip_timeout sip_disconnected
    sdp_invalid unsupported_audio_codec stun_failed
    no_video video_timeout ffmpeg_exit
"""
FIXED_ERROR_CODES: Final = frozenset(_ERROR_CODE_TEXT.split())


def safe_error_code(code: str | None) -> str | None:
    """Return ``code`` if it is on the allowlist, else ``internal``."""
    if code is None:
        return None
    if code in FIXED_ERROR_CODES:
        return code
    prefix = "sip_rejected_"
    if code.startswith(prefix) and code[len(prefix) :].isdigit():
        return code
    return "internal"


def signal_update(entry_id: str) -> str:
    """Dispatcher signal used to push state to the entities of one entry."""
    return f"{DOMAIN}_update_{entry_id}"


def legrand(name: str) -> Any:
    """Read one Legrand application constant (never log the result)."""
    return getattr(_legrand, name)
