"""Door release, staircase relay, start monitoring and end session buttons."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import staircase_label
from .entity import C100xEntity
from .hub import C100xHub
from .session import SessionError
from .sip import SipError


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub: C100xHub = entry.runtime_data
    eid = entry.entry_id
    names = {m.module_id: m.name for m in hub.topology.locks}
    entities: list[ButtonEntity] = []
    for index, lock_id in enumerate(hub.selected_lock_ids, start=1):
        label = "Release door" if len(hub.selected_lock_ids) == 1 else (
            f"Release {names.get(lock_id) or f'door {index}'}")
        entities.append(ReleaseButton(hub, f"{eid}-{lock_id}", label, lock_id))
    for unit in hub.topology.external_units:
        entities.append(StartButton(hub, f"{eid}-{unit.module_id}-start", "Start monitoring",
                                    unit.module_id))
        entities.append(EndButton(hub, f"{eid}-{unit.module_id}-end", "End session",
                                  unit.module_id))
    for relay in hub.topology.staircases:
        entities.append(
            StaircaseButton(
                hub,
                f"{eid}-{relay.module_id}-staircase",
                staircase_label(relay),
                relay.module_id,
            )
        )
    async_add_entities(entities)


class _Button(C100xEntity, ButtonEntity):
    needs_sip = True

    def __init__(self, hub: C100xHub, unique_id: str, name: str, target: str) -> None:
        super().__init__(hub, unique_id, name)
        self._target = target


class ReleaseButton(_Button):
    _attr_icon = "mdi:door-open"

    async def async_press(self) -> None:
        try:
            await self.hub.open_door(self._target)
        except SipError as err:
            status = f" ({err.status})" if err.status else ""
            raise HomeAssistantError(f"Door release failed{status}") from None


class StaircaseButton(_Button):
    """Pulse the Door Entry star-key relay, named as in the official app."""

    _attr_icon = "mdi:star-outline"

    async def async_press(self) -> None:
        try:
            await self.hub.pulse_staircase(self._target)
        except SipError as err:
            status = f" ({err.status})" if err.status else ""
            raise HomeAssistantError(f"Staircase relay failed{status}") from None


class StartButton(_Button):
    _attr_icon = "mdi:video"

    async def async_press(self) -> None:
        try:
            await self.hub.session.start(self._target)
        except SessionError as err:
            raise HomeAssistantError(f"Monitoring failed: {err.code}") from None


class EndButton(_Button):
    _attr_icon = "mdi:phone-hangup"
    needs_sip = False

    async def async_press(self) -> None:
        await self.hub.session.end()
