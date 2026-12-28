"""Offline staircase relay (star key) regressions (no network)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from custom_components.bticino_c100x import button
from custom_components.bticino_c100x.manager import C100XManager
from custom_components.bticino_c100x.sip import SipClient, SipError
from custom_components.bticino_c100x.topology import (
    visible_lock_modules,
    visible_staircase_modules,
)


def _module(module_id: str, device: str, device_type: str, visible: int, button_id: int) -> dict:
    return {
        "id": module_id,
        "device": device,
        "deviceType": device_type,
        "tags": [
            {
                "key": "PrivateAddress",
                "value": json.dumps({"visible": visible, "buttonId": str(button_id)}),
            }
        ],
    }


def _client(outcome: int | Exception) -> tuple[SipClient, list]:
    client = SipClient.__new__(SipClient)
    sent: list = []

    async def request(method: str, uri: str, body: bytes, **_kwargs):
        sent.append((method, uri, json.loads(body)))
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(status_code=outcome)

    client._authenticated_request = request
    return client, sent


def _manager(client: SipClient) -> C100XManager:
    manager = C100XManager.__new__(C100XManager)
    manager.staircase_relays = {"relay": "Gate"}
    manager._sip = client
    manager.registered = True
    manager.entry = SimpleNamespace(data={"gateway_id": "gw123"})
    return manager


def test_only_visible_staircase_relays_are_selected() -> None:
    modules = [
        _module("lock", "lock", "Lock", 2, 1),
        _module("relay", "light", "Staircase", 1, 2),
        _module("hidden", "light", "Staircase", 0, 3),
    ]
    assert [m["id"] for m in visible_staircase_modules(modules)] == ["relay"]
    assert [m["id"] for m in visible_lock_modules(modules)] == ["lock"]


@pytest.mark.asyncio
async def test_pulse_sends_light_set_status() -> None:
    client, sent = _client(200)
    await client.pulse_staircase("relay", "gw123")
    assert len(sent) == 1
    method, uri, body = sent[0]
    assert (method, uri) == ("MESSAGE", "sip:c100x@gw123.bs.iotleg.com")
    assert body["method"] == "light.setStatus"
    assert body["params"] == [
        {
            "action": "Stairlight",
            "status": "on",
            "receiver": {"plant": {"coal": {"id": "relay"}, "module": {"id": None}}},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [403, TimeoutError(), SipError("SIP connection closed")])
async def test_failed_pulse_is_never_retried(outcome: int | Exception) -> None:
    client, sent = _client(outcome)
    with pytest.raises((SipError, TimeoutError)):
        await _manager(client).async_pulse_staircase("relay")
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_unknown_relay_or_disconnected_sip_sends_nothing() -> None:
    client, sent = _client(200)
    manager = _manager(client)
    with pytest.raises(SipError):
        await manager.async_pulse_staircase("other")
    manager.registered = False
    with pytest.raises(SipError):
        await manager.async_pulse_staircase("relay")
    assert sent == []


@pytest.mark.asyncio
async def test_button_uses_app_name_and_survives_registry_cleanup(monkeypatch) -> None:
    removed: list[str] = []
    added: list = []
    registry = SimpleNamespace(async_remove=removed.append)
    existing = [
        SimpleNamespace(domain="button", unique_id=uid, entity_id=uid)
        for uid in ("entry-lock", "entry-relay-staircase", "entry-stale")
    ]
    monkeypatch.setattr(button.er, "async_get", lambda _hass: registry)
    monkeypatch.setattr(button.er, "async_entries_for_config_entry", lambda *_args: existing)
    manager = SimpleNamespace(
        lock_ids=["lock"], camera_ids=[], staircase_relays={"relay": "Gate"}
    )
    entry = SimpleNamespace(
        entry_id="entry",
        title="Demo",
        data={"gateway_id": "gw123"},
        runtime_data=SimpleNamespace(manager=manager),
    )
    await button.async_setup_entry(None, entry, added.extend)
    assert removed == ["entry-stale"]
    assert [entity._attr_name for entity in added] == ["Release door", "Gate"]
