"""F. Session lifecycle (spec 03 §7-§8)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.bticino_c100x.media import DoorMedia
from custom_components.bticino_c100x.session import MonitoringSession, SessionError
from custom_components.bticino_c100x.sip import SipDisconnected

from .helpers import FakeDoor, start_stun

EU = "eu-module-ccc"


class FakeSip:
    """Stands in for the SIP client; records what would go on the wire."""

    def __init__(self, door: FakeDoor) -> None:
        self.door = door
        self.registered = True
        self.generation = 1
        self.dialog = None
        self.invites: list[str] = []
        self.byes = 0
        self.bye_delay = 0.0
        self.invite_delay = 0.0
        self.fail_first_invite_with_drop = False

    async def invite(self, offer: str) -> str:
        self.invites.append(offer)
        await asyncio.sleep(self.invite_delay)
        if self.fail_first_invite_with_drop and len(self.invites) == 1:
            self.generation += 1
            raise SipDisconnected()
        self.dialog = SimpleNamespace(call_id=f"call-{len(self.invites)}")
        return self.door.answer(offer)

    async def bye(self) -> None:
        self.byes += 1
        self.dialog = None
        await asyncio.sleep(self.bye_delay)

    def forget_dialog(self, call_id=None) -> None:
        self.dialog = None

    async def wait_registered(self, timeout: float) -> bool:
        return self.registered


@pytest.fixture
async def rig():
    stun_srv = await start_stun()
    door = FakeDoor()
    await door.open()
    sip = FakeSip(door)
    medias: list[DoorMedia] = []

    def factory(eu, **callbacks):
        m = DoorMedia(eu, stun_server=stun_srv.address, bind_host="127.0.0.1", **callbacks)
        medias.append(m)
        return m

    session = MonitoringSession(
        sip=lambda: sip, visible_eus=lambda: [EU], media_factory=factory,
        first_video_timeout=0.5, video_gap_timeout=0.5, idle_timeout=0.3,
    )
    yield session, sip, door, medias
    await session.async_close()
    door.close()
    stun_srv.transport.close()


async def _stream(session, door) -> None:
    await session.start(EU)
    assert session.state == "connecting"
    door.send_video()
    assert await session.wait_streaming(2)


def test_defaults_match_spec() -> None:
    s = MonitoringSession(sip=lambda: None, visible_eus=list, media_factory=DoorMedia)
    assert (s.first_video_timeout, s.video_gap_timeout, s.idle_timeout, s.reregister_wait) == (15, 10, 10, 10)


async def test_f1_streaming_then_no_video(rig) -> None:
    session, sip, door, _ = rig
    await _stream(session, door)
    assert session.state == "streaming"
    await session.end()
    sip.byes = 0
    await session.start(EU)
    await asyncio.sleep(0.8)
    assert session.state == "error" and session.session_error == "no_video"
    assert sip.byes == 1


async def test_f2_video_gap_while_audio_flows(rig) -> None:
    session, sip, door, _ = rig
    session.viewer_joined()
    await _stream(session, door)
    for _ in range(20):
        door.send_audio(b"\x00" * 10)
        await asyncio.sleep(0.05)
        if session.state != "streaming":
            break
    assert session.state == "error" and session.last_error == "video_timeout"
    assert sip.byes == 1


async def test_f3_media_pipeline_exit(rig) -> None:
    session, sip, door, medias = rig
    session.viewer_joined()
    await _stream(session, door)

    def boom(packet):
        raise RuntimeError("pipeline died")

    medias[-1]._relay_one = boom  # simulate the media worker crashing
    door.send_video()
    for _ in range(40):
        await asyncio.sleep(0.05)
        if session.state == "error":
            break
    assert session.session_error == "ffmpeg_exit" and sip.byes == 1


async def test_f4_door_bye(rig) -> None:
    session, sip, door, _ = rig
    session.viewer_joined()
    await _stream(session, door)
    session.remote_bye("call-1")
    for _ in range(40):
        await asyncio.sleep(0.02)
        if session.state == "idle":
            break
    assert session.state == "idle" and sip.byes == 0


async def test_f5_concurrent_end_single_bye(rig) -> None:
    session, sip, door, medias = rig
    session.viewer_joined()
    await _stream(session, door)
    sip.bye_delay = 0.1
    states = []

    async def ender():
        await session.end()
        states.append(session.state)

    await asyncio.gather(*(ender() for _ in range(10)))
    assert sip.byes == 1 and states == ["idle"] * 10
    assert medias[-1].open_socket_count == 0


async def test_f6_cancel_start_midway(rig) -> None:
    session, sip, door, medias = rig
    sip.invite_delay = 1.0
    task = asyncio.create_task(session.start(EU))
    await asyncio.sleep(0.2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session.state == "idle"
    assert medias and all(m.open_socket_count == 0 for m in medias)
    assert not session._bg and not session._timers


async def test_f7_last_viewer_idle_end(rig) -> None:
    session, sip, door, _ = rig
    session.viewer_joined()
    await _stream(session, door)

    async def feed():
        while True:
            door.send_video()
            await asyncio.sleep(0.05)

    feeder = asyncio.create_task(feed())
    try:
        session.viewer_left()
        await asyncio.sleep(0.15)
        session.viewer_joined()  # rejoin within the window cancels the end
        await asyncio.sleep(0.4)
        assert session.state == "streaming" and sip.byes == 0
        session.viewer_left()
        await asyncio.sleep(0.5)
        assert session.state == "idle" and sip.byes == 1
    finally:
        feeder.cancel()


async def test_f8_rejections(rig) -> None:
    session, sip, door, _ = rig
    sip.invite_delay = 0.3
    first = asyncio.create_task(session.start(EU))
    await asyncio.sleep(0.05)
    with pytest.raises(SessionError) as err:
        await session.start(EU)
    assert err.value.code == "session_active"
    await first
    await session.end()
    with pytest.raises(SessionError) as err:
        await session.start("not-visible")
    assert err.value.code == "unknown_camera"


async def test_f9_last_error_survives_end(rig) -> None:
    session, sip, door, _ = rig
    await session.start(EU)
    await asyncio.sleep(0.8)
    assert session.state == "error" and session.session_error == "no_video"
    await session.end()
    assert session.state == "idle"
    assert session.last_error == "no_video" and session.session_error is None


async def test_f10_sip_replaced_ends_session(rig) -> None:
    session, sip, door, _ = rig
    session.viewer_joined()
    await _stream(session, door)
    sip.generation = 2
    session.sip_reconnected(2)
    for _ in range(40):
        await asyncio.sleep(0.02)
        if session.state == "idle":
            break
    assert session.state == "idle" and sip.byes == 1


async def test_invite_retry_once_after_link_drop(rig) -> None:
    session, sip, door, _ = rig
    sip.fail_first_invite_with_drop = True
    await session.start(EU)
    assert len(sip.invites) == 2 and session.state == "connecting"
