"""D. SIP over TLS (spec 02), against a loopback TLS peer with a test CA."""

from __future__ import annotations

import asyncio
import hashlib
import json

import pytest

from custom_components.bticino_c100x.api import SipAccount
from custom_components.bticino_c100x.sip import (
    SipCallbacks,
    SipClient,
    SipError,
    SipTimings,
)
from custom_components.bticino_c100x.sip_message import SipMessage, StreamFramer, parse_auth_params

from .helpers import SIP_PASSWORD, Conn, FakeSipServer, client_bundle, make_ca, reply

DOMAIN = "gw-abc.bs.iotleg.com"
ACCOUNT = SipAccount("1234567890123456789012", "oid_1234", DOMAIN, SIP_PASSWORD)
SDP = "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=x\r\nt=0 0\r\nm=audio 4000 RTP/SAVP 98\r\n"


class Env:
    def __init__(self, tmp_path) -> None:
        self.pki = make_ca(tmp_path / "pki")
        self.server = FakeSipServer(self.pki)
        self.tmp = tmp_path
        self.clients: list[SipClient] = []
        self.sleeps: list[float] = []
        self.rings: list[str] = []
        self.byes: list[str] = []

    async def fake_sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        await asyncio.sleep(0.01)

    def client(self, *, trust=None, fake_sleep=False, **timing) -> SipClient:
        paths = client_bundle(self.pki, self.tmp / f"c{len(self.clients)}", trust=trust)
        cli = SipClient(
            ACCOUNT, paths,
            callbacks=SipCallbacks(on_ring=self.rings.append, on_remote_bye=self.byes.append),
            timings=SipTimings(**timing), host="localhost", port=self.server.port,
            sleep=self.fake_sleep if fake_sleep else asyncio.sleep,
        )
        self.clients.append(cli)
        return cli

    async def started(self, **kw) -> tuple[SipClient, Conn]:
        cli = self.client(**kw)
        cli.start()
        assert await cli.wait_registered(5)
        return cli, self.server.conns[-1]


@pytest.fixture
async def env(tmp_path):
    e = Env(tmp_path)
    await e.server.start()
    yield e
    for cli in e.clients:
        await cli.stop()
    await e.server.stop()


def md5(text: str) -> str:
    return hashlib.md5(text.encode()).hexdigest()


def rfc2617(auth_value: str, method: str, password: str) -> str:
    p = parse_auth_params(auth_value)
    ha1 = md5(f"{p['username']}:{p['realm']}:{password}")
    ha2 = md5(f"{method}:{p['uri']}")
    return md5(f"{ha1}:{p['nonce']}:{p['nc']}:{p['cnonce']}:{p['qop']}:{ha2}")


def door_request(method: str, *, frm: str = f"<sip:c100x@{DOMAIN}>;tag=d1",
                 call_id: str = "ring-1", body: bytes = b"") -> bytes:
    return SipMessage(f"{method} sip:oid_1234@127.0.0.1:5060;transport=tls SIP/2.0", [
        ("Via", "SIP/2.0/TLS 10.0.0.1:5061;branch=z9hG4bKdoor1"),
        ("From", frm), ("To", f"<sip:oid_1234@{DOMAIN}>"), ("Call-ID", call_id),
        ("CSeq", f"1 {method}"), ("Max-Forwards", "70")], body).encode()


async def test_d1_mtls_and_untrusted_server(env) -> None:
    cli, conn = await env.started()
    assert conn.peer_cert and conn.peer_cert["subject"][0][0][1] == "client-1"
    other = make_ca(env.tmp / "other", "Other CA")
    bad = env.client(trust=other, fake_sleep=True)
    before = len(env.server.conns)
    bad.start()
    assert not await bad.wait_registered(1.0)
    assert len(env.server.conns) == before  # handshake never completed on the server
    assert not bad.registered


async def test_d2_register_format(env) -> None:
    _, conn = await env.started()
    reg = await conn.next("REGISTER")
    assert reg.start_line == f"REGISTER sip:{DOMAIN} SIP/2.0"
    assert reg.get("contact").endswith(";expires=600")
    assert "transport=tls" in reg.get("contact")
    assert reg.get("expires") == "600" and reg.get("content-length") == "0"
    assert reg.get("via").startswith("SIP/2.0/TLS 127.0.0.1:5060;branch=z9hG4bK")
    assert reg.get("via").endswith(";rport")
    assert reg.get("user-agent").startswith("ha-bticino-c100x/") and reg.get("date")
    assert reg.get("max-forwards") == "70"


async def test_d3_digest_401(env) -> None:
    seen: list[SipMessage] = []

    def handler(conn, msg):
        if msg.method == "REGISTER":
            seen.append(msg)
            if msg.get("authorization"):
                conn.send(reply(msg, 200))
            else:
                conn.send(reply(msg, 401, "Unauthorized", to_tag=None, headers=[(
                    "WWW-Authenticate",
                    'Digest realm="legrand", nonce="abc123", qop="auth,auth-int", opaque="op-9", algorithm=MD5')]))

    env.server.handler = handler
    await env.started()
    first, second = seen[0], seen[1]
    assert second.call_id == first.call_id
    assert second.get("from") == first.get("from")
    assert second.cseq[0] == first.cseq[0] + 1
    assert second.get("via") != first.get("via")
    auth = second.get("authorization")
    params = parse_auth_params(auth)
    assert params["response"] == rfc2617(auth, "REGISTER", SIP_PASSWORD)
    assert params["opaque"] == "op-9" and params["qop"] == "auth" and len(params["nc"]) == 8
    assert params["algorithm"] == "MD5" and params["uri"] == f"sip:{DOMAIN}"


async def test_d3_second_401_fails(env) -> None:
    count = {"n": 0}

    def handler(conn, msg):
        if msg.method == "REGISTER":
            count["n"] += 1
            conn.send(reply(msg, 401, headers=[("WWW-Authenticate", 'Digest realm="r", nonce="n"')]))

    env.server.handler = handler
    cli = env.client(fake_sleep=True)
    cli.start()
    assert not await cli.wait_registered(0.5)
    assert count["n"] >= 2 and count["n"] % 2 == 0  # exactly one answer per attempt


async def test_d4_proxy_auth(env) -> None:
    seen = []

    def handler(conn, msg):
        if msg.method == "REGISTER":
            seen.append(msg)
            if msg.get("proxy-authorization"):
                conn.send(reply(msg, 200))
            else:
                conn.send(reply(msg, 407, headers=[("Proxy-Authenticate", 'Digest realm="p", nonce="n2", qop="auth"')]))

    env.server.handler = handler
    await env.started()
    assert seen[1].get("proxy-authorization") and not seen[1].get("authorization")


async def test_d5_refresh_keeps_dialog_identity(env) -> None:
    assert SipTimings().register_interval == 180 and SipTimings().register_timeout == 15
    _, conn = await env.started(register_interval=0.3)
    first = await conn.next("REGISTER")
    second = await conn.next("REGISTER", timeout=3)
    assert second.call_id == first.call_id
    assert second.get("from") == first.get("from")
    assert second.cseq[0] == first.cseq[0] + 1


@pytest.mark.parametrize("mode", ["silent", "500"])
async def test_d6_refresh_failure_reconnects_with_backoff(env, mode) -> None:
    assert SipTimings().backoff == (1.0, 2.0, 5.0, 30.0)
    calls = {"n": 0}

    def handler(conn, msg):
        if msg.method != "REGISTER":
            return
        calls["n"] += 1
        if calls["n"] == 1:
            conn.send(reply(msg, 200))
        elif mode == "500":
            conn.send(reply(msg, 500, "Server Error"))

    env.server.handler = handler
    cli = env.client(register_interval=0.2, register_timeout=0.3, fake_sleep=True)
    cli.start()
    assert await cli.wait_registered(3)
    env.server.new_conn.clear()
    await asyncio.wait_for(env.server.new_conn.wait(), 5)  # new TCP connection observed
    for _ in range(300):
        if len(env.sleeps) >= 5:
            break
        await asyncio.sleep(0.02)
    assert env.sleeps[:5] == [1.0, 2.0, 5.0, 30.0, 30.0]


async def test_d7_keepalive_without_pong(env) -> None:
    assert SipTimings().keepalive_interval == 30
    _, conn = await env.started(keepalive_interval=0.15)
    pings = 0
    for _ in range(3):
        item = await asyncio.wait_for(conn.inbox.get(), 2)
        while item != StreamFramer.PING:
            item = await asyncio.wait_for(conn.inbox.get(), 2)
        pings += 1
    assert pings == 3
    assert len(env.server.conns) == 1 and env.clients[0].registered


async def test_d8_crlf_ping_pong_and_framing(env) -> None:
    def handler(conn, msg):
        if msg.method == "REGISTER":
            conn.send(b"\r\n" + reply(msg, 200))  # pong right before the 200

    env.server.handler = handler
    cli, conn = await env.started()
    assert cli.registered
    size = len(conn.raw)
    conn.send(b"\r\n\r\n")
    for _ in range(100):
        if len(conn.raw) > size:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    assert bytes(conn.raw[size:]) == b"\r\n"


def test_d9_compact_headers() -> None:
    framer = StreamFramer()
    raw = (b"SIP/2.0 200 OK\r\nv: SIP/2.0/TLS a;branch=z9hG4bK1\r\nf: <sip:a@b>;tag=1\r\n"
           b"t: <sip:c@d>;tag=2\r\ni: cid-1\r\nCSeq: 1 INVITE\r\nm: <sip:door@10.0.0.9>\r\n"
           b"c: application/sdp\r\nRecord-Route: <sip:p1;lr>\r\nRecord-Route: <sip:p2;lr>\r\n"
           b"l: 3\r\n\r\nabc")
    items = framer.feed(raw[:40]) + framer.feed(raw[40:])
    (msg,) = items
    assert msg.call_id == "cid-1" and msg.body == b"abc"
    assert msg.get("from") == "<sip:a@b>;tag=1" and msg.get("to").endswith("tag=2")
    assert msg.get("via").startswith("SIP/2.0/TLS") and msg.get("contact") == "<sip:door@10.0.0.9>"
    assert msg.get("content-type") == "application/sdp"
    assert msg.get_all("record-route") == ["<sip:p1;lr>", "<sip:p2;lr>"]


def _invite_handler(answer_status=200, sdp=True, to_tag="door-tag", seen=None):
    def handler(conn, msg):
        if seen is not None:
            seen.append(msg)
        if msg.method == "REGISTER":
            conn.send(reply(msg, 200))
        elif msg.method == "INVITE":
            if answer_status != 200:
                conn.send(reply(msg, answer_status, "Busy Here"))
                return
            hdrs = [("m", "<sip:c100x@10.1.1.1:5061;transport=tls>"),
                    ("Record-Route", "<sip:proxy1.test;lr>"),
                    ("Record-Route", "<sip:proxy2.test;lr>")]
            if sdp:
                hdrs.append(("c", "application/sdp"))
            conn.send(reply(msg, 200, headers=hdrs, body=b"v=0\r\n" if sdp else b"",
                            to_tag=to_tag))
        elif msg.method == "BYE":
            conn.send(reply(msg, 200))
    return handler


async def test_d9_d10_invite_ack_and_bye(env) -> None:
    seen: list[SipMessage] = []
    env.server.handler = _invite_handler(seen=seen)
    cli, conn = await env.started()
    answer = await cli.invite(SDP)
    assert answer == "v=0\r\n"
    invite = next(m for m in seen if m.method == "INVITE")
    assert invite.start_line == f"INVITE sip:c100x@{DOMAIN} SIP/2.0"
    assert invite.get("accept") == "application/sdp" and invite.body == SDP.encode()
    assert invite.get("content-type") == "application/sdp"
    assert invite.get("route") == "<sip:localhost;transport=tls;lr>"
    ack = await conn.next("ACK")
    assert ack.start_line == "ACK sip:c100x@10.1.1.1:5061;transport=tls SIP/2.0"
    assert ack.get_all("route") == ["<sip:proxy2.test;lr>", "<sip:proxy1.test;lr>"]
    assert ack.cseq == (invite.cseq[0], "ACK") and ack.get("to").endswith("tag=door-tag")
    await cli.bye()
    bye = await conn.next("BYE")
    assert bye.cseq == (invite.cseq[0] + 1, "BYE")
    assert bye.start_line.startswith("BYE sip:c100x@10.1.1.1")
    assert cli.dialog is None


async def test_d11_486_and_401_on_invite(env) -> None:
    env.server.handler = _invite_handler(answer_status=486)
    cli, conn = await env.started()
    with pytest.raises(SipError) as err:
        await cli.invite(SDP)
    assert err.value.status == 486
    invite = await conn.next("INVITE")
    ack = await conn.next("ACK")
    assert ack.call_id == invite.call_id and ack.get("via") == invite.get("via")
    assert ack.cseq == (invite.cseq[0], "ACK") and "tag=srvtag" in ack.get("to")

    def challenge(conn, msg):
        if msg.method == "INVITE" and not msg.get("authorization"):
            conn.send(reply(msg, 401, headers=[("WWW-Authenticate", 'Digest realm="r", nonce="n"')]))
        else:
            _invite_handler()(conn, msg)

    env.server.handler = challenge
    await cli.invite(SDP)
    first = await conn.next("INVITE")
    ack = await conn.next("ACK")
    second = await conn.next("INVITE")
    assert ack.cseq == (first.cseq[0], "ACK")
    assert second.get("authorization") and second.cseq[0] == first.cseq[0] + 1


@pytest.mark.parametrize(("sdp", "tag"), [(False, "t"), (True, None)])
async def test_d12_invalid_2xx(env, sdp, tag) -> None:
    env.server.handler = _invite_handler(sdp=sdp, to_tag=tag)
    cli, _ = await env.started()
    with pytest.raises(SipError):
        await cli.invite(SDP)
    assert cli.dialog is None


async def test_d12_bye_timeout_does_not_raise(env) -> None:
    handler = _invite_handler()

    def no_bye(conn, msg):
        if msg.method != "BYE":
            handler(conn, msg)

    env.server.handler = no_bye
    cli, _ = await env.started(bye_timeout=0.2)
    await cli.invite(SDP)
    await cli.bye()  # must not raise
    assert cli.dialog is None


async def test_d13_ring_180_then_486(env) -> None:
    cli, conn = await env.started()
    loop = asyncio.get_running_loop()
    conn.send(door_request("INVITE"))
    start = loop.time()
    first = await conn.next("RESPONSE")
    assert first.status == 180 and loop.time() - start < 0.5
    second = await conn.next("RESPONSE", timeout=4)
    assert second.status == 486 and 1.8 <= loop.time() - start <= 3.0
    assert first.get("to") == second.get("to") and "tag=" in first.get("to")
    assert env.rings == ["ring-1"]
    conn.send(door_request("INVITE", frm="<sip:someone@else.test>;tag=x", call_id="other"))
    resp = await conn.next("RESPONSE")
    assert resp.status == 486 and resp.call_id == "other"
    await asyncio.sleep(0.1)
    assert env.rings == ["ring-1"]


async def test_d14_other_requests(env) -> None:
    env.server.handler = _invite_handler()
    cli, conn = await env.started()
    for method in ("OPTIONS", "CANCEL", "MESSAGE"):
        conn.send(door_request(method, call_id=f"c-{method}"))
        resp = await conn.next("RESPONSE")
        assert resp.status == 200 and resp.call_id == f"c-{method}"
        assert resp.get("content-length") == "0"
    conn.send(door_request("SUBSCRIBE", call_id="c-sub"))
    assert (await conn.next("RESPONSE")).status == 486
    await cli.invite(SDP)
    call_id = cli.dialog.call_id
    conn.send(door_request("BYE", call_id=call_id))
    resp = await conn.next("RESPONSE")
    assert resp.status == 200
    assert env.byes == [call_id] and cli.dialog is None


async def test_d15_release_body_and_errors(env) -> None:
    seen = []

    def handler(conn, msg):
        seen.append(msg)
        if msg.method == "REGISTER":
            conn.send(reply(msg, 200))
        elif msg.method == "MESSAGE":
            conn.send(reply(msg, 200 if len([m for m in seen if m.method == "MESSAGE"]) == 1 else 403))

    env.server.handler = handler
    cli, _ = await env.started()
    await cli.open_door("lock-42")
    msg = next(m for m in seen if m.method == "MESSAGE")
    assert msg.start_line == f"MESSAGE sip:c100x@{DOMAIN} SIP/2.0"
    assert msg.get("content-type") == "text/plain"
    assert b" " not in msg.body
    body = json.loads(msg.body)
    rid = body.pop("id")
    assert rid.isdigit() and int(rid) < 2**31
    assert body == {"jsonrpc": "2.0", "method": "lock.setStatus", "params": [
        {"status": "open", "receiver": {"plant": {"coal": {"id": "lock-42"}}}}]}
    with pytest.raises(SipError) as err:
        await cli.open_door("lock-42")
    assert err.value.status == 403


async def test_d16_release_retry_once_after_reconnect(env) -> None:
    messages = []

    def handler(conn, msg):
        if msg.method == "REGISTER":
            conn.send(reply(msg, 200))
        elif msg.method == "MESSAGE":
            messages.append(msg)
            if len(messages) == 1:
                conn.writer.close()  # link drops while the release is in flight
            else:
                conn.send(reply(msg, 200))

    env.server.handler = handler
    cli, _ = await env.started(fake_sleep=True)
    await cli.open_door("lock-1")
    assert len(messages) == 2 and len(env.server.conns) == 2


async def test_d16_no_reregistration_no_retry(env) -> None:
    messages = []

    def handler(conn, msg):
        if msg.method == "REGISTER":
            conn.send(reply(msg, 200))
        elif msg.method == "MESSAGE":
            messages.append(msg)
            env.server.server.close()  # refuse new connections
            conn.writer.close()

    env.server.handler = handler
    assert SipTimings().release_reregister_wait == 60
    cli, _ = await env.started(fake_sleep=True, release_reregister_wait=0.5)
    with pytest.raises(SipError):
        await cli.open_door("lock-1")
    assert len(messages) == 1


async def test_d17_release_not_blocked_by_slow_refresh(env) -> None:
    order: list[str] = []
    regs = {"n": 0}

    def handler(conn, msg):
        if msg.method == "REGISTER":
            regs["n"] += 1
            if regs["n"] == 1:
                conn.send(reply(msg, 200))
            else:
                order.append("refresh-received")
                asyncio.get_running_loop().call_later(1.0, lambda: (order.append("refresh-answered"),
                                                                     conn.send(reply(msg, 200))))
        elif msg.method == "MESSAGE":
            order.append("release-received")
            conn.send(reply(msg, 200))

    env.server.handler = handler
    cli, _ = await env.started(register_interval=0.2)
    while "refresh-received" not in order:
        await asyncio.sleep(0.02)
    await cli.open_door("lock-1")
    order.append("release-done")
    assert order.index("release-done") < order.index("refresh-answered") if "refresh-answered" in order else True
    assert order[:3] == ["refresh-received", "release-received", "release-done"]
