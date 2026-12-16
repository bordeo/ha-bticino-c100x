"""Common entity plumbing: device info and push updates."""

from __future__ import annotations

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DEVICE_MODEL, DOMAIN, MANUFACTURER, signal_update
from .hub import C100xHub


class C100xEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    needs_sip = False  # [NEW] buttons and camera follow SIP registration

    def __init__(self, hub: C100xHub, unique_id: str, name: str) -> None:
        self.hub = hub
        self._attr_unique_id = unique_id
        self._attr_name = name
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, hub.gateway_id)},
            manufacturer=MANUFACTURER,
            model=DEVICE_MODEL,
            name=hub.entry.title or "BTicino C100X",
        )

    @property
    def available(self) -> bool:
        return self.hub.registered if self.needs_sip else True

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, signal_update(self.hub.entry.entry_id), self.async_write_ha_state
            )
        )
