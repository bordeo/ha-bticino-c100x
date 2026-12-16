"""Serve the Lovelace card and keep one cache-busted resource entry (spec 05 §5)."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from homeassistant.core import HomeAssistant

from .const import CARD_FILENAME, CARD_URL

_LOGGER = logging.getLogger(__name__)

CARD_PATH = Path(__file__).parent / "frontend" / CARD_FILENAME


def _card_digest() -> str:
    return hashlib.sha256(CARD_PATH.read_bytes()).hexdigest()[:12]


async def async_register_card(hass: HomeAssistant) -> None:
    if getattr(hass, "http", None) is not None:
        from homeassistant.components.http import StaticPathConfig  # noqa: PLC0415

        try:
            await hass.http.async_register_static_paths(
                [StaticPathConfig(CARD_URL, str(CARD_PATH), False)]
            )
        except RuntimeError:
            _LOGGER.debug("Card static path already registered")
    digest = await hass.async_add_executor_job(_card_digest)
    await async_ensure_resource(hass, f"{CARD_URL}?v={digest}")


async def async_ensure_resource(hass: HomeAssistant, url: str) -> None:
    """Create or update the module resource that points at the card."""
    lovelace = hass.data.get("lovelace")
    resources = getattr(lovelace, "resources", None)
    if resources is None and isinstance(lovelace, dict):
        resources = lovelace.get("resources")
    if resources is None or not hasattr(resources, "async_create_item"):
        _LOGGER.info("Lovelace resources are YAML-managed; add %s manually", CARD_URL)
        return
    if not getattr(resources, "loaded", True):
        await resources.async_load()
        resources.loaded = True
    existing = [
        item for item in resources.async_items()
        if str(item.get("url", "")).split("?", 1)[0] == CARD_URL
    ]
    if not existing:
        await resources.async_create_item({"res_type": "module", "url": url})
        _LOGGER.info("Registered the card as a Lovelace resource")
        return
    first, *dupes = existing
    if first.get("url") != url or first.get("type") != "module":
        await resources.async_update_item(first["id"], {"res_type": "module", "url": url})
    for dupe in dupes:
        await resources.async_delete_item(dupe["id"])
