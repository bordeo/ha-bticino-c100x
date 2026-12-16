"""H. Home Assistant surface (spec 05)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from homeassistant.components.camera import async_get_image
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.bticino_c100x import config_flow, diagnostics, frontend_card
from custom_components.bticino_c100x.api import ApiError, LegrandApi, Module, Topology
from custom_components.bticino_c100x.auth import AuthError, TokenSet
from custom_components.bticino_c100x.const import CARD_URL, DOMAIN
from custom_components.bticino_c100x.hub import C100xHub
from custom_components.bticino_c100x.session import SessionError

from .helpers import (
    ACCESS, EMAIL, EU_ID, GATEWAY_ID, LOCK2_ID, LOCK_ID, PASSWORD, PLANT_ID, REFRESH,
    SIP_PASSWORD, TURN_KEY, TURN_TOKEN,
)

DATA = {
    "username": EMAIL, "password": PASSWORD, "home_id": PLANT_ID, "gateway_id": GATEWAY_ID,
    "lock_ids": [LOCK_ID], "access_token": ACCESS, "refresh_token": REFRESH,
    "token_expires_at": 4102444800.0,
}

LOCKS = [Module(LOCK_ID, "lock", "Gate", 1), Module(LOCK2_ID, "lock", "", 2)]
EUS = [Module(EU_ID, "eu", "Front", 1)]


class HubSip:
    def __init__(self) -> None:
        self.registered = True
        self.generation = 1
        self.dialog = None
        self.state = "registered"
        self.last_invite_status = None
        self.invites: list[str] = []
        self.releases: list[str] = []
        self.stopped = False

    async def invite(self, offer):
        self.invites.append(offer)
        raise AssertionError("no INVITE expected")

    async def open_door(self, lock_id):
        self.releases.append(lock_id)

    async def stop(self):
        self.stopped = True

    async def wait_registered(self, timeout):
        return True

    def forget_dialog(self, call_id=None):
        self.dialog = None


class FakeModulesApi:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def modules(self, plant_id):
        if self.fail:
            raise ApiError("GET modules", "http_error", status=500)
        return [{"id": GATEWAY_ID, "device": "gateway"},
                {"id": LOCK_ID, "device": "lock", "name": "Gate",
                 "tags": [{"key": "PrivateAddress", "value": {"visible": 1, "buttonId": 1}}]},
                {"id": LOCK2_ID, "device": "lock",
                 "tags": [{"key": "PrivateAddress", "value": {"visible": 1, "buttonId": 2}}]}]


async def _fake_setup(self: C100xHub) -> None:
    self.topology = Topology(gateway_id=GATEWAY_ID, locks=list(LOCKS), external_units=list(EUS))
    self.sip = HubSip()
    self.sip_state = "registered"
    self.cert_expiry = datetime(2027, 6, 1, tzinfo=UTC)
    self.client_id = "1" * 22
    self.api = FakeModulesApi()


@pytest.fixture
async def loaded(hass: HomeAssistant, enable_custom_integrations):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL.lower(), data=dict(DATA),
                            title="Casa")
    entry.add_to_hass(hass)
    with patch.object(C100xHub, "async_setup", _fake_setup):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield entry
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()


PLANTS = [{"id": PLANT_ID, "name": "Casa"}, {"id": "plant-2", "name": "Casa"}]


def _flow_patches(plants=PLANTS, login_error=None, modules=None, modules_error=None):
    async def login(email, password):
        if login_error:
            raise login_error
        return TokenSet(ACCESS, REFRESH, 4102444800.0)

    async def plants_call(self):
        return plants

    async def modules_call(self, plant_id):
        if modules_error:
            raise modules_error
        return modules if modules is not None else await FakeModulesApi().modules(plant_id)

    return [
        patch.object(config_flow.auth, "login", login),
        patch.object(LegrandApi, "plants", plants_call),
        patch.object(LegrandApi, "modules", modules_call),
        patch("custom_components.bticino_c100x.async_setup_entry", return_value=True),
        patch("custom_components.bticino_c100x.async_setup", return_value=True),
    ]


class _Patched:
    def __init__(self, patches) -> None:
        self.patches = patches

    def __enter__(self):
        for p in self.patches:
            p.start()

    def __exit__(self, *exc):
        for p in self.patches:
            p.stop()


async def _start(hass):
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})


async def _login_step(hass):
    result = await _start(hass)
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"username": EMAIL, "password": PASSWORD})


async def test_h1_full_flow(hass, enable_custom_integrations) -> None:
    with _Patched(_flow_patches()):
        result = await _login_step(hass)
        assert result["step_id"] == "home"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"home_id": PLANT_ID})
        assert result["step_id"] == "locks"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"lock_ids": [LOCK_ID]})
        assert result["step_id"] == "turn"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"cloudflare_turn_key_id": TURN_KEY, "cloudflare_turn_api_token": TURN_TOKEN})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Casa"
    data = result["data"]
    assert {k: data[k] for k in ("username", "password", "home_id", "gateway_id", "lock_ids")} == {
        "username": EMAIL, "password": PASSWORD, "home_id": PLANT_ID, "gateway_id": GATEWAY_ID,
        "lock_ids": [LOCK_ID]}
    assert data["access_token"] == ACCESS and data["refresh_token"] == REFRESH
    assert result["options"] == {"cloudflare_turn_key_id": TURN_KEY,
                                 "cloudflare_turn_api_token": TURN_TOKEN}
    assert result["result"].unique_id == EMAIL.lower()


async def test_h1_plant_labels_disambiguated(hass, enable_custom_integrations) -> None:
    with _Patched(_flow_patches()):
        result = await _login_step(hass)
    options = result["data_schema"].schema["home_id"].config["options"]
    labels = [o["label"] for o in options]
    assert len(set(labels)) == 2 and labels[0].endswith(PLANT_ID[-4:] + ")")
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_h2_single_plant_and_errors(hass, enable_custom_integrations) -> None:
    with _Patched(_flow_patches(plants=PLANTS[:1])):
        result = await _login_step(hass)
        assert result["step_id"] == "locks"
        hass.config_entries.flow.async_abort(result["flow_id"])
    with _Patched(_flow_patches(plants=[])):
        result = await _login_step(hass)
        assert result["type"] is FlowResultType.ABORT and result["reason"] == "no_homes"
    for error, expected in ((AuthError("credentials_rejected"), "invalid_auth"),
                            (AuthError("transport_failed"), "cannot_connect")):
        with _Patched(_flow_patches(login_error=error)):
            result = await _login_step(hass)
            assert result["errors"] == {"base": expected}
            hass.config_entries.flow.async_abort(result["flow_id"])


async def test_h3_modules_failure_stays_on_home(hass, enable_custom_integrations) -> None:
    err = ApiError("GET modules", "unexpected_object", status=200, body={"x": 1})
    with _Patched(_flow_patches(modules_error=err)):
        result = await _login_step(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"home_id": PLANT_ID})
    assert result["step_id"] == "home" and result["errors"] == {"base": "installation_data_invalid"}
    assert result["description_placeholders"] == {"http_status": "200", "reason_code": "unexpected_object",
                                                  "body_kind": "object"}
    with _Patched(_flow_patches(modules=[{"id": "g", "device": "gateway"}])):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"home_id": PLANT_ID})
    assert result["step_id"] == "home" and result["errors"] == {"base": "unsupported_installation"}
    hass.config_entries.flow.async_abort(result["flow_id"])


async def test_h4_lock_and_turn_validation(hass, enable_custom_integrations) -> None:
    with _Patched(_flow_patches(plants=PLANTS[:1])):
        result = await _login_step(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"lock_ids": []})
        assert result["errors"] == {"base": "select_lock"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"lock_ids": [LOCK_ID]})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"cloudflare_turn_key_id": TURN_KEY})
        assert result["errors"] == {"base": "incomplete_turn"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["type"] is FlowResultType.CREATE_ENTRY and result["options"] == {}


async def test_h5_reauth(hass, enable_custom_integrations) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL.lower(), data=dict(DATA))
    entry.add_to_hass(hass)
    with _Patched(_flow_patches()):
        result = await entry.start_reauth_flow(hass)
        assert result["step_id"] == "reauth_confirm"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "new-pass-1"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data["password"] == "new-pass-1"


async def test_h6_options(hass, loaded) -> None:
    entry = loaded
    hass.config_entries.async_update_entry(entry, options={
        "cloudflare_turn_key_id": TURN_KEY, "cloudflare_turn_api_token": TURN_TOKEN})
    await hass.async_block_till_done()
    hub_before = entry.runtime_data
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with pytest.raises(Exception):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"lock_ids": [LOCK_ID], "audio_gain_db": 30})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"lock_ids": [LOCK_ID], "audio_gain_db": 6,
                            "cloudflare_turn_key_id": TURN_KEY, "cloudflare_turn_api_token": ""})
    await hass.async_block_till_done()
    assert entry.options["cloudflare_turn_api_token"] == TURN_TOKEN
    assert entry.options["audio_gain_db"] == 6
    assert entry.runtime_data is not hub_before  # reloaded
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"lock_ids": [LOCK_ID], "audio_gain_db": 12})
    await hass.async_block_till_done()
    assert "cloudflare_turn_key_id" not in entry.options


async def test_h6_options_cannot_connect(hass, loaded) -> None:
    loaded.runtime_data.api = FakeModulesApi(fail=True)
    result = await hass.config_entries.options.async_init(loaded.entry_id)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "cannot_connect"


async def test_h7_unique_ids_and_pruning(hass, enable_custom_integrations) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id=EMAIL.lower(), data=dict(DATA), title="Casa")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    stale = registry.async_get_or_create("button", DOMAIN, f"{entry.entry_id}-{LOCK2_ID}",
                                         config_entry=entry)
    old_lock = registry.async_get_or_create("lock", DOMAIN, f"{entry.entry_id}-{LOCK_ID}",
                                            config_entry=entry)
    with patch.object(C100xHub, "async_setup", _fake_setup):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        eid = entry.entry_id
        uids = {e.unique_id for e in er.async_entries_for_config_entry(registry, eid)}
        assert uids == {
            f"{eid}-{EU_ID}-camera", f"{eid}-{LOCK_ID}", f"{eid}-{EU_ID}-start",
            f"{eid}-{EU_ID}-end", f"{eid}-doorbell", f"{eid}-ringing",
            f"{eid}-monitoring-session", f"{eid}-microphone", f"{eid}-sip-registration",
            f"{eid}-certificate-expiry", f"{eid}-last-ring", f"{eid}-last-media-error"}
        assert registry.async_get(stale.entity_id) is None
        assert registry.async_get(old_lock.entity_id) is None
        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, GATEWAY_ID)})
        assert device.manufacturer == "BTicino" and device.model == "Classe 100X (firmware 1.x)"
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


def _entity(hass, suffix: str) -> str:
    registry = er.async_get(hass)
    return next(e.entity_id for e in registry.entities.values() if e.unique_id.endswith(suffix))


async def test_h8_ring(hass, loaded) -> None:
    hub = loaded.runtime_data
    events = async_capture_events(hass, "bticino_c100x_ring")
    ringing = _entity(hass, "-ringing")
    doorbell = _entity(hass, "-doorbell")
    hub.handle_ring("call-1")
    await hass.async_block_till_done()
    assert hass.states.get(ringing).state == "on"
    assert hass.states.get(doorbell).attributes["event_type"] == "ring"
    first_stamp = hass.states.get(doorbell).state
    assert [e.data for e in events] == [{"gateway_id": GATEWAY_ID, "call_id": "call-1"}]
    hub.handle_ring("call-2")
    await hass.async_block_till_done()
    assert len(events) == 1 and hass.states.get(doorbell).state == first_stamp
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert hass.states.get(ringing).state == "off"
    hub.handle_ring("call-1")
    await hass.async_block_till_done()
    assert len(events) == 1
    assert hass.states.get(_entity(hass, "-last-ring")).state not in ("unknown", "unavailable")


async def test_h9_device_trigger(hass, loaded) -> None:
    calls = async_mock_service(hass, "test", "automation")
    device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, GATEWAY_ID)})
    from custom_components.bticino_c100x import device_trigger

    triggers = await device_trigger.async_get_triggers(hass, device.id)
    assert [t["type"] for t in triggers] == ["ring"]
    assert await async_setup_component(hass, "automation", {"automation": [{
        "trigger": {"platform": "device", "domain": DOMAIN, "device_id": device.id, "type": "ring"},
        "action": {"service": "test.automation"}}]})
    await hass.async_block_till_done()
    hass.bus.async_fire("bticino_c100x_ring", {"gateway_id": "another-gw", "call_id": "x"})
    await hass.async_block_till_done()
    assert len(calls) == 0
    loaded.runtime_data.handle_ring("call-9")
    await hass.async_block_till_done()
    assert len(calls) == 1


async def test_h10_websocket(hass, loaded, hass_ws_client) -> None:
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "bticino_c100x/status", "entry_id": loaded.entry_id})
    msg = await client.receive_json()
    assert msg["success"] and msg["result"] == {"registered": True, "session": "idle",
                                                "microphone": False, "microphone_busy": False,
                                                "viewers": 0}
    await client.send_json_auto_id({"type": "bticino_c100x/status", "entry_id": "nope"})
    msg = await client.receive_json()
    assert msg["error"]["code"] == "not_found"

    async def failing_start(eu_id):
        raise SessionError("sip_rejected_486")

    with patch.object(loaded.runtime_data.session, "start", failing_start):
        await client.send_json_auto_id({"type": "bticino_c100x/start", "entry_id": loaded.entry_id,
                                        "camera_id": EU_ID})
        msg = await client.receive_json()
    assert msg["error"] == {"code": "start_failed", "message": "sip_rejected_486"}
    await client.send_json_auto_id({"type": "bticino_c100x/end", "entry_id": loaded.entry_id})
    assert (await client.receive_json())["success"]
    await client.send_json_auto_id({"type": "bticino_c100x/microphone/set",
                                    "entry_id": loaded.entry_id, "owner": "o", "enabled": True})
    msg = await client.receive_json()
    assert msg["error"]["code"] == "microphone_failed" and msg["error"]["message"] == "not_owner"


async def test_h11_diagnostics_redacted(hass, loaded) -> None:
    hass.config_entries.async_update_entry(loaded, options={
        "cloudflare_turn_key_id": TURN_KEY, "cloudflare_turn_api_token": TURN_TOKEN})
    await hass.async_block_till_done()
    result = await diagnostics.async_get_config_entry_diagnostics(hass, loaded)
    dump = json.dumps(result, default=str)
    for secret in (EMAIL, PASSWORD, ACCESS, REFRESH, GATEWAY_ID, PLANT_ID, LOCK_ID, SIP_PASSWORD,
                   TURN_KEY, TURN_TOKEN, EU_ID):
        assert secret not in dump
    for key in ("turn_configured", "sip_registered", "certificate_expiry", "last_ring",
                "last_error", "lock_count", "camera_count", "microphone_enabled",
                "session_state", "talkback_encoder", "audio_codec"):
        assert key in result
    assert result["lock_count"] == 1 and result["camera_count"] == 1


async def test_h12_card_resource_once(hass, loaded) -> None:
    resources = hass.data["lovelace"].resources
    await frontend_card.async_register_card(hass)
    items = [i for i in resources.async_items() if i["url"].startswith(CARD_URL)]
    assert len(items) == 1 and items[0]["type"] == "module"
    assert "?v=" in items[0]["url"] and len(items[0]["url"].split("?v=")[1]) == 12
    await resources.async_update_item(items[0]["id"], {"res_type": "module", "url": f"{CARD_URL}?v=old"})
    await frontend_card.async_register_card(hass)
    items = [i for i in resources.async_items() if i["url"].startswith(CARD_URL)]
    assert len(items) == 1 and not items[0]["url"].endswith("v=old")


async def test_h13_snapshot_without_frame(hass, loaded) -> None:
    camera = _entity(hass, "-camera")
    with pytest.raises(HomeAssistantError):
        await async_get_image(hass, camera)
    assert loaded.runtime_data.sip.invites == []


async def test_h14_unload_is_clean(hass, loaded) -> None:
    hub = loaded.runtime_data
    hub.handle_ring("c-unload")
    assert await hass.config_entries.async_unload(loaded.entry_id)
    await hass.async_block_till_done()
    assert hub.sip.stopped and hub.session.state == "idle" and hub.session.media is None
    assert not hub.session._bg and not hub.session._timers and hub._ring_off is None
