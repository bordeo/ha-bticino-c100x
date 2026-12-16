"""Device trigger ``ring`` for the door entry device."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.components.device_automation import DEVICE_TRIGGER_BASE_SCHEMA
from homeassistant.components.homeassistant.triggers import event as event_trigger
from homeassistant.const import CONF_DEVICE_ID, CONF_DOMAIN, CONF_PLATFORM, CONF_TYPE
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, EVENT_RING, TRIGGER_RING

TRIGGER_SCHEMA = DEVICE_TRIGGER_BASE_SCHEMA.extend(
    {vol.Required(CONF_TYPE): vol.In([TRIGGER_RING])}
)


def _gateway_of(hass: HomeAssistant, device_id: str) -> str | None:
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        return None
    return next((ident for dom, ident in device.identifiers if dom == DOMAIN), None)


def _ring_trigger(device_id: str) -> dict[str, Any]:
    trigger: dict[str, Any] = {CONF_TYPE: TRIGGER_RING, CONF_DEVICE_ID: device_id}
    trigger.update({CONF_DOMAIN: DOMAIN, CONF_PLATFORM: "device"})
    return trigger


async def async_get_triggers(hass: HomeAssistant, device_id: str) -> list[dict[str, Any]]:
    found = _gateway_of(hass, device_id)
    return [] if found is None else [_ring_trigger(device_id)]


async def async_attach_trigger(hass: HomeAssistant, config: ConfigType,
                               action: TriggerActionType,
                               trigger_info: TriggerInfo) -> CALLBACK_TYPE:
    """Translate the device trigger into an event trigger on the ring event."""
    raw = {
        event_trigger.CONF_PLATFORM: "event",
        event_trigger.CONF_EVENT_TYPE: EVENT_RING,
        event_trigger.CONF_EVENT_DATA: {"gateway_id": _gateway_of(hass, config[CONF_DEVICE_ID])},
    }
    validated = event_trigger.TRIGGER_SCHEMA(raw)
    return await event_trigger.async_attach_trigger(
        hass, validated, action, trigger_info, platform_type="device"
    )
