"""G. WebRTC viewers, microphone uplink and ICE/TURN (spec 04)."""

from __future__ import annotations

import asyncio
import re

from aiortc import RTCConfiguration, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import AudioStreamTrack
from aioresponses import aioresponses
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bticino_c100x import turn, webrtc
from custom_components.bticino_c100x.media import DoorMedia
from custom_components.bticino_c100x.session import MonitoringSession
from custom_components.bticino_c100x.webrtc_config import aiortc_configuration

from .helpers import TURN_KEY, TURN_TOKEN, FakeDoor, start_stun
from .test_f_session import EU, FakeSip

CF_URL = re.compile(r"^https://rtc\.live\.cloudflare\.com/v1/turn/keys/.+/credentials/generate-ice-servers$")


@pytest.fixture(autouse=True)
def no_internet_ice(monkeypatch):
    monkeypatch.setattr(webrtc, "aiortc_configuration", lambda servers: RTCConfiguration(iceServers=[]))


async def _client_offer(*, video=True, audio_recv=True, mic=False):
    pc = RTCPeerConnection(RTCConfiguration(iceServers=[]))
    if video:
        pc.addTransceiver("video", direction="recvonly")
    if audio_recv:
        pc.addTransceiver("audio", direction="recvonly")
    if mic:
        pc.addTrack(AudioStreamTrack())
    await pc.setLocalDescription(await pc.createOffer())
    return pc, pc.localDescription.sdp


@pytest.fixture
async def viewer_rig():
    stun_srv = await start_stun()
    door = FakeDoor()
    await door.open()
    sip = FakeSip(door)

    def factory(eu, **cb):
        return DoorMedia(eu, stun_server=stun_srv.address, bind_host="127.0.0.1", **cb)

    session = MonitoringSession(sip=lambda: sip, visible_eus=lambda: [EU], media_factory=factory,
                                idle_timeout=5)
    viewers = webrtc.ViewerPeers(session, lambda: [], resync_after=0.2)

    async def feed():
        while True:
            if session.media is not None and session.media.negotiated is not None:
                door.send_video()
            await asyncio.sleep(0.05)

    feeder = asyncio.create_task(feed())
    yield session, viewers, sip
    feeder.cancel()
    await viewers.close_all()
    await session.async_close()
    door.close()
    stun_srv.transport.close()


async def test_g1_offer_starts_session_and_answers(viewer_rig) -> None:
    session, viewers, sip = viewer_rig
    client, offer = await _client_offer()
    answers: list[str] = []
    await viewers.handle_offer(EU, offer, "sess-1", answers.append)
    assert len(sip.invites) == 1 and session.state == "streaming" and session.viewers == 1
    (answer,) = answers
    video = answer[answer.index("m=video"):]
    audio = answer[answer.index("m=audio"):]
    assert "H264/90000" in video and "a=sendonly" in video.split("m=", 2)[1]
    assert "a=sendonly" in audio.split("m=", 2)[1]
    await client.setRemoteDescription(RTCSessionDescription(answer, "answer"))
    await client.close()


async def test_g2_reused_session_id(viewer_rig) -> None:
    session, viewers, _ = viewer_rig
    c1, o1 = await _client_offer()
    await viewers.handle_offer(EU, o1, "same-id", lambda sdp: None)
    old = viewers.peers["same-id"]
    c2, o2 = await _client_offer()
    await viewers.handle_offer(EU, o2, "same-id", lambda sdp: None)
    new = viewers.peers["same-id"]
    assert new is not old and old.closed
    await viewers._close_peer(old)  # late close event of the old peer
    assert viewers.peers["same-id"] is new and not new.closed
    assert session.viewers == 1
    await c1.close()
    await c2.close()


class StubSession:
    def __init__(self) -> None:
        self.state = "streaming"
        self.events: list[str] = []
        self.uplink_rate = 8000
        self.pcm = 0

    async def set_mic(self, enabled: bool) -> None:
        self.events.append(f"mic:{'on' if enabled else 'off'}")

    def push_mic_pcm(self, pcm: bytes) -> None:
        self.pcm += len(pcm)


@pytest.fixture
def created_pcs(monkeypatch):
    made: list[RTCPeerConnection] = []

    class Spy(RTCPeerConnection):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            made.append(self)

    monkeypatch.setattr(webrtc, "RTCPeerConnection", Spy)
    return made


async def test_g3_g5_microphone_ownership(created_pcs) -> None:
    stub = StubSession()
    mic = webrtc.MicUplink(stub, lambda: [])
    ca, oa = await _client_offer(video=False, audio_recv=False, mic=True)
    answer = await mic.negotiate("owner-a", oa)
    assert "m=audio" in answer and mic.owner == "owner-a" and stub.events == ["mic:on"]
    cb, ob = await _client_offer(video=False, audio_recv=False, mic=True)
    with pytest.raises(webrtc.WebRtcError) as err:
        await mic.negotiate("owner-b", ob)
    assert err.value.code == "microphone_in_use"
    ca2, oa2 = await _client_offer(video=False, audio_recv=False, mic=True)
    await mic.negotiate("owner-a", oa2)
    first_pc = created_pcs[0]
    assert first_pc.signalingState == "closed" and mic.pc is created_pcs[-1]
    # G5
    with pytest.raises(webrtc.WebRtcError) as err:
        await mic.set("owner-b", False)
    assert err.value.code == "not_owner"
    with pytest.raises(webrtc.WebRtcError) as err:
        await mic.set("owner-a", True)
    assert err.value.code == "negotiate_first"
    pc = mic.pc
    real_close = pc.close

    async def traced_close():
        stub.events.append("pc:close")
        await real_close()

    pc.close = traced_close
    await mic.set("owner-a", False)
    assert stub.events[-2:] == ["mic:off", "pc:close"] and mic.owner is None
    for c in (ca, cb, ca2):
        await c.close()


async def test_g4_no_audio_track(created_pcs) -> None:
    mic = webrtc.MicUplink(StubSession(), lambda: [], track_timeout=0.3)
    assert webrtc.MicUplink(StubSession(), lambda: []).track_timeout == 10
    client, offer = await _client_offer(video=True, audio_recv=False)
    with pytest.raises(webrtc.WebRtcError) as err:
        await mic.negotiate("owner-a", offer)
    assert err.value.code == "no_audio_track"
    assert created_pcs[-1].signalingState == "closed" and mic.owner is None
    await client.close()


def test_g6_ice_configuration() -> None:
    relays = [{"urls": ["turn:turn.example:3478?transport=udp"], "username": "u", "credential": "c"}]
    with_turn = aiortc_configuration(relays)
    urls = [u for s in with_turn.iceServers for u in ([s.urls] if isinstance(s.urls, str) else s.urls)]
    assert urls == ["turn:turn.example:3478?transport=udp"]
    assert not any(u.startswith("stun:") for u in urls)
    assert with_turn.iceTransportPolicy.value == "all"
    plain = aiortc_configuration([])
    assert [s.urls for s in plain.iceServers] == ["stun:stun.linphone.org:3478"]
    assert plain.iceTransportPolicy.value == "all"


async def test_g7_turn_precedence_and_token_hygiene(hass) -> None:
    """Log leaks are caught by the autouse secret guard (I1)."""
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "web_rtc", {})
    yaml_conf = {turn.CONF_TURN_KEY_ID: "yaml-key", turn.CONF_TURN_API_TOKEN: "yaml-token"}
    file_path = hass.config.path(turn.TURN_FILE_NAME)

    def write_file(text: str) -> None:
        with open(file_path, "w", encoding="utf-8") as handle:
            handle.write(text)

    await hass.async_add_executor_job(
        write_file, "cloudflare_turn_key_id: file-key\ncloudflare_turn_api_token: file-token\n")
    assert await turn._async_resolve_turn_credentials(hass, {}) == ("file-key", "file-token")
    assert await turn._async_resolve_turn_credentials(hass, yaml_conf) == ("yaml-key", "yaml-token")
    entry = MockConfigEntry(domain="bticino_c100x", options={
        turn.CONF_TURN_KEY_ID: TURN_KEY, turn.CONF_TURN_API_TOKEN: TURN_TOKEN})
    entry.add_to_hass(hass)
    assert await turn._async_resolve_turn_credentials(hass, yaml_conf) == (TURN_KEY, TURN_TOKEN)
    await hass.async_add_executor_job(write_file, "just a string")
    with aioresponses() as mock:
        mock.post(CF_URL, status=201, payload={"iceServers": [
            {"urls": ["stun:stun.cloudflare.com:3478"]},
            {"urls": ["turn:turn.cloudflare.com:3478?transport=udp"],
             "username": "short-user", "credential": "short-cred"}]})
        await turn.async_setup_turn(hass, {})
        ((_, _), calls), = mock.requests.items()
        assert calls[0].kwargs["headers"]["Authorization"] == f"Bearer {TURN_TOKEN}"
    servers = turn._ice_servers_provider(hass)
    browser_view = repr([(s.urls, s.username, s.credential) for s in servers])
    assert "short-cred" in browser_view
    assert TURN_TOKEN not in browser_view
