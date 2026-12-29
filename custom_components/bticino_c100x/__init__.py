"""BTicino Classe 100X video door entry for Home Assistant."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.typing import ConfigType

from .const import CONF_TURN_API_TOKEN, CONF_TURN_KEY_ID, DOMAIN
from .frontend_card import async_register_card
from .hub import C100xHub, remove_entry_files
from .turn import async_setup_turn, async_update_turn
from .websocket_api import async_register_commands

_LOGGER = logging.getLogger(__name__)

_PLATFORM_NAMES = "binary_sensor button camera event sensor"
PLATFORMS: list[Platform] = list(map(Platform, _PLATFORM_NAMES.split()))

CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(DOMAIN): vol.Schema(
            {
                vol.Optional(CONF_TURN_KEY_ID): cv.string,
                vol.Optional(CONF_TURN_API_TOKEN): cv.string,
            },
            extra=vol.ALLOW_EXTRA,
        )
    },
    extra=vol.ALLOW_EXTRA,
)

type C100xConfigEntry = ConfigEntry[C100xHub]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Domain-wide pieces: TURN, browser STUN list, websocket API, card."""
    from homeassistant.components.web_rtc import async_register_ice_servers  # noqa: PLC0415
    from webrtc_models import RTCIceServer  # noqa: PLC0415

    from .webrtc_config import BROWSER_STUN_URLS  # noqa: PLC0415

    async_register_ice_servers(
        hass, lambda: [RTCIceServer(urls=list(BROWSER_STUN_URLS))]
    )
    await async_setup_turn(hass, dict(config.get(DOMAIN) or {}))
    async_register_commands(hass)
    await async_register_card(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: C100xConfigEntry) -> bool:
    hub = C100xHub(hass, entry)
    try:
        await hub.async_setup()
    except Exception:
        await hub.async_shutdown()
        raise
    entry.runtime_data = hub
    _prune_entities(hass, entry, hub)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_options_updated))
    await async_update_turn(hass)
    return True


def _prune_entities(hass: HomeAssistant, entry: ConfigEntry, hub: C100xHub) -> None:
    """Drop lock buttons no longer selected and any old ``lock`` entities."""
    registry = er.async_get(hass)
    keep = {f"{entry.entry_id}-{lock}" for lock in hub.selected_lock_ids}
    keep.update(
        f"{entry.entry_id}-{relay.module_id}-staircase"
        for relay in hub.topology.staircases
    )
    eu_prefixes = tuple(
        f"{entry.entry_id}-{m.module_id}-" for m in hub.topology.external_units
    )
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.domain == "lock":
            registry.async_remove(item.entity_id)
            continue
        if item.domain != "button":
            continue
        uid = item.unique_id
        if uid.startswith(eu_prefixes) and uid.endswith(("-start", "-end")):
            continue
        if uid not in keep:
            _LOGGER.info("Removing button of a door release that is no longer selected")
            registry.async_remove(item.entity_id)


async def _options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: C100xConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
        await async_update_turn(hass)
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    from homeassistant.helpers.storage import Store  # noqa: PLC0415

    await hass.async_add_executor_job(remove_entry_files, hass, entry.entry_id)
    await Store[dict[str, Any]](hass, 1, f"{DOMAIN}.{entry.entry_id}").async_remove()
