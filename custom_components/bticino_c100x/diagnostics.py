"""Config entry diagnostics without ids, keys or SDP (spec 05 §7)."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

_HIDDEN_GROUPS = (
    "username password sip_password client_secret",
    "home_id gateway_id lock_ids",
    "token access_token refresh_token token_expires_at",
    "cloudflare_turn_key_id cloudflare_turn_api_token",
)
REDACT = frozenset(word for group in _HIDDEN_GROUPS for word in group.split())
_MASK = "**REDACTED**"


def _scrub(data: dict[str, Any]) -> dict[str, Any]:
    cleaned = dict(async_redact_data(data, REDACT))
    for key in [k for k in cleaned if "token" in k.lower()]:
        cleaned[key] = _MASK
    return cleaned


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    hub = getattr(entry, "runtime_data", None)
    turn = hass.data.get(DOMAIN, {}).get("turn")
    result: dict[str, Any] = {
        "entry": {"data": _scrub(dict(entry.data)), "options": _scrub(dict(entry.options))},
        "turn_configured": turn is not None,
    }
    if hub is not None:
        result.update(hub.diagnostics_snapshot())
    return result
