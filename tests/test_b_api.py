"""B. API gateway and topology (spec 01 §2)."""

from __future__ import annotations

import json
import re

import aiohttp
from aioresponses import aioresponses
import pytest

from custom_components.bticino_c100x import api

from .helpers import ACCESS, GATEWAY_ID, PLANT_ID, SIP_PASSWORD, USER_OID

BASE = "https://api.example.test"


async def _token() -> str:
    return ACCESS


def _tag(visible=1, button=None, as_string=False, raw=None):
    value = {"visible": visible, "addressValues": [{"name": "address", "value": "12"}]}
    if button is not None:
        value["buttonId"] = button
    if raw is not None:
        return [{"key": "PrivateAddress", "value": raw}]
    return [{"key": "PrivateAddress", "value": json.dumps(value) if as_string else value}]


@pytest.fixture
async def client():
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    async with aiohttp.ClientSession() as http:
        yield api.LegrandApi(http, _token, sleep=fake_sleep), sleeps


async def test_b1_headers(client) -> None:
    legrand, _ = client
    with aioresponses() as mock:
        mock.get(f"{BASE}/servicecatalog/api/v3.0/plants", payload=[])
        await legrand.plants()
        ((_, _), calls), = mock.requests.items()
        headers = calls[0].kwargs["headers"]
    assert headers["Authorization"] == f"Bearer {ACCESS}"
    assert headers["UserToken"] == ACCESS
    assert headers["Ocp-Apim-Subscription-Key"] == "dummy-subscription-key-123"
    assert headers["Accept"] == "application/json"
    assert headers["Content-Type"] == "application/json"


async def test_b2_get_retries_post_does_not(client) -> None:
    legrand, sleeps = client
    url = f"{BASE}/servicecatalog/api/v3.0/plants"
    with aioresponses() as mock:
        mock.get(url, status=503)
        mock.get(url, status=503)
        mock.get(url, status=200, payload=[{"id": "p"}])
        assert await legrand.plants() == [{"id": "p"}]
        assert sum(len(c) for c in mock.requests.values()) == 3
    assert sleeps == [1.0, 2.0]
    post = f"{BASE}/vde/sip/v1.0/devices/{GATEWAY_ID}/sipaccount"
    with aioresponses() as mock:
        mock.post(post, status=503)
        with pytest.raises(api.ApiError) as err:
            await legrand.create_sip_account(GATEWAY_ID, {"clientId": "1"})
        assert err.value.status == 503
        assert sum(len(c) for c in mock.requests.values()) == 1


@pytest.mark.parametrize("body", [[{"id": "a"}], {"plants": [{"id": "a"}]}, {"value": [{"id": "a"}]}])
async def test_b3_plant_list_shapes(client, body) -> None:
    legrand, _ = client
    with aioresponses() as mock:
        mock.get(f"{BASE}/servicecatalog/api/v3.0/plants", payload=body)
        assert await legrand.plants() == [{"id": "a"}]


@pytest.mark.parametrize(("body", "reason"), [("{}", "unexpected_object"), ("null", "null_body"),
                                             ('{"foo":1}', "unexpected_object"), ('"x"', "invalid_type")])
async def test_b3_bad_shapes_are_errors(client, body, reason) -> None:
    legrand, _ = client
    with aioresponses() as mock:
        mock.get(f"{BASE}/servicecatalog/api/v3.0/plants", body=body)
        with pytest.raises(api.ApiError) as err:
            await legrand.plants()
    assert err.value.reason == reason


def test_b4_private_address_forms() -> None:
    mods = [
        {"id": "gw", "device": "gateway"},
        {"id": "l1", "device": "lock", "tags": _tag(1, 1)},
        {"id": "l2", "device": "lock", "tags": _tag(1, 2, as_string=True)},
        {"id": "l3", "device": "lock", "tags": _tag(raw="{not json")},
    ]
    topo = api.build_topology(mods)
    assert [m.module_id for m in topo.locks] == ["l1", "l2"]
    assert topo.locks[0].address == "12"


def test_b5_visibility_and_order() -> None:
    mods = [
        {"id": "l-v0", "device": "lock", "tags": _tag(0, 1)},
        {"id": "l-v3", "device": "lock", "tags": _tag(3, 1)},
        {"id": "l-b5", "device": "lock", "tags": _tag(2, 5)},
        {"id": "l-none", "device": "lock", "tags": _tag(1, None)},
        {"id": "l-b2", "device": "lock", "tags": _tag(1, 2)},
        {"id": "l-notag", "device": "lock"},
        {"id": "eu-2", "device": "eu", "tags": _tag(1, 2)},
        {"id": "eu-1", "device": "eu", "tags": _tag(1, 1)},
    ]
    topo = api.build_topology(mods)
    assert [m.module_id for m in topo.locks] == ["l-none", "l-b2", "l-b5"]
    assert [m.module_id for m in topo.external_units] == ["eu-1", "eu-2"]
    assert not topo.usable  # no gateway


def test_b6_device_and_device_type() -> None:
    mods = [
        {"id": "gw", "deviceType": "GATEWAY"},
        {"id": "l1", "device": "Lock", "tags": _tag()},
        {"id": "e1", "deviceType": "EU", "tags": _tag()},
    ]
    topo = api.build_topology(mods)
    assert topo.gateway_id == "gw" and topo.usable
    assert [m.module_id for m in topo.external_units] == ["e1"]


def test_b7_gateway_domain() -> None:
    assert api.sip_domain_for("G") == "G.bs.iotleg.com"
    assert api.sip_domain_for("G.bs.iotleg.com") == "G.bs.iotleg.com"


async def test_b8_sip_account_reuse_or_create(client) -> None:
    legrand, _ = client
    list_url = f"{BASE}/vde/sip/v1.0/devices/{GATEWAY_ID}/sipaccounts"
    post_url = f"{BASE}/vde/sip/v1.0/devices/{GATEWAY_ID}/sipaccount"
    cid = api.new_client_id()
    assert len(cid) == 22 and cid.isdigit() and cid[0] != "0"
    acct = {"clientId": cid, "sipUri": f"sip:{USER_OID}_{cid}@{GATEWAY_ID}.bs.iotleg.com",
            "sipPassword": SIP_PASSWORD}
    with aioresponses() as mock:
        mock.get(list_url, payload=[{"clientId": "other"}, acct])
        account = await api.ensure_sip_account(legrand, GATEWAY_ID, cid, USER_OID)
        assert all(m == "GET" for (m, _u) in mock.requests)
    assert account.username == f"{USER_OID}_{cid}" and account.domain == f"{GATEWAY_ID}.bs.iotleg.com"
    with aioresponses() as mock:
        mock.get(list_url, payload=[])
        mock.post(post_url, payload=acct)
        await api.ensure_sip_account(legrand, GATEWAY_ID, cid, USER_OID)
        posts = [c for (m, _u), cs in mock.requests.items() if m == "POST" for c in cs]
    assert len(posts) == 1
    assert posts[0].kwargs["json"] == {
        "clientId": cid, "clientName": "Home Assistant",
        "sipUri": f"{USER_OID}_{cid}@{GATEWAY_ID}.bs.iotleg.com"}


async def test_b8_client_id_persists(hass) -> None:
    """The client id is stored once per entry and reused after a restart."""
    from homeassistant.helpers.storage import Store

    store = Store(hass, 1, "bticino_c100x.entry1")
    first = api.new_client_id()
    await store.async_save({"client_id": first})
    again = Store(hass, 1, "bticino_c100x.entry1")
    assert (await again.async_load())["client_id"] == first


async def test_b9_error_fields_are_safe(client) -> None:
    legrand, _ = client
    with aioresponses() as mock:
        mock.get(re.compile(rf"{BASE}/servicecatalog/api/v3.0/plants/.*/modules"),
                 payload={"secretField": ACCESS, "plantId": PLANT_ID})
        with pytest.raises(api.ApiError) as err:
            await legrand.modules(PLANT_ID)
    e = err.value
    assert e.as_dict() == {"operation": "GET /servicecatalog/api/v3.0/plants/{plantId}/modules",
                           "status": 200, "reason": "unexpected_object", "body_kind": "object",
                           "keys": ["plantId", "secretField"]}
    text = str(e) + repr(e.as_dict())
    assert PLANT_ID not in text and ACCESS not in text


def test_b10_visible_staircase_modules_only() -> None:
    mods = [
        {"id": "gw", "device": "gateway"},
        {"id": "lock", "device": "lock", "deviceType": "Lock", "name": "Gate",
         "tags": _tag(2, 1)},
        {"id": "relay", "device": "light", "deviceType": "Staircase",
         "name": "Driveway", "tags": _tag(1, 2)},
        {"id": "hidden", "device": "light", "deviceType": "Staircase",
         "name": "Hidden", "tags": _tag(0, 3)},
        {"id": "other-light", "device": "light", "deviceType": "Light",
         "name": "Garden", "tags": _tag(1, 4)},
        {"id": "dot-lock", "device": "lock", "deviceType": "Lock",
         "name": "2", "tags": _tag(0, 5)},
        {"id": "eu", "device": "eu", "deviceType": "EU", "tags": _tag(1, 6)},
    ]
    topo = api.build_topology(mods)
    assert [m.module_id for m in topo.locks] == ["lock"]
    assert [m.module_id for m in topo.staircases] == ["relay"]
    assert topo.staircases[0].name == "Driveway"
    assert api.staircase_label(topo.staircases[0]) == "Driveway"
    unnamed = api.Module("x", "staircase", "  ", 1)
    assert api.staircase_label(unnamed) == "Staircase"


def test_b6b_catalog_fields_disagree() -> None:
    mods = [
        {"id": "gw", "device": "gateway", "deviceType": "C1X"},
        {"id": "l1", "device": "lock", "deviceType": "Lock", "tags": _tag(2, 1)},
        {"id": "e1", "device": "audioVideoTerminal", "deviceType": "EU", "tags": _tag(2, 0)},
        {"id": "e0", "device": "audioVideoTerminal", "deviceType": "EU", "tags": _tag(0, 4)},
    ]
    topo = api.build_topology(mods)
    assert topo.gateway_id == "gw"
    assert [m.module_id for m in topo.locks] == ["l1"]
    assert [m.module_id for m in topo.external_units] == ["e1"]
