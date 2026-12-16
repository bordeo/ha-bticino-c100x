"""E. SDP and media (spec 03), on loopback UDP."""

from __future__ import annotations

import asyncio
import base64
import math
import re
import socket
import struct

import pytest

from custom_components.bticino_c100x import audio_codec, media as media_mod, stun
from custom_components.bticino_c100x.media import DoorMedia, MediaSetupError, rtp_payload
from custom_components.bticino_c100x.sdp import PublicPorts, SdpError, build_offer, negotiate, parse_sdp, redact

from .helpers import FakeDoor, srtp, start_stun

EU = "eu-module-ccc"


async def _media(stun_srv, **kw) -> DoorMedia:
    return DoorMedia(EU, stun_server=stun_srv.address, bind_host="127.0.0.1", **kw)


@pytest.fixture
async def rig():
    stun_srv = await start_stun()
    door = FakeDoor()
    await door.open()
    made: list[DoorMedia] = []

    async def make(**kw) -> tuple[DoorMedia, str]:
        m = await _media(stun_srv, **kw)
        made.append(m)
        offer = await m.prepare()
        return m, offer

    yield stun_srv, door, make
    for m in made:
        await m.close()
    door.close()
    stun_srv.transport.close()


def test_e1_offer_layout() -> None:
    akey, vkey = bytes(range(30)), bytes(range(30, 60))
    offer = build_offer(EU, PublicPorts("203.0.113.5", 40000, 40001, 40002, 40003), akey, vkey)
    lines = offer.split("\r\n")
    assert lines[0] == "v=0" and f"a=DEVADDR:{EU}" in lines
    assert lines.index(f"a=DEVADDR:{EU}") < next(i for i, l in enumerate(lines) if l.startswith("m="))
    assert "m=audio 40000 RTP/SAVP 96 97 98 8 0 101 100" in lines
    for row in ("a=rtpmap:96 opus/48000/2", "a=fmtp:96 useinbandfec=1", "a=rtpmap:97 speex/16000",
                "a=rtpmap:98 speex/8000", "a=rtpmap:8 PCMA/8000", "a=rtpmap:0 PCMU/8000",
                "a=rtpmap:101 telephone-event/48000", "a=rtpmap:100 telephone-event/8000",
                "a=ptime:20", "a=sendrecv", "a=recvonly", "m=video 40002 RTP/SAVP 96",
                "a=rtpmap:96 H264/90000",
                "a=fmtp:96 packetization-mode=1;profile-level-id=42e01f"):
        assert row in lines, row
    keys = re.findall(r"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:(\S+)", offer)
    assert [base64.b64decode(k) for k in keys] == [akey, vkey]
    for banned in ("ice-", "rtcp-mux", "BUNDLE", "group:"):
        assert banned not in offer


async def test_e1_fresh_keys_per_call(rig) -> None:
    _, _, make = rig
    m1, o1 = await make()
    m2, o2 = await make()
    k1 = re.findall(r"inline:(\S+)", o1)
    k2 = re.findall(r"inline:(\S+)", o2)
    assert len(set(k1 + k2)) == 4 and all(len(base64.b64decode(k)) == 30 for k in k1)


async def test_e2_stun_ports_and_mismatch(rig) -> None:
    stun_srv, _, make = rig
    m, offer = await make()
    socks = m._socks  # local ports to compare with the fake STUN mapping
    sdp = parse_sdp(offer)
    audio, video = sdp.find("audio"), sdp.find("video")
    assert audio.port == socks["audio_rtp"].getsockname()[1]
    assert video.port == socks["video_rtp"].getsockname()[1]
    assert audio.port % 2 == 0 and video.port % 2 == 0
    assert f"a=rtcp:{audio.port + 1} IN IP4 127.0.0.1" in offer
    assert f"a=rtcp:{video.port + 1} IN IP4 127.0.0.1" in offer
    # remap one socket to a different public IP
    stun_srv.ip_override = {p: "198.51.100.7" for p in range(1, 65536, 2)}
    with pytest.raises(MediaSetupError) as err:
        await make()
    assert err.value.code == "stun_failed"


async def test_e2_stun_failure() -> None:
    dead = ("127.0.0.1", 9)
    m = DoorMedia(EU, stun_server=dead, bind_host="127.0.0.1")
    with pytest.raises(MediaSetupError) as err:
        await m.prepare()
    assert err.value.code == "stun_failed"
    await m.close()


ANSWER = ("v=0\r\nc=IN IP4 10.0.0.2\r\nt=0 0\r\nm=audio {aport} RTP/SAVP {apts}\r\n{amap}"
          "a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:" + base64.b64encode(bytes(30)).decode() +
          "|2^31|1:1\r\nm=video 5002 {vproto} 96\r\n{vmap}a={vdir}\r\n"
          "a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:" + base64.b64encode(bytes(range(30))).decode() + "\r\n")


def _answer(aport=5000, apts="98", amap="a=rtpmap:98 speex/8000\r\n", vproto="RTP/SAVP",
            vmap="a=rtpmap:96 H264/90000\r\n", vdir="sendonly") -> str:
    return ANSWER.format(aport=aport, apts=apts, amap=amap, vproto=vproto, vmap=vmap, vdir=vdir)


def test_e3_video_only_and_speex() -> None:
    neg = negotiate(_answer(aport=0))
    assert neg.audio_codec is None and neg.video_port == 5002
    neg = negotiate(_answer())
    assert (neg.audio_codec.name, neg.audio_codec.payload_type, neg.audio_codec.clock_rate) == ("speex", 98, 8000)


@pytest.mark.parametrize(("kwargs", "code"), [
    ({"apts": "18", "amap": "a=rtpmap:18 G729/8000\r\n"}, "unsupported_audio_codec"),
    ({"vdir": "recvonly"}, "sdp_invalid"),
    ({"vmap": "a=rtpmap:96 VP8/90000\r\n"}, "sdp_invalid"),
    ({"vproto": "RTP/AVP"}, "sdp_invalid"),
])
def test_e4_rejections(kwargs, code) -> None:
    with pytest.raises(SdpError) as err:
        negotiate(_answer(**kwargs))
    assert err.value.code == code


def test_e5_static_payloads() -> None:
    assert negotiate(_answer(apts="0", amap="")).audio_codec.name == "PCMU"
    assert negotiate(_answer(apts="8 0", amap="")).audio_codec.name == "PCMA"


def test_e6_redaction() -> None:
    text = _answer() + "a=crypto:2 AES_CM_128_HMAC_SHA1_32 inline:QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0NTY3|2^20\r\n"
    out = redact(text)
    assert out.count("inline:<redacted>") == 3
    assert "|2^31|1:1" in out
    assert not re.search(r"inline:(?!<redacted>)", out)


async def test_e7_stun_codec_and_responder(rig) -> None:
    packet, txid = stun.binding_request()
    assert len(packet) == 20 and struct.unpack_from("!I", packet, 4)[0] == 0x2112A442
    assert stun.parse_mapped_address(stun.binding_success(txid, ("192.0.2.33", 40123)), txid) == ("192.0.2.33", 40123)
    _, door, make = rig
    m, offer = await make()
    await m.start(negotiate(door.answer(offer)))
    loop = asyncio.get_running_loop()
    req, tid = stun.binding_request()
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    probe.setblocking(False)
    try:
        await loop.sock_sendto(probe, req, ("127.0.0.1", door.our_port("video")))
        data, _ = await asyncio.wait_for(loop.sock_recvfrom(probe, 2048), 2)
        assert data[8:20] == tid
        assert stun.parse_mapped_address(data, tid) == probe.getsockname()
    finally:
        probe.close()
    await asyncio.sleep(0.05)
    assert m.srtp_failures == 0 and m.video_packets == 0  # STUN never reached SRTP


async def test_e8_primers(rig) -> None:
    assert DoorMedia(EU).primer_fast == 1.5 and DoorMedia(EU).primer_slow == 20.0
    _, door, make = rig
    m, offer = await make(primer_fast=0.1, primer_slow=0.6)
    await m.start(negotiate(door.answer(offer)))
    await asyncio.sleep(0.35)
    for name in ("audio_rtp", "audio_rtcp", "video_rtp", "video_rtcp"):
        stuns = [p for p in door.ep[name].packets if stun.is_stun(p[1])]
        assert len(stuns) >= 3, name
    times = m.primers_sent[:]
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert all(0.08 <= g <= 0.2 for g in gaps)
    door.send_video()
    await asyncio.sleep(0.2)
    n = len(m.primers_sent)
    await asyncio.sleep(0.45)
    assert len(m.primers_sent) <= n + 1
    await asyncio.sleep(0.3)
    assert len(m.primers_sent) >= n + 1


async def _speex_rig(make, door, **kw):
    m, offer = await make(**kw)
    await m.start(negotiate(door.answer(offer)))
    return m


def _rtp_packets(door, ourkey):
    sess = srtp(ourkey, outbound=False)
    out = []
    for t, data, _ in door.ep["audio_rtp"].packets:
        if stun.is_stun(data):
            continue
        out.append((t, rtp_payload(sess.unprotect(data))))
    return out


async def test_e9_silence_keepalive(rig) -> None:
    _, door, make = rig
    m = await _speex_rig(make, door)
    door.ep["audio_rtp"].packets.clear()
    await asyncio.sleep(1.0)
    pkts = _rtp_packets(door, m.audio_key)
    assert 40 <= len(pkts) <= 55
    seqs = [p[1][2] for p in pkts]
    tss = [p[1][3] for p in pkts]
    assert all((b - a) & 0xFFFF == 1 for a, b in zip(seqs, seqs[1:]))
    assert all((b - a) & 0xFFFFFFFF == 160 for a, b in zip(tss, tss[1:]))
    assert {p[1][0] for p in pkts} == {98}
    assert {p[1][4] for p in pkts} == {audio_codec.SPEEX_8000_SILENCE_FRAME}


def _tone(n=160, amp=12000) -> bytes:
    return b"".join(struct.pack("<h", int(amp * math.sin(i / 3))) for i in range(n))


async def test_e10_mic_replaces_silence_without_gaps(rig) -> None:
    _, door, make = rig
    m = await _speex_rig(make, door)
    assert m.talkback_kind == "native" and m.talkback_available
    m.set_mic(True)
    door.ep["audio_rtp"].packets.clear()
    for _ in range(25):
        m.push_mic_pcm(_tone())
        await asyncio.sleep(0.02)
    await asyncio.sleep(0.05)
    pkts = _rtp_packets(door, m.audio_key)
    voiced = [p for p in pkts if p[1][4] != audio_codec.SPEEX_8000_SILENCE_FRAME]
    assert len(voiced) >= 15
    times = [p[0] for p in pkts]
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert max(gaps) <= 0.045
    assert not any(times[i + 2] - times[i] < 0.005 for i in range(len(times) - 2))


async def test_e10_no_encoder_keeps_silence(rig, monkeypatch) -> None:
    _, door, make = rig

    async def no_encoder(codec, path):
        return "none", None

    monkeypatch.setattr(media_mod, "make_uplink_encoder", no_encoder)
    m = await _speex_rig(make, door)
    assert not m.talkback_available
    m.set_mic(True)
    door.ep["audio_rtp"].packets.clear()
    for _ in range(10):
        m.push_mic_pcm(_tone())
        await asyncio.sleep(0.02)
    pkts = _rtp_packets(door, m.audio_key)
    assert pkts and {p[1][4] for p in pkts} == {audio_codec.SPEEX_8000_SILENCE_FRAME}


async def test_e11_downlink_gain_and_clipping(rig) -> None:
    _, door, make = rig
    m = await _speex_rig(make, door, gain_db=24)
    buf = m.audio_out.subscribe()
    enc = audio_codec.SpeexNativeEncoder(sample_rate=8000)
    try:
        for _ in range(10):
            door.send_audio(enc.encode(_tone(amp=20000)))
            await asyncio.sleep(0.02)
    finally:
        enc.close()
    await asyncio.sleep(0.1)
    pcm = b"".join(buf)
    assert len(pcm) >= 1920 * 5
    samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
    assert max(samples) == 32767 and min(samples) == -32768
    # no wrap-around: a clipped run never jumps from max straight to a negative value
    assert not any(a == 32767 and b < -1000 for a, b in zip(samples, samples[1:]))


async def test_e12_video_srtp_reaches_viewer_path(rig) -> None:
    _, door, make = rig
    m = await _speex_rig(make, door)
    q = m.video_hub.subscribe(replay=False)
    door.send_video(b"\x67\x42\xe0\x1f", marker=False, ts=9000)  # SPS
    door.send_video(b"\x68\xce\x06\xe2", marker=False, ts=9000)  # PPS
    door.send_video(b"\x65\x88\x84\x00\x10", marker=True, ts=9000)  # IDR
    au = await asyncio.wait_for(q.get(), 2)
    assert au.keyframe and au.timestamp == 9000
    assert au.data.count(b"\x00\x00\x00\x01") == 3
    assert m.video_packets == 3 and m.first_video_at is not None
