"""C. mTLS client certificate (spec 01 §3)."""

from __future__ import annotations

import asyncio
import base64
from datetime import UTC, datetime, timedelta
import os
import re

import aiohttp
from aioresponses import aioresponses
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import pytest

from custom_components.bticino_c100x import certificate
from custom_components.bticino_c100x.api import LegrandApi

from .helpers import ACCESS, EMAIL, GATEWAY_ID, PLANT_ID, USER_OID, make_ca, pem

CID = "1234567890123456789012"
TENANT_URL = re.compile(r"^https://login\.microsoftonline\.com/dummy-tenant-id/oauth2/token\?resource=dummy-cert-client-id$")
CERTS = "https://api.example.test/certificate/api/v1.0/ca/information/"


async def _token() -> str:
    return ACCESS


async def _run(func, *args):
    return func(*args)


def test_c2_csr_content() -> None:
    key, csr = certificate.build_csr(CID, USER_OID, GATEWAY_ID, EMAIL)
    oids = [a.oid for a in csr.subject]
    assert oids == [NameOID.COMMON_NAME, NameOID.ORGANIZATIONAL_UNIT_NAME,
                    NameOID.ORGANIZATION_NAME, NameOID.LOCALITY_NAME,
                    NameOID.STATE_OR_PROVINCE_NAME, NameOID.COUNTRY_NAME,
                    NameOID.EMAIL_ADDRESS]
    assert [a.value for a in csr.subject] == [CID, "C100X", "LEGRAND", "Paris", "France", "FR", EMAIL]
    san = csr.extensions.get_extension_for_class(x509.SubjectAlternativeName)
    assert not san.critical
    assert san.value.get_values_for_type(x509.UniformResourceIdentifier) == [
        f"sip:{USER_OID}_{CID}@{GATEWAY_ID}.bs.iotleg.com"]
    assert isinstance(key.curve, ec.SECP256R1)
    assert isinstance(csr.signature_hash_algorithm, hashes.SHA256)
    assert csr.is_signature_valid
    _, no_mail = certificate.build_csr(CID, USER_OID, GATEWAY_ID, None)
    assert NameOID.EMAIL_ADDRESS not in [a.oid for a in no_mail.subject]


async def test_c1_c3_c4_provision(tmp_path) -> None:
    pki = make_ca(tmp_path / "pki")
    issued: dict = {}

    def sign(url, **kwargs):
        body = kwargs["json"]
        csr = x509.load_der_x509_csr(base64.b64decode(body["csr"]))
        cert, _ = pki.issue(CID, public_key=csr.public_key(), days=400)
        issued["cert"] = cert
        from aioresponses import CallbackResult
        return CallbackResult(payload={"cert": base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode()})

    paths = certificate.CertPaths(tmp_path / "store" / "entry")
    plant = {"id": PLANT_ID}  # defaults must apply
    async with aiohttp.ClientSession() as http:
        legrand = LegrandApi(http, _token)
        with aioresponses() as mock:
            mock.post(TENANT_URL, payload={"access_token": "app-token-1"})
            mock.post(f"{CERTS}clientCerts", callback=sign)
            der = pki.ca_cert.public_bytes(serialization.Encoding.DER)
            mock.get(f"{CERTS}CACerts", payload={"chain": base64.b64encode(der).decode()})
            expiry = await certificate.provision(
                _run, http, legrand, paths, client_id=CID, user_oid=USER_OID,
                gateway_id=GATEWAY_ID, plant=plant)
            calls = {(m, str(u)): c for (m, u), c in mock.requests.items()}
    (app_call,) = next(c for (m, u), c in calls.items() if "microsoftonline" in u)
    assert app_call.kwargs["data"] == {"client_id": "dummy-cert-client-id",
                                       "client_secret": "dummy-cert-client-secret-456",
                                       "grant_type": "client_credentials"}
    (post,) = calls[("POST", f"{CERTS}clientCerts")]
    assert post.kwargs["headers"]["Authorization"] == "Bearer app-token-1"
    assert post.kwargs["headers"]["UserToken"] == ACCESS
    body = post.kwargs["json"]
    body.pop("csr")
    assert body == {
        "sender": {"addressType": "addressLocation",
                   "plant": {"_gatewayDbIdx": -1, "country": "fr", "dbIdx": -1, "id": PLANT_ID,
                             "name": "Home", "ownerEmail": "", "ownerId": USER_OID, "type": None},
                   "system": "information"},
        "template": "sipuser"}
    for path in (paths.cert, paths.ca, paths.key):
        assert os.stat(path).st_mode & 0o777 == 0o600
    for path in (paths.cert, paths.ca):
        lines = path.read_text().strip().splitlines()
        assert lines[0] == "-----BEGIN CERTIFICATE-----"
        assert all(len(line) == 64 for line in lines[1:-2]) and len(lines[-2]) <= 64
    assert b"BEGIN PRIVATE KEY" in paths.key.read_bytes()
    assert expiry == issued["cert"].not_valid_after_utc
    assert certificate.stored_expiry(paths) == expiry


@pytest.mark.parametrize(("days", "renew"), [(31, False), (29, True)])
def test_c5_renewal_window(tmp_path, days: int, renew: bool) -> None:
    pki = make_ca(tmp_path / "pki")
    cert, key = pki.issue(CID, days=days)
    paths = certificate.CertPaths(tmp_path / "s")
    certificate.save_bundle(paths, pem(cert).decode(), key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()), pki.ca_pem.decode())
    assert certificate.needs_renewal(certificate.stored_expiry(paths)) is renew
    assert certificate.needs_renewal(None) is True
