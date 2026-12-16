"""Diagnostic sensors: SIP registration, certificate expiry, last ring, last media error."""

from __future__ import annotations

from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import C100xEntity


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub, eid = entry.runtime_data, entry.entry_id
    async_add_entities(
        [
            Registration(hub, f"{eid}-sip-registration", "SIP registration"),
            CertExpiry(hub, f"{eid}-certificate-expiry", "SIP certificate expiry"),
            LastRing(hub, f"{eid}-last-ring", "Last ring"),
            LastMediaError(hub, f"{eid}-last-media-error", "Last media error"),
        ]
    )


class _Diag(C100xEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC


class Registration(_Diag):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["registered", "connecting", "disconnected", "error"]

    @property
    def native_value(self) -> str:
        return self.hub.sip_state


class CertExpiry(_Diag):
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        return self.hub.cert_expiry


class LastRing(_Diag):
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        return self.hub.last_ring


class LastMediaError(_Diag):
    _attr_icon = "mdi:alert-circle-outline"

    @property
    def native_value(self) -> str | None:
        return self.hub.session.last_error
