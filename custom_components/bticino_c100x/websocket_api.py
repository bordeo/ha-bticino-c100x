"""Websocket commands used by the Lovelace card (spec 05 §6)."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN, safe_error_code
from .session import SessionError
from .webrtc import WebRtcError

_LOGGER = logging.getLogger(__name__)
_SAFE_MIC_CODES = {
    "microphone_in_use", "no_audio_track", "not_owner", "negotiate_first",
    "session_inactive", "microphone_failed",
}


def _hub(hass: HomeAssistant, entry_id: str) -> Any | None:
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
        return None
    return getattr(entry, "runtime_data", None)


def _command(kind: str, **fields: Any) -> dict[Any, Any]:
    schema: dict[Any, Any] = {vol.Required("type"): f"{DOMAIN}/{kind}",
                              vol.Required("entry_id"): str}
    schema.update({vol.Required(name): validator for name, validator in fields.items()})
    return schema


@callback
def async_register_commands(hass: HomeAssistant) -> None:
    for handler in (ws_status, ws_start, ws_end, ws_mic_negotiate, ws_mic_set):
        websocket_api.async_register_command(hass, handler)


@websocket_api.websocket_command(_command("status"))
@callback
def ws_status(hass: HomeAssistant, conn: websocket_api.ActiveConnection, msg: dict) -> None:
    hub = _hub(hass, msg["entry_id"])
    if hub is None:
        conn.send_error(msg["id"], "not_found", "entry not found")
        return
    conn.send_result(
        msg["id"],
        {
            "registered": hub.registered,
            "session": hub.session.state,
            "microphone": hub.session.mic_on,
            "microphone_busy": hub.mic.busy,
            "viewers": hub.session.viewers,
        },
    )


@websocket_api.websocket_command(_command("start", camera_id=str))
@websocket_api.async_response
async def ws_start(hass: HomeAssistant, conn: websocket_api.ActiveConnection, msg: dict) -> None:
    hub = _hub(hass, msg["entry_id"])
    if hub is None:
        conn.send_error(msg["id"], "not_found", "entry not found")
        return
    try:
        await hub.session.start(msg["camera_id"])
    except SessionError as err:
        code = err.code if err.code in ("session_active", "unknown_camera") else (
            safe_error_code(err.code) or "internal")
        conn.send_error(msg["id"], "start_failed", code)
        return
    conn.send_result(msg["id"])


@websocket_api.websocket_command(_command("end"))
@websocket_api.async_response
async def ws_end(hass: HomeAssistant, conn: websocket_api.ActiveConnection, msg: dict) -> None:
    hub = _hub(hass, msg["entry_id"])
    if hub is None:
        conn.send_error(msg["id"], "not_found", "entry not found")
        return
    try:
        await hub.session.end()
    except Exception:  # noqa: BLE001
        conn.send_error(msg["id"], "end_failed", "internal")
        return
    conn.send_result(msg["id"])


@websocket_api.websocket_command(_command("microphone/negotiate", owner=str, offer=str))
@websocket_api.async_response
async def ws_mic_negotiate(
    hass: HomeAssistant, conn: websocket_api.ActiveConnection, msg: dict
) -> None:
    hub = _hub(hass, msg["entry_id"])
    if hub is None:
        conn.send_error(msg["id"], "not_found", "entry not found")
        return
    try:
        answer = await hub.mic.negotiate(msg["owner"], msg["offer"])
    except WebRtcError as err:
        code = err.code if err.code in _SAFE_MIC_CODES else "microphone_failed"
        conn.send_error(msg["id"], "microphone_failed", code)
        return
    conn.send_result(msg["id"], {"answer": answer})


@websocket_api.websocket_command(_command("microphone/set", owner=str, enabled=bool))
@websocket_api.async_response
async def ws_mic_set(hass: HomeAssistant, conn: websocket_api.ActiveConnection, msg: dict) -> None:
    hub = _hub(hass, msg["entry_id"])
    if hub is None:
        conn.send_error(msg["id"], "not_found", "entry not found")
        return
    try:
        await hub.mic.set(msg["owner"], msg["enabled"])
    except WebRtcError as err:
        code = err.code if err.code in _SAFE_MIC_CODES else "microphone_failed"
        conn.send_error(msg["id"], "microphone_failed", code)
        return
    conn.send_result(msg["id"])
