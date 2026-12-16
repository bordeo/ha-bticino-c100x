"""Test doubles: dummy constants, JWTs, a test CA, a TLS SIP peer, STUN and a fake door."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import json
import random
from pathlib import Path
import socket
import ssl
import struct
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from pylibsrtp import Policy, Session

from custom_components.bticino_c100x import stun
from custom_components.bticino_c100x.sdp import parse_sdp
from custom_components.bticino_c100x.sip_message import SipMessage, StreamFramer

DUMMY_CONSTANTS: dict[str, Any] = {
    "API_BASE": "https://api.example.test",
    "API_SUBSCRIPTION_KEY": "dummy-subscription-key-123",
    "CERTIFICATE_TENANT_ID": "dummy-tenant-id",
    "CERTIFICATE_CLIENT_ID": "dummy-cert-client-id",
    "CERTIFICATE_CLIENT_SECRET": "dummy-cert-client-secret-456",
    "B2C_BASE": "https://b2c.example.test",
    "B2C_TENANT": "dummytenant.onmicrosoft.com",
    "B2C_POLICY": "B2C_1_dummy_signin",
    "B2C_CLIENT_ID": "dummy-b2c-client-id",
    "B2C_REDIRECT_URI": "dummyapp://auth",
    "B2C_SCOPE": "openid offline_access dummy.scope",
    "B2C_USER_AGENT": "DummyDoorEntry/1.0 (Android)",
    "SIP_SERVER": "localhost",
    "SIP_PORT": 5061,
}

EMAIL = "Visitor.Test@example.org"
PASSWORD = "pw-Sup3r-Secret!"
SIP_PASSWORD = "sip-pass-Zz9-secret"
USER_OID = "oid-11111111-2222"
GATEWAY_ID = "gw-abcdef0123"
PLANT_ID = "plant-9876543210"
LOCK_ID = "lock-module-aaa"
LOCK2_ID = "lock-module-bbb"
EU_ID = "eu-module-ccc"
TURN_KEY = "turn-key-id-dummy-777"
TURN_TOKEN = "turn-api-token-dummy-888"
REFRESH = "refresh-token-dummy-999"


def make_jwt(claims: dict[str, Any]) -> str:
    def enc(obj: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


ACCESS = make_jwt({"oid": USER_OID, "n": "a"})
ACCESS2 = make_jwt({"oid": USER_OID, "n": "b"})

SECRETS = [
    PASSWORD, SIP_PASSWORD, ACCESS, ACCESS2, REFRESH, TURN_TOKEN, TURN_KEY,
    DUMMY_CONSTANTS["API_SUBSCRIPTION_KEY"], DUMMY_CONSTANTS["CERTIFICATE_CLIENT_SECRET"],
]

SETTINGS_PAGE = (
    "<html><head><script>var SETTINGS = "
    + json.dumps(
        {
            "csrf": "csrf-token-xyz",
            "transId": "StateProperties=abc123",
            "hosts": {"tenant": "/dummytenant.onmicrosoft.com/B2C_1_dummy_signin",
                      "policy": "B2C_1_dummy_signin"},
            "api": "CombinedSigninAndSignup",
        }
    )
    + ";</script></head><body></body></html>"
)


# ------------------------------------------------------------------ PKI ----
@dataclass
class Pki:
    folder: Path
    ca_key: ec.EllipticCurvePrivateKey
    ca_cert: x509.Certificate

    @property
    def ca_pem(self) -> bytes:
        return self.ca_cert.public_bytes(serialization.Encoding.PEM)

    def issue(self, subject_cn: str, *, dns: str | None = None,
              public_key: Any = None, days: int = 365) -> tuple[x509.Certificate, Any]:
        key = None
        if public_key is None:
            key = ec.generate_private_key(ec.SECP256R1())
            public_key = key.public_key()
        now = datetime.now(UTC)
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_cn)]))
            .issuer_name(self.ca_cert.subject)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=days))
        )
        if dns:
            builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(dns)]),
                                            critical=False)
        return builder.sign(self.ca_key, hashes.SHA256()), key


def make_ca(folder: Path, name: str = "Test CA") -> Pki:
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=3650))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    folder.mkdir(parents=True, exist_ok=True)
    return Pki(folder, key, cert)


def pem(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.PEM)


def key_pem(key: Any) -> bytes:
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def client_bundle(pki: Pki, folder: Path, trust: Pki | None = None):
    """Write client cert/key plus the CA the client trusts; return CertPaths."""
    from custom_components.bticino_c100x.certificate import CertPaths

    folder.mkdir(parents=True, exist_ok=True)
    cert, key = pki.issue("client-1")
    paths = CertPaths(folder)
    paths.cert.write_bytes(pem(cert))
    paths.key.write_bytes(key_pem(key))
    paths.ca.write_bytes((trust or pki).ca_pem)
    return paths


# --------------------------------------------------------------- SIP peer --
def reply(req: SipMessage, status: int, reason: str = "OK", *,
          headers: list[tuple[str, str]] | None = None, body: bytes = b"",
          to_tag: str | None = "srvtag") -> bytes:
    to = req.get("to") or ""
    if to_tag and "tag=" not in to:
        to = f"{to};tag={to_tag}"
    hdrs = [("Via", v) for v in req.get_all("via")]
    hdrs += [("From", req.get("from") or ""), ("To", to), ("Call-ID", req.call_id),
             ("CSeq", req.get("cseq") or "")]
    hdrs += headers or []
    return SipMessage(f"SIP/2.0 {status} {reason}", hdrs, body).encode()


@dataclass
class Conn:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    inbox: asyncio.Queue = field(default_factory=asyncio.Queue)
    raw: bytearray = field(default_factory=bytearray)
    peer_cert: Any = None

    def send(self, data: bytes) -> None:
        self.writer.write(data)

    async def next(self, method: str | None = None, timeout: float = 5.0) -> SipMessage:
        while True:
            item = await asyncio.wait_for(self.inbox.get(), timeout)
            if isinstance(item, SipMessage) and (method is None or item.method == method
                                                 or (item.is_response and method == "RESPONSE")):
                return item


class FakeSipServer:
    """Loopback TLS SIP peer with mTLS; ``handler`` answers requests."""

    def __init__(self, pki: Pki, require_client_cert: bool = True) -> None:
        self.pki = pki
        self.conns: list[Conn] = []
        self.new_conn = asyncio.Event()
        self.handler = self.default_handler
        self.server: asyncio.base_events.Server | None = None
        self.port = 0
        self._tasks: set[asyncio.Task] = set()
        cert, key = pki.issue("localhost", dns="localhost")
        folder = pki.folder / "server"
        folder.mkdir(exist_ok=True)
        (folder / "s.pem").write_bytes(pem(cert))
        (folder / "s.key").write_bytes(key_pem(key))
        (folder / "ca.pem").write_bytes(pki.ca_pem)
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(folder / "s.pem", folder / "s.key")
        ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
        if require_client_cert:
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.load_verify_locations(folder / "ca.pem")
        self.ctx = ctx

    @staticmethod
    def default_handler(conn: Conn, msg: SipMessage) -> None:
        if msg.method in ("REGISTER", "MESSAGE"):
            conn.send(reply(msg, 200))

    async def start(self) -> None:
        self.server = await asyncio.start_server(self._accept, "127.0.0.1", 0, ssl=self.ctx)
        self.port = self.server.sockets[0].getsockname()[1]

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        conn = Conn(reader, writer, peer_cert=writer.get_extra_info("peercert"))
        self.conns.append(conn)
        self.new_conn.set()
        framer = StreamFramer()
        task = asyncio.current_task()
        if task:
            self._tasks.add(task)
        try:
            while True:
                data = await reader.read(65536)
                if not data:
                    break
                conn.raw += data
                for item in framer.feed(data):
                    await conn.inbox.put(item)
                    if isinstance(item, SipMessage) and not item.is_response:
                        self.handler(conn, item)
        except (ConnectionError, ssl.SSLError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    def drop_all(self) -> None:
        for conn in self.conns:
            conn.writer.close()

    async def stop(self) -> None:
        if self.server:
            self.server.close()
        self.drop_all()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.sleep(0.05)
        if self.server:
            await self.server.wait_closed()


# ------------------------------------------------------------------ STUN ---
class FakeStun(asyncio.DatagramProtocol):
    """Answers Binding Requests; ``mapping`` can override the reported address."""

    def __init__(self) -> None:
        self.transport: asyncio.DatagramTransport | None = None
        self.mapping: dict[int, tuple[str, int]] = {}
        self.ip_override: dict[int, str] = {}
        self.count = 0

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        if not stun.is_stun(data):
            return
        self.count += 1
        mapped = self.mapping.get(addr[1], addr)
        if addr[1] in self.ip_override:
            mapped = (self.ip_override[addr[1]], mapped[1])
        self.transport.sendto(stun.binding_success(data[8:20], mapped), addr)

    @property
    def address(self) -> tuple[str, int]:
        return self.transport.get_extra_info("sockname")[:2]


async def start_stun() -> FakeStun:
    loop = asyncio.get_running_loop()
    _, proto = await loop.create_datagram_endpoint(FakeStun, local_addr=("127.0.0.1", 0))
    return proto


# ------------------------------------------------------------- fake door ---
class _Rec(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.packets: list[tuple[float, bytes, tuple]] = []
        self.transport = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data, addr) -> None:
        self.packets.append((asyncio.get_running_loop().time(), data, addr))


def srtp(key: bytes, outbound: bool) -> Session:
    return Session(policy=Policy(
        key=key,
        ssrc_type=Policy.SSRC_ANY_OUTBOUND if outbound else Policy.SSRC_ANY_INBOUND,
        srtp_profile=Policy.SRTP_PROFILE_AES128_CM_SHA1_80))


def b64key(key: bytes) -> str:
    return base64.b64encode(key).decode()


class FakeDoor:
    """Plays the door's media side on loopback UDP for one offer."""

    def __init__(self) -> None:
        self.audio_key = bytes(range(30))
        self.video_key = bytes(range(100, 130))
        self.ep: dict[str, _Rec] = {}
        self.offer = None
        self._v_out = srtp(self.video_key, True)
        self._a_out = srtp(self.audio_key, True)
        self.vseq = 1
        self.aseq = 1

    async def open(self) -> None:
        loop = asyncio.get_running_loop()
        for kind in ("audio", "video"):
            for _ in range(50):
                base = random.randrange(30000, 60000, 2)
                try:
                    _, rtp = await loop.create_datagram_endpoint(
                        _Rec, local_addr=("127.0.0.1", base))
                except OSError:
                    continue
                try:
                    _, rtcp = await loop.create_datagram_endpoint(
                        _Rec, local_addr=("127.0.0.1", base + 1))
                except OSError:
                    rtp.transport.close()
                    continue
                self.ep[f"{kind}_rtp"], self.ep[f"{kind}_rtcp"] = rtp, rtcp
                break

    def port(self, name: str) -> int:
        return self.ep[name].transport.get_extra_info("sockname")[1]

    def answer(self, offer: str, *, audio: str = "speex", audio_port0: bool = False,
               video_dir: str = "sendonly") -> str:
        self.offer = parse_sdp(offer)
        apt = {"speex": "98", "pcmu": "0", "pcma": "8", "opus": "96"}[audio]
        amap = {"speex": "a=rtpmap:98 speex/8000\r\n", "pcmu": "", "pcma": "",
                "opus": "a=rtpmap:96 opus/48000/2\r\n"}[audio]
        aport = 0 if audio_port0 else self.port("audio_rtp")
        return (
            "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=door\r\nc=IN IP4 127.0.0.1\r\nt=0 0\r\n"
            f"m=audio {aport} RTP/SAVP {apt}\r\n{amap}a=sendrecv\r\n"
            f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{b64key(self.audio_key)}\r\n"
            f"m=video {self.port('video_rtp')} RTP/SAVP 96\r\n"
            "a=rtpmap:96 H264/90000\r\n"
            f"a={video_dir}\r\n"
            f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{b64key(self.video_key)}\r\n"
        )

    def our_port(self, kind: str) -> int:
        return next(m.port for m in self.offer.media if m.kind == kind)

    def send_video(self, payload: bytes = b"\x65\x88\x84\x00", marker: bool = True,
                   ts: int = 1000) -> None:
        hdr = struct.pack("!BBHII", 0x80, (0x80 if marker else 0) | 96, self.vseq, ts, 0x1234)
        self.vseq += 1
        pkt = self._v_out.protect(hdr + payload)
        self.ep["video_rtp"].transport.sendto(pkt, ("127.0.0.1", self.our_port("video")))

    def send_audio(self, payload: bytes, pt: int = 98) -> None:
        hdr = struct.pack("!BBHII", 0x80, pt, self.aseq, self.aseq * 160, 0x5678)
        self.aseq += 1
        pkt = self._a_out.protect(hdr + payload)
        self.ep["audio_rtp"].transport.sendto(pkt, ("127.0.0.1", self.our_port("audio")))

    def close(self) -> None:
        for proto in self.ep.values():
            proto.transport.close()


def free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
