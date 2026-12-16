"""Door Entry account sign-in (Azure AD B2C code flow with PKCE) and token upkeep."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import json
import logging
import re
import secrets
import time
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp

from .const import legrand

_LOGGER = logging.getLogger(__name__)

HTTP_TIMEOUT = aiohttp.ClientTimeout(total=30)
EARLY_EXPIRY_SECONDS = 300
DEFAULT_LIFETIME_SECONDS = 3600


class AuthError(Exception):
    """Sign-in or token failure carrying only a reason code."""

    def __init__(self, reason_code: str) -> None:
        super().__init__(f"authentication failed ({reason_code})")
        self.reason_code = reason_code

    @property
    def is_invalid_credentials(self) -> bool:
        return self.reason_code == "credentials_rejected"


@dataclass(slots=True)
class TokenSet:
    access_token: str
    refresh_token: str | None
    expires_at: float  # unix time

    def usable(self, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        return bool(self.access_token) and current < self.expires_at - EARLY_EXPIRY_SECONDS


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_pkce_pair() -> tuple[str, str]:
    """Return (verifier, S256 challenge)."""
    verifier = _b64url(secrets.token_bytes(48))  # 64 URL-safe characters
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def user_oid_from_jwt(token: str) -> str:
    """Return the ``oid`` (or ``sub``) claim of an access token."""
    try:
        payload_part = token.split(".")[1]
        payload_part += "=" * (-len(payload_part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload_part))
    except (IndexError, ValueError, TypeError) as err:
        raise AuthError("token_claims_invalid") from err
    if isinstance(claims, dict):
        for claim in ("oid", "sub"):
            value = claims.get(claim)
            if isinstance(value, str) and value:
                return value
    raise AuthError("token_claims_invalid")


_SETTINGS_RE = re.compile(r"SETTINGS\s*=\s*\{")


def parse_settings(page: str) -> tuple[str, str, str]:
    """Extract csrf, transId and hosts.tenant from the B2C sign-in page."""
    settings: dict[str, Any] = {}
    found = _SETTINGS_RE.search(page)
    if found:
        try:
            obj, _ = json.JSONDecoder().raw_decode(page, found.end() - 1)
            if isinstance(obj, dict):
                settings = obj
        except ValueError:
            settings = {}
    if not settings:
        # Loose fallback: pick the fields wherever they appear.
        for key in ("csrf", "transId"):
            hit = re.search(rf'"{key}"\s*:\s*"([^"]*)"', page)
            if hit:
                settings[key] = hit.group(1)
        hit = re.search(r'"hosts"\s*:\s*\{[^}]*?"tenant"\s*:\s*"([^"]*)"', page)
        if hit:
            settings["hosts"] = {"tenant": hit.group(1)}
    csrf = settings.get("csrf")
    trans = settings.get("transId")
    hosts = settings.get("hosts")
    tenant = hosts.get("tenant") if isinstance(hosts, dict) else None
    if not (isinstance(csrf, str) and csrf and isinstance(trans, str) and trans):
        raise AuthError("auth_page_incomplete")
    if not (isinstance(tenant, str) and tenant.startswith("/")):
        raise AuthError("auth_page_incomplete")
    return csrf, trans, tenant


def _token_url() -> str:
    return f"{legrand('B2C_BASE')}/{legrand('B2C_TENANT')}/oauth2/v2.0/token"


async def _post_token(form: dict[str, str], previous_refresh: str | None) -> TokenSet:
    try:
        async with aiohttp.ClientSession(timeout=HTTP_TIMEOUT) as http, http.post(
            _token_url(), params={"p": legrand("B2C_POLICY")}, data=form
        ) as resp:
            status = resp.status
            try:
                body = await resp.json(content_type=None)
            except (ValueError, aiohttp.ContentTypeError):
                body = None
    except (aiohttp.ClientError, TimeoutError) as err:
        raise AuthError("transport_failed") from err
    if status >= 400 or not isinstance(body, dict) or not body.get("access_token"):
        raise AuthError("token_exchange_failed")
    try:
        lifetime = int(body.get("expires_in") or DEFAULT_LIFETIME_SECONDS)
    except (TypeError, ValueError):
        lifetime = DEFAULT_LIFETIME_SECONDS
    return TokenSet(
        access_token=str(body["access_token"]),
        refresh_token=body.get("refresh_token") or previous_refresh,
        expires_at=time.time() + lifetime,
    )


async def exchange_code(code: str, verifier: str) -> TokenSet:
    return await _post_token(
        {
            "grant_type": "authorization_code",
            "client_id": legrand("B2C_CLIENT_ID"),
            "code": code,
            "code_verifier": verifier,
            "redirect_uri": legrand("B2C_REDIRECT_URI"),
            "scope": legrand("B2C_SCOPE"),
        },
        None,
    )


async def refresh_tokens(refresh_token: str) -> TokenSet:
    return await _post_token(
        {
            "grant_type": "refresh_token",
            "client_id": legrand("B2C_CLIENT_ID"),
            "refresh_token": refresh_token,
            "redirect_uri": legrand("B2C_REDIRECT_URI"),
            "scope": legrand("B2C_SCOPE"),
        },
        refresh_token,
    )


async def login(email: str, password: str) -> TokenSet:
    """Run the full browser-style sign-in and return fresh tokens."""
    base, policy = legrand("B2C_BASE"), legrand("B2C_POLICY")
    verifier, challenge = make_pkce_pair()
    headers = {"User-Agent": legrand("B2C_USER_AGENT")}
    # B2C names one of its session cookies "x-ms-cpim-cache|<id>". aiohttp's
    # cookie jar quotes names that contain "|", and B2C then answers the
    # credential POST with HTTP 400. Keep the cookies ourselves and send them
    # back verbatim, the way a plain HTTP client does.
    cookies: dict[str, str] = {}

    def remember(resp: aiohttp.ClientResponse) -> None:
        for raw in resp.headers.getall("Set-Cookie", []):
            name, sep, value = raw.split(";", 1)[0].partition("=")
            if sep and name.strip():
                cookies[name.strip()] = value.strip()

    def with_cookies(extra: dict[str, str] | None = None) -> dict[str, str]:
        sent = dict(extra or {})
        if cookies:
            sent["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        return sent

    try:
        async with aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(), timeout=HTTP_TIMEOUT, headers=headers
        ) as http:
            authorize = {
                "p": policy,
                "client_id": legrand("B2C_CLIENT_ID"),
                "response_type": "code",
                "redirect_uri": legrand("B2C_REDIRECT_URI"),
                "response_mode": "query",
                "scope": legrand("B2C_SCOPE"),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
            async with http.get(
                f"{base}/{legrand('B2C_TENANT')}/oauth2/v2.0/authorize", params=authorize
            ) as resp:
                page = await resp.text()
                remember(resp)
            csrf, trans_id, tenant_path = parse_settings(page)
            _LOGGER.debug("B2C sign-in page parsed")

            async with http.post(
                f"{base}{tenant_path}/SelfAsserted",
                params={"tx": trans_id, "p": policy},
                headers=with_cookies({
                    "X-CSRF-TOKEN": csrf,
                    "X-Requested-With": "XMLHttpRequest",
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                }),
                data={
                    "request_type": "RESPONSE",
                    "logonIdentifier": email,
                    "password": password,
                },
            ) as resp:
                raw = await resp.text()
                remember(resp)
            try:
                verdict = json.loads(raw)
            except ValueError as err:
                raise AuthError("invalid_login_response") from err
            if not isinstance(verdict, dict) or str(verdict.get("status")) != "200":
                raise AuthError("credentials_rejected")
            _LOGGER.debug("B2C credentials accepted")

            async with http.get(
                f"{base}{tenant_path}/api/CombinedSigninAndSignup/confirmed",
                params={"csrf_token": csrf, "tx": trans_id, "p": policy},
                headers=with_cookies(),
                allow_redirects=False,
            ) as resp:
                location = resp.headers.get("Location", "")
    except (aiohttp.ClientError, TimeoutError) as err:
        raise AuthError("transport_failed") from err
    codes = parse_qs(urlsplit(location).query).get("code")
    if not codes or not codes[0]:
        raise AuthError("missing_auth_code")
    return await exchange_code(codes[0], verifier)


TokensChanged = Callable[[TokenSet], Awaitable[None] | None]


class TokenManager:
    """Keeps a usable access token; one refresh or login at a time."""

    def __init__(
        self,
        email: str,
        password: str,
        tokens: TokenSet | None = None,
        on_change: TokensChanged | None = None,
    ) -> None:
        self._email = email
        self._password = password
        self._tokens = tokens
        self._on_change = on_change
        self._lock = asyncio.Lock()

    @property
    def tokens(self) -> TokenSet | None:
        return self._tokens

    def set_password(self, password: str) -> None:
        self._password = password

    async def _store(self, tokens: TokenSet) -> None:
        self._tokens = tokens
        if self._on_change is not None:
            result = self._on_change(tokens)
            if asyncio.iscoroutine(result):
                await result

    async def async_access_token(self) -> str:
        current = self._tokens
        if current is not None and current.usable():
            return current.access_token
        async with self._lock:
            current = self._tokens
            if current is not None and current.usable():
                return current.access_token
            if current is not None and current.refresh_token:
                try:
                    await self._store(await refresh_tokens(current.refresh_token))
                    _LOGGER.debug("Access token refreshed")
                    return self._tokens.access_token  # type: ignore[union-attr]
                except AuthError as err:
                    _LOGGER.warning("Token refresh failed: %s", err.reason_code)
                    current.refresh_token = None
            try:
                fresh = await login(self._email, self._password)
            except AuthError as err:
                _LOGGER.warning("Account sign-in failed: %s", err.reason_code)
                raise
            await self._store(fresh)
            _LOGGER.debug("Signed in to the Door Entry account")
            return fresh.access_token

    async def async_user_oid(self) -> str:
        return user_oid_from_jwt(await self.async_access_token())
