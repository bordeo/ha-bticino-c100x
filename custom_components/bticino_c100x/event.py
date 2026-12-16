"""Doorbell event entity."""

from __future__ import annotations

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import C100xEntity
from .hub import signal_ring


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    async_add_entities([Doorbell(entry.runtime_data, f"{entry.entry_id}-doorbell", "Doorbell")])


class Doorbell(C100xEntity, EventEntity):
    _attr_device_class = EventDeviceClass.DOORBELL
    _attr_event_types = ["ring"]

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_ring(self.hub.entry.entry_id), self._rang
            )
        )

    @callback
    def _rang(self) -> None:
        self._trigger_event("ring")
        self.async_write_ha_state()
