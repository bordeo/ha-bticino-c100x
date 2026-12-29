"""Legrand API gateway client and installation topology rules (spec 01 §2)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import json
import logging
import secrets
from typing import Any

import aiohttp

from .const import legrand

_LOGGER = logging.getLogger(__name__)

SIP_DOMAIN_SUFFIX = ".bs.iotleg.com"
GET_BACKOFF = (1.0, 2.0)  # 3 attempts in total
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=30)


def _kind(body: Any) -> str:
    if body is None:
        return "null"
    for kind, types in (("list", list), ("object", dict), ("string", str), ("bool", bool)):
        if isinstance(body, types):
            return kind
    if isinstance(body, (int, float)):
        return "number"
    return type(body).__name__


class ApiError(Exception):
    """API failure that only exposes safe, id-free fields."""

    def __init__(
        self,
        operation: str,
        reason: str,
        *,
        status: int | None = None,
        body: Any = None,
    ) -> None:
        self.operation = operation
        self.reason = reason
        self.status = status
        self.body_kind = _kind(body)
        self.keys: list[str] = sorted(body) if isinstance(body, dict) else []
        super().__init__(
            f"{operation}: {reason} (status={status}, body={self.body_kind})"
        )

    _SAFE_FIELDS = ("operation", "reason", "status", "body_kind", "keys")

    def as_dict(self) -> dict[str, Any]:
        """Only the non-sensitive fields, for logs and diagnostics."""
        return dict(zip(self._SAFE_FIELDS, (getattr(self, f) for f in self._SAFE_FIELDS)))


TokenGetter = Callable[[], Awaitable[str]]


class LegrandApi:
    """Thin wrapper around the API gateway calls this integration needs."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token_getter: TokenGetter,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._http = session
        self._token = token_getter
        self._sleep = sleep
        self.last_status: int | None = None

    def _headers(self, user_token: str, bearer: str | None = None) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {bearer or user_token}",
            "UserToken": user_token,
            "Ocp-Apim-Subscription-Key": legrand("API_SUBSCRIPTION_KEY"),
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def request(
        self,
        method: str,
        path: str,
        label: str,
        *,
        payload: Any = None,
        bearer: str | None = None,
        retry: bool | None = None,
    ) -> Any:
        """Call ``path`` and return the decoded JSON body (None for 204)."""
        do_retry = (method == "GET") if retry is None else retry
        attempts = 1 + (len(GET_BACKOFF) if do_retry else 0)
        url = f"{legrand('API_BASE')}{path}"
        for attempt in range(attempts):
            headers = self._headers(await self._token(), bearer)
            try:
                async with self._http.request(
                    method, url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT
                ) as resp:
                    status = resp.status
                    self.last_status = status
                    text = await resp.text() if status != 204 else ""
            except (aiohttp.ClientError, TimeoutError) as err:
                raise ApiError(label, "http_error") from err
            if status >= 500 and attempt + 1 < attempts:
                _LOGGER.debug("%s returned %s, retrying", label, status)
                await self._sleep(GET_BACKOFF[attempt])
                continue
            if status >= 400:
                raise ApiError(label, "http_error", status=status)
            if status == 204 or not text.strip():
                return None
            try:
                return json.loads(text)
            except ValueError as err:
                raise ApiError(label, "unparseable_json", status=status) from err
        raise ApiError(label, "http_error")  # pragma: no cover

    # -- typed calls -------------------------------------------------------

    async def plants(self) -> list[dict[str, Any]]:
        label = "GET /servicecatalog/api/v3.0/plants"
        body = await self.request("GET", "/servicecatalog/api/v3.0/plants", label)
        return _list_from(body, label, ("plants", "value"), self.last_status)

    async def plant(self, plant_id: str) -> dict[str, Any]:
        label = "GET /servicecatalog/api/v3.0/plants/{plantId}"
        body = await self.request("GET", f"/servicecatalog/api/v3.0/plants/{plant_id}", label)
        if isinstance(body, dict) and isinstance(body.get("plant"), dict):
            body = body["plant"]
        if body is None:
            raise ApiError(label, "null_body", status=self.last_status, body=body)
        if not isinstance(body, dict):
            raise ApiError(label, "invalid_type", status=self.last_status, body=body)
        return body

    async def modules(self, plant_id: str) -> list[dict[str, Any]]:
        label = "GET /servicecatalog/api/v3.0/plants/{plantId}/modules"
        body = await self.request(
            "GET", f"/servicecatalog/api/v3.0/plants/{plant_id}/modules", label
        )
        return _list_from(body, label, ("modules", "value"), self.last_status)

    async def sip_accounts(self, gateway_id: str) -> list[dict[str, Any]]:
        label = "GET /vde/sip/v1.0/devices/{gatewayId}/sipaccounts"
        body = await self.request("GET", f"/vde/sip/v1.0/devices/{gateway_id}/sipaccounts", label)
        return _list_from(body, label, (), self.last_status)

    async def create_sip_account(self, gateway_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        label = "POST /vde/sip/v1.0/devices/{gatewayId}/sipaccount"
        body = await self.request(
            "POST", f"/vde/sip/v1.0/devices/{gateway_id}/sipaccount", label, payload=payload
        )
        if body is None:
            raise ApiError(label, "null_body", status=self.last_status, body=body)
        if not isinstance(body, dict):
            raise ApiError(label, "invalid_type", status=self.last_status, body=body)
        return body


def _list_from(
    body: Any, label: str, wrappers: tuple[str, ...], status: int | None
) -> list[dict[str, Any]]:
    if isinstance(body, list):
        return [item for item in body if isinstance(item, dict)]
    if body is None:
        raise ApiError(label, "null_body", status=status, body=body)
    if isinstance(body, dict):
        for key in wrappers:
            if isinstance(body.get(key), list):
                return [item for item in body[key] if isinstance(item, dict)]
        raise ApiError(label, "unexpected_object", status=status, body=body)
    raise ApiError(label, "invalid_type", status=status, body=body)


# -- topology -------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class Module:
    module_id: str
    kind: str
    name: str
    button_id: int
    address: str | None = None


@dataclass(slots=True)
class Topology:
    gateway_id: str | None
    locks: list[Module] = field(default_factory=list)
    external_units: list[Module] = field(default_factory=list)
    staircases: list[Module] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return bool(self.gateway_id) and bool(self.locks)

    @property
    def sip_domain(self) -> str:
        return sip_domain_for(self.gateway_id or "")


def sip_domain_for(gateway_id: str) -> str:
    if gateway_id.endswith(SIP_DOMAIN_SUFFIX):
        return gateway_id
    return f"{gateway_id}{SIP_DOMAIN_SUFFIX}"


def _module_kind(module: dict[str, Any]) -> str:
    """Classify a module; the two catalog fields can disagree.

    Real plants report e.g. device="audioVideoTerminal" with deviceType="EU",
    and device="gateway" with deviceType="C1X", so a module counts as a kind
    when either field names it.
    """
    names = {
        str(module.get(key)).casefold()
        for key in ("device", "deviceType")
        if isinstance(module.get(key), str) and module.get(key)
    }
    for kind in ("gateway", "lock", "eu"):
        if kind in names:
            return kind
    return ""


def _is_staircase(module: dict[str, Any]) -> bool:
    """True for the Door Entry star-key relay (`light` / `Staircase`).

    Other homepage commands, including extra numbered camera or lock entries,
    are not staircase modules and stay out of this list.
    """
    device = str(module.get("device") or "").casefold()
    device_type = str(module.get("deviceType") or "").casefold()
    return device == "light" and device_type == "staircase"


def staircase_label(module: Module) -> str:
    """Door Entry custom name, or ``Staircase`` when the catalog name is empty."""
    return module.name.strip() or "Staircase"


def private_address(module: dict[str, Any]) -> dict[str, Any] | None:
    """Return the decoded PrivateAddress tag, or None if absent or unparseable."""
    tags = module.get("tags")
    if not isinstance(tags, list):
        return None
    for tag in tags:
        if isinstance(tag, dict) and tag.get("key") == "PrivateAddress":
            value = tag.get("value")
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    return None
            return value if isinstance(value, dict) else None
    return None


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def build_topology(modules: list[dict[str, Any]]) -> Topology:
    """Apply the official app's visibility rules to a plant's module list."""
    gateway: str | None = None
    locks: list[Module] = []
    units: list[Module] = []
    staircases: list[Module] = []
    for module in modules:
        kind = _module_kind(module)
        staircase = _is_staircase(module)
        module_id = module.get("id")
        if not isinstance(module_id, str) or not module_id:
            continue
        if kind == "gateway":
            gateway = gateway or module_id
            continue
        if kind not in ("lock", "eu") and not staircase:
            continue
        tag = private_address(module)
        if tag is None or _as_int(tag.get("visible"), -1) not in (1, 2):
            continue
        address = None
        for entry in tag.get("addressValues") or []:
            if isinstance(entry, dict) and entry.get("name") == "address":
                address = str(entry.get("value"))
        item = Module(
            module_id=module_id,
            kind="staircase" if staircase else kind,
            name=str(module.get("name") or ""),
            button_id=_as_int(tag.get("buttonId"), 0),
            address=address,
        )
        if staircase:
            staircases.append(item)
        else:
            (locks if kind == "lock" else units).append(item)
    locks.sort(key=lambda m: m.button_id)
    units.sort(key=lambda m: m.button_id)
    staircases.sort(key=lambda m: m.button_id)
    return Topology(
        gateway_id=gateway, locks=locks, external_units=units, staircases=staircases
    )


def plant_labels(plants: list[dict[str, Any]]) -> dict[str, str]:
    """Map plant id -> label; duplicate names get the id's last 4 characters."""
    names: dict[str, int] = {}
    for plant in plants:
        name = str(plant.get("name") or "Home")
        names[name] = names.get(name, 0) + 1
    labels: dict[str, str] = {}
    for plant in plants:
        pid = str(plant.get("id"))
        name = str(plant.get("name") or "Home")
        labels[pid] = f"{name} (…{pid[-4:]})" if names[name] > 1 else name
    return labels


# -- SIP account ------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class SipAccount:
    client_id: str
    username: str
    domain: str
    password: str

    def __repr__(self) -> str:  # never show the password or ids
        return "SipAccount(<redacted>)"


def new_client_id() -> str:
    """22-digit decimal string, first digit non-zero, from a CSPRNG."""
    return str(secrets.randbelow(9 * 10**21) + 10**21)


def parse_sip_account(obj: dict[str, Any]) -> SipAccount:
    uri = str(obj.get("sipUri") or "")
    if uri.lower().startswith("sip:"):
        uri = uri[4:]
    user, _, domain = uri.partition("@")
    password = obj.get("sipPassword")
    if not user or not domain or not isinstance(password, str) or not password:
        raise ApiError("sip account", "unexpected_object", body=obj)
    return SipAccount(str(obj.get("clientId") or ""), user, domain, password)


async def ensure_sip_account(
    api: LegrandApi, gateway_id: str, client_id: str, user_oid: str
) -> SipAccount:
    """Reuse the account matching ``client_id`` or create it (no auto-retry)."""
    for account in await api.sip_accounts(gateway_id):
        if str(account.get("clientId")) == client_id:
            _LOGGER.debug("Reusing existing SIP account")
            return parse_sip_account(account)
    body = {
        "clientId": client_id,
        "clientName": "Home Assistant",
        "sipUri": f"{user_oid}_{client_id}@{sip_domain_for(gateway_id)}",
    }
    _LOGGER.info("Creating SIP account for this Home Assistant instance")
    return parse_sip_account(await api.create_sip_account(gateway_id, body))
