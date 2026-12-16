"""A. Login and tokens (spec 01 §1)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import re
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

from aioresponses import aioresponses
import pytest

from custom_components.bticino_c100x import auth

from .helpers import ACCESS, ACCESS2, EMAIL, PASSWORD, REFRESH, SETTINGS_PAGE, make_jwt

B2C = "https://b2c.example.test"
AUTHORIZE = re.compile(r"^https://b2c\.example\.test/dummytenant\.onmicrosoft\.com/oauth2/v2\.0/authorize\?.*")
SELF_ASSERTED = re.compile(r"^https://b2c\.example\.test/dummytenant\.onmicrosoft\.com/B2C_1_dummy_signin/SelfAsserted\?.*")
CONFIRMED = re.compile(r"^https://b2c\.example\.test/.*/api/CombinedSigninAndSignup/confirmed\?.*")
TOKEN = re.compile(r"^https://b2c\.example\.test/dummytenant\.onmicrosoft\.com/oauth2/v2\.0/token\?p=B2C_1_dummy_signin$")


def _calls(mock: aioresponses, pattern: re.Pattern) -> list:
    out = []
    for (method, url), calls in mock.requests.items():
        if pattern.match(str(url)):
            out.extend((method, url, c) for c in calls)
    return out


def _happy(mock: aioresponses, *, page: str = SETTINGS_PAGE, status: str = "200",
           location: str = "dummyapp://auth?code=XYZ&state=1", token_body=None) -> None:
    mock.get(AUTHORIZE, status=200, body=page)
    mock.post(SELF_ASSERTED, status=200, body=f'{{"status":"{status}"}}')
    mock.get(CONFIRMED, status=302, headers={"Location": location})
    mock.post(TOKEN, status=200, payload=token_body or {
        "access_token": ACCESS, "refresh_token": REFRESH, "expires_in": 3600})


async def test_a1_authorize_has_all_params_and_s256_challenge() -> None:
    with aioresponses() as mock:
        _happy(mock)
        await auth.login(EMAIL, PASSWORD)
        (_, url, _call), = _calls(mock, AUTHORIZE)
        query = {k: v[0] for k, v in parse_qs(urlsplit(str(url)).query).items()}
        assert set(query) == {"p", "client_id", "response_type", "redirect_uri",
                              "response_mode", "scope", "code_challenge",
                              "code_challenge_method"}
        assert query["response_type"] == "code" and query["response_mode"] == "query"
        assert query["code_challenge_method"] == "S256"
        (_, _, token_call), = _calls(mock, TOKEN)
        verifier = token_call.kwargs["data"]["code_verifier"]
        assert 43 <= len(verifier) <= 128
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        assert query["code_challenge"] == expected and "=" not in expected


@pytest.mark.parametrize("missing", ["csrf", "transId", "tenant"])
def test_a2_settings_parsing(missing: str) -> None:
    assert auth.parse_settings(SETTINGS_PAGE) == (
        "csrf-token-xyz", "StateProperties=abc123",
        "/dummytenant.onmicrosoft.com/B2C_1_dummy_signin")
    broken = SETTINGS_PAGE.replace(f'"{missing}"', '"other"')
    with pytest.raises(auth.AuthError) as err:
        auth.parse_settings(broken)
    assert err.value.reason_code == "auth_page_incomplete"


async def test_a3_self_asserted_headers_fields_and_no_password_leak(caplog, monkeypatch) -> None:
    spawned: list = []
    real_popen = subprocess.Popen.__init__

    def spy(self, args, *a, **kw):  # process-list spy
        spawned.append(args)
        return real_popen(self, args, *a, **kw)

    async def spy_exec(*args, **kw):
        spawned.append(args)
        raise AssertionError("no subprocess expected")

    monkeypatch.setattr(subprocess.Popen, "__init__", spy)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spy_exec)
    with aioresponses() as mock:
        _happy(mock)
        await auth.login(EMAIL, PASSWORD)
        (_, _, call), = _calls(mock, SELF_ASSERTED)
        headers = call.kwargs["headers"]
        assert headers["X-CSRF-TOKEN"] == "csrf-token-xyz"
        assert headers["X-Requested-With"] == "XMLHttpRequest"
        assert headers["Content-Type"].startswith("application/x-www-form-urlencoded")
        assert call.kwargs["data"] == {"request_type": "RESPONSE",
                                       "logonIdentifier": EMAIL, "password": PASSWORD}
    with aioresponses() as mock:
        _happy(mock, status="400")
        with pytest.raises(auth.AuthError) as err:
            await auth.login(EMAIL, PASSWORD)
    assert PASSWORD not in str(err.value) and PASSWORD not in repr(err.value)
    assert PASSWORD not in caplog.text
    assert all(PASSWORD not in str(argv) for argv in spawned)


async def test_a4_rejected_and_non_json() -> None:
    with aioresponses() as mock:
        _happy(mock, status="400")
        with pytest.raises(auth.AuthError) as err:
            await auth.login(EMAIL, PASSWORD)
        assert err.value.reason_code == "credentials_rejected"
    with aioresponses() as mock:
        mock.get(AUTHORIZE, status=200, body=SETTINGS_PAGE)
        mock.post(SELF_ASSERTED, status=200, body="<html>oops</html>")
        with pytest.raises(auth.AuthError) as err:
            await auth.login(EMAIL, PASSWORD)
        assert err.value.reason_code == "invalid_login_response"


async def test_a5_code_exchange_and_missing_code() -> None:
    with aioresponses() as mock:
        _happy(mock)
        await auth.login(EMAIL, PASSWORD)
        (_, _, confirmed), = _calls(mock, CONFIRMED)
        assert confirmed.kwargs["allow_redirects"] is False
        (_, _, call), = _calls(mock, TOKEN)
        form = call.kwargs["data"]
        assert form["code"] == "XYZ" and form["grant_type"] == "authorization_code"
        assert form["code_verifier"]
    with aioresponses() as mock:
        _happy(mock, location="dummyapp://auth?error=nope")
        with pytest.raises(auth.AuthError) as err:
            await auth.login(EMAIL, PASSWORD)
        assert err.value.reason_code == "missing_auth_code"
        assert not _calls(mock, TOKEN)


async def test_a6_refresh_keeps_old_refresh_and_default_expiry() -> None:
    with aioresponses() as mock:
        mock.post(TOKEN, status=200, payload={"access_token": ACCESS2})
        before = time.time()
        tokens = await auth.refresh_tokens(REFRESH)
        assert tokens.refresh_token == REFRESH
        assert before + 3600 - 2 <= tokens.expires_at <= time.time() + 3600 + 2


async def test_a7_refresh_then_login_and_single_flight() -> None:
    soon = auth.TokenSet(ACCESS, REFRESH, time.time() + 200)  # inside the 300 s margin
    manager = auth.TokenManager(EMAIL, PASSWORD, soon)
    with aioresponses() as mock:
        mock.post(TOKEN, status=200, payload={"access_token": ACCESS2, "expires_in": 3600},
                  repeat=True)
        results = await asyncio.gather(*(manager.async_access_token() for _ in range(10)))
        assert set(results) == {ACCESS2}
        assert len(_calls(mock, TOKEN)) == 1
        assert _calls(mock, TOKEN)[0][2].kwargs["data"]["grant_type"] == "refresh_token"
    manager = auth.TokenManager(EMAIL, PASSWORD, auth.TokenSet(ACCESS, REFRESH, 0))
    with aioresponses() as mock:
        mock.post(TOKEN, status=400, payload={"error": "invalid_grant"})
        _happy(mock, token_body={"access_token": ACCESS2, "refresh_token": "new-r"})
        assert await manager.async_access_token() == ACCESS2
        grants = [c[2].kwargs["data"]["grant_type"] for c in _calls(mock, TOKEN)]
        assert grants == ["refresh_token", "authorization_code"]
        assert _calls(mock, SELF_ASSERTED)


def test_a8_user_oid_claims() -> None:
    assert auth.user_oid_from_jwt(make_jwt({"oid": "o-1", "sub": "s-1"})) == "o-1"
    assert auth.user_oid_from_jwt(make_jwt({"sub": "s-1"})) == "s-1"
    for bad in (make_jwt({"name": "x"}), "not-a-jwt"):
        with pytest.raises(auth.AuthError) as err:
            auth.user_oid_from_jwt(bad)
        assert err.value.reason_code == "token_claims_invalid"


async def test_a9_restored_tokens_need_no_network() -> None:
    saved: list[auth.TokenSet] = []
    manager = auth.TokenManager(EMAIL, PASSWORD, None, saved.append)
    with aioresponses() as mock:
        _happy(mock)
        await manager.async_access_token()
    assert saved and saved[-1].access_token == ACCESS
    restored = auth.TokenManager(EMAIL, PASSWORD, saved[-1])
    with aioresponses() as mock:  # nothing registered: any request would fail
        assert await restored.async_access_token() == ACCESS
        assert not mock.requests
