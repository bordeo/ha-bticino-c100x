"""mTLS client certificate for SIP: CSR, issue, storage and renewal (spec 01 §3)."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import logging
import os
from pathlib import Path
import textwrap
from typing import Any

import aiohttp
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from .api import ApiError, LegrandApi, sip_domain_for
from .const import legrand

_LOGGER = logging.getLogger(__name__)

RENEW_BEFORE = timedelta(days=30)
CERT_FILE, KEY_FILE, CA_FILE = "client.pem", "client.key", "ca.pem"
CERT_SERVICE_PATH = "/certificate/api/v1.0/ca/information/"


@dataclass(slots=True, frozen=True)
class CertPaths:
    folder: Path

    @property
    def cert(self) -> Path:
        return self.folder / CERT_FILE

    @property
    def key(self) -> Path:
        return self.folder / KEY_FILE

    @property
    def ca(self) -> Path:
        return self.folder / CA_FILE


def sip_identity(user_oid: str, client_id: str, gateway_id: str) -> str:
    return f"sip:{user_oid}_{client_id}@{sip_domain_for(gateway_id)}"


def build_csr(
    client_id: str, user_oid: str, gateway_id: str, owner_email: str | None
) -> tuple[ec.EllipticCurvePrivateKey, x509.CertificateSigningRequest]:
    key = ec.generate_private_key(ec.SECP256R1())
    rdns = [
        (NameOID.COMMON_NAME, client_id),
        (NameOID.ORGANIZATIONAL_UNIT_NAME, "C100X"),
        (NameOID.ORGANIZATION_NAME, "LEGRAND"),
        (NameOID.LOCALITY_NAME, "Paris"),
        (NameOID.STATE_OR_PROVINCE_NAME, "France"),
        (NameOID.COUNTRY_NAME, "FR"),
    ]
    if owner_email:
        rdns.append((NameOID.EMAIL_ADDRESS, owner_email))
    subject = x509.Name([x509.NameAttribute(oid, value) for oid, value in rdns])
    san = x509.SubjectAlternativeName(
        [x509.UniformResourceIdentifier(sip_identity(user_oid, client_id, gateway_id))]
    )
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(subject)
        .add_extension(san, critical=False)
        .sign(key, hashes.SHA256())
    )
    return key, csr


def csr_request_body(csr_der: bytes, plant: dict[str, Any], user_oid: str) -> dict[str, Any]:
    return {
        "csr": base64.b64encode(csr_der).decode("ascii"),
        "sender": {
            "addressType": "addressLocation",
            "plant": {
                "_gatewayDbIdx": -1,
                "country": plant.get("country") or "fr",
                "dbIdx": -1,
                "id": plant.get("id"),
                "name": plant.get("name") or "Home",
                "ownerEmail": plant.get("ownerEmail") or "",
                "ownerId": plant.get("ownerId") or user_oid,
                "type": plant.get("type"),
            },
            "system": "information",
        },
        "template": "sipuser",
    }


def der_b64_to_pem(b64: str, label: str = "CERTIFICATE") -> str:
    """Re-wrap one-line base64 DER as PEM with 64-character lines."""
    raw = base64.b64decode("".join(b64.split()))
    body = "\n".join(textwrap.wrap(base64.b64encode(raw).decode("ascii"), 64))
    return f"-----BEGIN {label}-----\n{body}\n-----END {label}-----\n"


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def save_bundle(paths: CertPaths, cert_pem: str, key_pem: bytes, ca_pem: str) -> None:
    _write_private(paths.key, key_pem)
    _write_private(paths.cert, cert_pem.encode("ascii"))
    _write_private(paths.ca, ca_pem.encode("ascii"))


def stored_expiry(paths: CertPaths) -> datetime | None:
    """notAfter (UTC) of the stored certificate, or None when not usable."""
    try:
        if not (paths.key.is_file() and paths.ca.is_file()):
            return None
        cert = x509.load_pem_x509_certificate(paths.cert.read_bytes())
    except (OSError, ValueError):
        return None
    return cert.not_valid_after_utc


def needs_renewal(expiry: datetime | None, now: datetime | None = None) -> bool:
    if expiry is None:
        return True
    return expiry - (now or datetime.now(UTC)) < RENEW_BEFORE


async def fetch_app_token(session: aiohttp.ClientSession) -> str:
    client_id = legrand("CERTIFICATE_CLIENT_ID")
    url = f"https://login.microsoftonline.com/{legrand('CERTIFICATE_TENANT_ID')}/oauth2/token"
    label = "POST certificate app token"
    try:
        async with session.post(
            url,
            params={"resource": client_id},
            data={
                "client_id": client_id,
                "client_secret": legrand("CERTIFICATE_CLIENT_SECRET"),
                "grant_type": "client_credentials",
            },
            timeout=aiohttp.ClientTimeout(total=30),
        ) as resp:
            status = resp.status
            try:
                body = await resp.json(content_type=None)
            except ValueError:
                body = None
    except (aiohttp.ClientError, TimeoutError) as err:
        raise ApiError(label, "http_error") from err
    if status >= 400:
        raise ApiError(label, "http_error", status=status)
    if not isinstance(body, dict) or not body.get("access_token"):
        raise ApiError(label, "unexpected_object", status=status, body=body)
    return str(body["access_token"])


async def provision(
    hass_executor: Any,
    session: aiohttp.ClientSession,
    api: LegrandApi,
    paths: CertPaths,
    *,
    client_id: str,
    user_oid: str,
    gateway_id: str,
    plant: dict[str, Any],
) -> datetime:
    """Issue a new client certificate, store it, and return its expiry.

    ``hass_executor`` is a coroutine function ``(func, *args)`` that runs
    blocking work off the event loop (``hass.async_add_executor_job``).
    """
    owner_email = plant.get("ownerEmail") or None
    key, csr = await hass_executor(build_csr, client_id, user_oid, gateway_id, owner_email)
    app_token = await fetch_app_token(session)
    body = csr_request_body(csr.public_bytes(serialization.Encoding.DER), plant, user_oid)
    issued = await api.request(
        "POST", f"{CERT_SERVICE_PATH}clientCerts", "POST clientCerts",
        payload=body, bearer=app_token, retry=False,
    )
    if not isinstance(issued, dict) or not isinstance(issued.get("cert"), str):
        raise ApiError("POST clientCerts", "unexpected_object", body=issued)
    chain = await api.request(
        "GET", f"{CERT_SERVICE_PATH}CACerts", "GET CACerts", bearer=app_token
    )
    if not isinstance(chain, dict) or not isinstance(chain.get("chain"), str):
        raise ApiError("GET CACerts", "unexpected_object", body=chain)
    cert_pem = der_b64_to_pem(issued["cert"])
    ca_pem = der_b64_to_pem(chain["chain"])
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    await hass_executor(save_bundle, paths, cert_pem, key_pem, ca_pem)
    expiry = x509.load_pem_x509_certificate(cert_pem.encode()).not_valid_after_utc
    _LOGGER.info("SIP client certificate issued, valid until %s", expiry.isoformat())
    return expiry
