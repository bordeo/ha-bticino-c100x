"""J. Staircase relay button (star key), based on community PR #11."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.helpers import entity_registry as er

from custom_components.bticino_c100x.api import Module, Topology
from custom_components.bticino_c100x.hub import C100xHub
from custom_components.bticino_c100x.sip import SipError, SipNotRegistered

from .helpers import EMAIL, EU_ID, GATEWAY_ID, LOCK_ID
from .test_d_sip import DOMAIN, env
from .test_h_ha import DATA, EUS, LOCKS, HubSip, _fake_setup

RELAY_ID = "staircase-module-ddd"


async def test_j1_pulse_sends_light_set_status(env) -> None:
    seen = []

    def handler(conn, msg):
        seen.append(msg)
        if msg.method == "REGISTER":
            conn.send(reply_ok(msg))
        elif msg.method == "MESSAGE":
            conn.send(reply_ok(msg))

    env.server.handler = handler
    cli, _ = await env.started()
    await cli.pulse_staircase(RELAY_ID)
    messages = [m for m in seen if m.method == "MESSAGE"]
    assert len(messages) == 1
    msg = messages[0]
    assert msg.start_line == f"MESSAGE sip:c100x@{DOMAIN} SIP/2.0"
    body = json.loads(msg.body)
    rid = body.pop("id")
    assert rid.isdigit() and int(rid) < 2**31
    assert body == {
        "jsonrpc": "2.0",
        "method": "light.setStatus",
        "params": [
            {
                "action": "Stairlight",
                "status": "on",
                "receiver": {"plant": {"coal": {"id": RELAY_ID}, "module": {"id": None}}},
            }
        ],
    }


@pytest.mark.parametrize("status", [403, 500])
async def test_j2_failed_pulse_is_never_retried(env, status) -> None:
    seen = []

    def handler(conn, msg):
        seen.append(msg)
        if msg.method == "REGISTER":
            conn.send(reply_ok(msg))
        elif msg.method == "MESSAGE":
            conn.send(reply_status(msg, status))

    env.server.handler = handler
    cli, _ = await env.started()
    with pytest.raises(SipError) as err:
        await cli.pulse_staircase(RELAY_ID)
    assert err.value.status == status
    assert len([m for m in seen if m.method == "MESSAGE"]) == 1


async def test_j3_disconnect_during_pulse_is_never_retried(env) -> None:
    seen = []

    def handler(conn, msg):
        seen.append(msg)
        if msg.method == "REGISTER":
            conn.send(reply_ok(msg))
        elif msg.method == "MESSAGE":
            env.server.server.close()
            conn.writer.close()

    env.server.handler = handler
    cli, _ = await env.started(fake_sleep=True, release_reregister_wait=0.2)
    with pytest.raises(SipError):
        await cli.pulse_staircase(RELAY_ID)
    assert len([m for m in seen if m.method == "MESSAGE"]) == 1


async def test_j4_unregistered_client_sends_nothing(env) -> None:
    cli = env.client()
    with pytest.raises(SipNotRegistered):
        await cli.pulse_staircase(RELAY_ID)


async def test_j5_hub_rejects_unknown_or_disconnected_relay() -> None:
    hub = C100xHub.__new__(C100xHub)
    hub.topology = Topology(
        gateway_id=GATEWAY_ID,
        staircases=[Module(RELAY_ID, "staircase", "Driveway", 1)],
    )
    sent: list[str] = []

    class _Sip:
        async def pulse_staircase(self, relay_id: str) -> None:
            sent.append(relay_id)

    hub.sip = _Sip()
    with pytest.raises(SipError):
        await hub.pulse_staircase("other")
    hub.sip = None
    with pytest.raises(SipError):
        await hub.pulse_staircase(RELAY_ID)
    assert sent == []


async def test_j6_button_uses_app_name_icon_and_survives_prune(
    hass, enable_custom_integrations
) -> None:
    staircases = [Module(RELAY_ID, "staircase", "Driveway gate", 1)]

    async def setup_with_relay(self: C100xHub) -> None:
        await _fake_setup(self)
        self.topology = Topology(
            gateway_id=GATEWAY_ID,
            locks=list(LOCKS),
            external_units=list(EUS),
            staircases=list(staircases),
        )

    entry = MockConfigEntry(
        domain="bticino_c100x", unique_id=EMAIL.lower(), data=dict(DATA), title="Casa"
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stale = registry.async_get_or_create(
        "button",
        "bticino_c100x",
        f"{entry.entry_id}-gone-staircase",
        config_entry=entry,
    )
    with patch.object(C100xHub, "async_setup", setup_with_relay):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        eid = entry.entry_id
        uid = f"{eid}-{RELAY_ID}-staircase"
        entity_id = registry.async_get_entity_id("button", "bticino_c100x", uid)
        assert entity_id is not None
        state = hass.states.get(entity_id)
        assert state is not None
        assert state.attributes.get("friendly_name", "").endswith("Driveway gate")
        assert state.attributes.get("icon") == "mdi:star-outline"
        assert registry.async_get(stale.entity_id) is None
        # Existing unique IDs stay unchanged.
        assert registry.async_get_entity_id("button", "bticino_c100x", f"{eid}-{LOCK_ID}")
        assert registry.async_get_entity_id(
            "button", "bticino_c100x", f"{eid}-{EU_ID}-start"
        )
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_j7_no_visible_staircase_adds_no_entity(
    hass, enable_custom_integrations
) -> None:
    entry = MockConfigEntry(
        domain="bticino_c100x", unique_id=EMAIL.lower(), data=dict(DATA), title="Casa"
    )
    entry.add_to_hass(hass)
    with patch.object(C100xHub, "async_setup", _fake_setup):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        uids = {
            item.unique_id
            for item in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        }
        assert not any(uid.endswith("-staircase") for uid in uids)
        assert f"{entry.entry_id}-{LOCK_ID}" in uids
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_j8_reload_picks_up_renamed_staircase(
    hass, enable_custom_integrations
) -> None:
    names = {"value": "Staircase Lights"}

    async def setup_named(self: C100xHub) -> None:
        await _fake_setup(self)
        self.topology = Topology(
            gateway_id=GATEWAY_ID,
            locks=list(LOCKS),
            external_units=list(EUS),
            staircases=[Module(RELAY_ID, "staircase", names["value"], 1)],
        )

    entry = MockConfigEntry(
        domain="bticino_c100x", unique_id=EMAIL.lower(), data=dict(DATA), title="Casa"
    )
    entry.add_to_hass(hass)
    with patch.object(C100xHub, "async_setup", setup_named):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        uid = f"{entry.entry_id}-{RELAY_ID}-staircase"
        entity_id = registry.async_get_entity_id("button", "bticino_c100x", uid)
        assert hass.states.get(entity_id).attributes["friendly_name"].endswith(
            "Staircase Lights"
        )
        names["value"] = "Courtyard"
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        entity_id = registry.async_get_entity_id("button", "bticino_c100x", uid)
        assert hass.states.get(entity_id).attributes["friendly_name"].endswith("Courtyard")
        names["value"] = ""
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        entity_id = registry.async_get_entity_id("button", "bticino_c100x", uid)
        assert hass.states.get(entity_id).attributes["friendly_name"].endswith("Staircase")
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_j9_press_pulses_once(hass, enable_custom_integrations) -> None:
    pulses: list[str] = []

    class RelaySip(HubSip):
        async def pulse_staircase(self, relay_id: str) -> None:
            pulses.append(relay_id)

    async def setup_with_relay(self: C100xHub) -> None:
        await _fake_setup(self)
        self.sip = RelaySip()
        self.topology = Topology(
            gateway_id=GATEWAY_ID,
            locks=list(LOCKS),
            external_units=list(EUS),
            staircases=[Module(RELAY_ID, "staircase", "Driveway", 1)],
        )

    entry = MockConfigEntry(
        domain="bticino_c100x", unique_id=EMAIL.lower(), data=dict(DATA), title="Casa"
    )
    entry.add_to_hass(hass)
    with patch.object(C100xHub, "async_setup", setup_with_relay):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entity_id = er.async_get(hass).async_get_entity_id(
            "button", "bticino_c100x", f"{entry.entry_id}-{RELAY_ID}-staircase"
        )
        await hass.services.async_call(
            "button", "press", {"entity_id": entity_id}, blocking=True
        )
        assert pulses == [RELAY_ID]
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def reply_ok(msg):
    from .helpers import reply

    return reply(msg, 200)


def reply_status(msg, status: int):
    from .helpers import reply

    return reply(msg, status)
