"""Ringing, monitoring-session and microphone binary sensors."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import C100xEntity


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub, eid = entry.runtime_data, entry.entry_id
    async_add_entities(
        [
            Ringing(hub, f"{eid}-ringing", "Ringing"),
            SessionSensor(hub, f"{eid}-monitoring-session", "Monitoring session"),
            MicSensor(hub, f"{eid}-microphone", "Microphone"),
        ]
    )


class Ringing(C100xEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.SOUND

    @property
    def is_on(self) -> bool:
        return self.hub.ringing


class SessionSensor(C100xEntity, BinarySensorEntity):
    _attr_icon = "mdi:video-wireless"

    @property
    def is_on(self) -> bool:
        return self.hub.session.active

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        session = self.hub.session
        return {
            "session_state": session.state,
            "last_error": session.last_error,
            "session_error": session.session_error,
        }


class MicSensor(C100xEntity, BinarySensorEntity):
    _attr_icon = "mdi:microphone"

    @property
    def is_on(self) -> bool:
        return self.hub.session.mic_on
