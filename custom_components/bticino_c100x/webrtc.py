"""aiortc peers toward the browser: viewer peers and the microphone uplink (spec 04)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from fractions import Fraction
import logging
import time
from typing import Any

import av
from aiortc import (
    MediaStreamTrack,
    RTCPeerConnection,
    RTCRtpSender,
    RTCSessionDescription,
)
from aiortc.mediastreams import MediaStreamError
from aiortc.sdp import candidate_from_sdp

from .const import STATE_STREAMING
from .media import AudioFanout, VideoHub
from .session import MonitoringSession, SessionError
from .webrtc_config import aiortc_configuration

_LOGGER = logging.getLogger(__name__)

VIDEO_CLOCK = Fraction(1, 90000)
AUDIO_CLOCK = Fraction(1, 48000)


class WebRtcError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class H264RelayTrack(MediaStreamTrack):
    """Hands the door's H.264 access units to aiortc without re-encoding."""

    kind = "video"

    def __init__(self, hub: VideoHub) -> None:
        super().__init__()
        self._hub = hub
        self._queue = hub.subscribe()
        self._base: int | None = None
        self.delivered = 0

    async def recv(self) -> av.Packet:
        if self.readyState != "live":
            raise MediaStreamError
        unit = await self._queue.get()
        if unit is None:
            self.stop()
            raise MediaStreamError
        if self._base is None:
            self._base = unit.timestamp
        packet = av.Packet(unit.data)
        packet.pts = (unit.timestamp - self._base) & 0xFFFFFFFF
        packet.time_base = VIDEO_CLOCK
        self.delivered += 1
        return packet

    def resync(self) -> None:
        self._hub.replay_into(self._queue)

    def stop(self) -> None:
        self._hub.unsubscribe(self._queue)
        super().stop()


class DoorAudioTrack(MediaStreamTrack):
    """Paced 20 ms frames of the door's (decoded, gained) audio at 48 kHz."""

    kind = "audio"

    def __init__(self, fanout: AudioFanout) -> None:
        super().__init__()
        self._fanout = fanout
        self._buf = fanout.subscribe()
        self._t0: float | None = None
        self._pts = 0

    async def recv(self) -> av.AudioFrame:
        if self.readyState != "live" or self._fanout.closed:
            self.stop()
            raise MediaStreamError
        if self._t0 is None:
            self._t0 = time.monotonic()
        else:
            self._pts += 960
            delay = self._t0 + self._pts / 48000 - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        pcm = self._buf.popleft() if self._buf else bytes(1920)
        frame = av.AudioFrame(format="s16", layout="mono", samples=960)
        frame.planes[0].update(pcm)
        frame.sample_rate = 48000
        frame.pts = self._pts
        frame.time_base = AUDIO_CLOCK
        return frame

    def stop(self) -> None:
        self._fanout.unsubscribe(self._buf)
        super().stop()


class ViewerPeer:
    def __init__(self, session_id: str, pc: RTCPeerConnection, video: H264RelayTrack) -> None:
        self.session_id = session_id
        self.pc = pc
        self.video = video
        self.counted = False
        self.closed = False
        self.tasks: set[asyncio.Task] = set()


IceProvider = Callable[[], list[Any]]
SendAnswer = Callable[[str], None]
SendCandidate = Callable[[str, str | None, int | None], None]
SendError = Callable[[str, str], None]


class ViewerPeers:
    """One aiortc peer per HA WebRTC session; each closes only itself."""

    def __init__(
        self,
        session: MonitoringSession,
        turn_servers: IceProvider,
        *,
        ready_timeout: float = 15.0,
        resync_after: float = 3.0,
    ) -> None:
        self._session = session
        self._turn = turn_servers
        self.ready_timeout = ready_timeout
        self.resync_after = resync_after
        self.peers: dict[str, ViewerPeer] = {}

    async def handle_offer(
        self, eu_id: str, offer_sdp: str, session_id: str, send_answer: SendAnswer
    ) -> None:
        session = self._session
        if session.state in ("idle", "error"):
            try:
                await session.start(eu_id)
            except SessionError as err:
                if err.code != "session_active":
                    raise WebRtcError(err.code) from None
        elif session.eu_id != eu_id:
            raise WebRtcError("session_active")
        if not await session.wait_streaming(self.ready_timeout):
            raise WebRtcError(session.session_error or "no_video")
        media = session.media
        if media is None:
            raise WebRtcError("no_video")
        pc = RTCPeerConnection(configuration=aiortc_configuration(self._turn()))
        video = H264RelayTrack(media.video_hub)
        peer = ViewerPeer(session_id, pc, video)
        old = self.peers.get(session_id)
        self.peers[session_id] = peer
        if old is not None:
            await self._close_peer(old)
        transceiver = pc.addTransceiver(video, direction="sendonly")
        h264 = [c for c in RTCRtpSender.getCapabilities("video").codecs
                if c.mimeType.lower() == "video/h264"]
        if h264:
            transceiver.setCodecPreferences(h264)
        pc.addTrack(DoorAudioTrack(media.audio_out))

        @pc.on("connectionstatechange")
        async def _state() -> None:
            _LOGGER.debug("Viewer peer state: %s", pc.connectionState)
            if pc.connectionState in ("failed", "closed"):
                await self._close_peer(peer)

        try:
            await pc.setRemoteDescription(RTCSessionDescription(offer_sdp, "offer"))
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Viewer offer failed: %s", type(err).__name__)
            await self._close_peer(peer)
            raise WebRtcError("webrtc_failed") from None
        peer.counted = True
        session.viewer_joined()
        send_answer(pc.localDescription.sdp)
        _LOGGER.info("Viewer attached (%s total)", session.viewers)
        task = asyncio.get_running_loop().create_task(self._readiness(peer))
        peer.tasks.add(task)
        task.add_done_callback(peer.tasks.discard)

    async def _readiness(self, peer: ViewerPeer) -> None:
        await asyncio.sleep(self.resync_after)
        if not peer.closed and peer.video.delivered == 0:
            _LOGGER.info("No video delivered to viewer yet; resyncing reader once")
            peer.video.resync()

    async def add_candidate(self, session_id: str, candidate: str, mid: str | None,
                            index: int | None) -> None:
        peer = self.peers.get(session_id)
        if peer is None or peer.closed or not candidate:
            return
        try:
            cand = candidate_from_sdp(candidate.removeprefix("candidate:"))
            cand.sdpMid, cand.sdpMLineIndex = mid, index
            await peer.pc.addIceCandidate(cand)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Ignored an unusable remote candidate")

    async def close_session(self, session_id: str) -> None:
        peer = self.peers.get(session_id)
        if peer is not None:
            await self._close_peer(peer)

    async def _close_peer(self, peer: ViewerPeer) -> None:
        if peer.closed:
            return
        peer.closed = True
        if self.peers.get(peer.session_id) is peer:
            del self.peers[peer.session_id]
        for task in list(peer.tasks):
            task.cancel()
        try:
            await peer.pc.close()
        except Exception:  # noqa: BLE001
            pass
        if peer.counted:
            peer.counted = False
            self._session.viewer_left()

    async def close_all(self) -> None:
        for peer in list(self.peers.values()):
            await self._close_peer(peer)


class MicUplink:
    """Browser microphone -> uplink encoder, one owner at a time (spec 04 §2)."""

    def __init__(
        self,
        session: MonitoringSession,
        turn_servers: IceProvider,
        *,
        track_timeout: float = 10.0,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._session = session
        self._turn = turn_servers
        self.track_timeout = track_timeout
        self._on_change = on_change
        self.owner: str | None = None
        self.pc: RTCPeerConnection | None = None
        self._pump: asyncio.Task | None = None
        self._lock = asyncio.Lock()

    @property
    def busy(self) -> bool:
        return self.owner is not None

    async def negotiate(self, owner: str, offer_sdp: str) -> str:
        async with self._lock:
            if self.owner is not None and self.owner != owner:
                raise WebRtcError("microphone_in_use")
            if self._session.state != STATE_STREAMING:
                raise WebRtcError("session_inactive")
            if self.owner == owner:
                await self._close_locked()
            pc = RTCPeerConnection(configuration=aiortc_configuration(self._turn()))
            got_track: asyncio.Future[MediaStreamTrack] = (
                asyncio.get_running_loop().create_future()
            )

            @pc.on("track")
            def _track(track: MediaStreamTrack) -> None:
                if track.kind == "audio" and not got_track.done():
                    got_track.set_result(track)

            @pc.on("connectionstatechange")
            async def _state() -> None:
                if pc.connectionState in ("failed", "closed", "disconnected"):
                    await self.close_uplink(pc)

            try:
                await pc.setRemoteDescription(RTCSessionDescription(offer_sdp, "offer"))
                track = await asyncio.wait_for(got_track, self.track_timeout)
            except TimeoutError:
                await pc.close()
                raise WebRtcError("no_audio_track") from None
            except Exception:  # noqa: BLE001
                await pc.close()
                raise WebRtcError("microphone_failed") from None
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
            self.owner, self.pc = owner, pc
            await self._session.set_mic(True)
            self._pump = asyncio.get_running_loop().create_task(self._pump_frames(track))
            _LOGGER.info("Microphone uplink negotiated")
            self._changed()
            return pc.localDescription.sdp

    async def _pump_frames(self, track: MediaStreamTrack) -> None:
        resampler: av.AudioResampler | None = None
        rate = 0
        while True:
            try:
                frame = await track.recv()
            except MediaStreamError:
                return
            want = self._session.uplink_rate
            if resampler is None or want != rate:
                rate = want
                resampler = av.AudioResampler(format="s16", layout="mono", rate=rate)
            for out in resampler.resample(frame):
                self._session.push_mic_pcm(bytes(out.planes[0])[: out.samples * 2])

    async def set(self, owner: str, enabled: bool) -> None:
        if self.owner is None or owner != self.owner:
            raise WebRtcError("not_owner")
        if enabled:
            raise WebRtcError("negotiate_first")
        await self.close_uplink()

    async def close_uplink(self, only_pc: RTCPeerConnection | None = None) -> None:
        async with self._lock:
            if only_pc is not None and only_pc is not self.pc:
                return  # a replaced peer: ignore
            await self._close_locked()

    async def _close_locked(self) -> None:
        if self.pc is None and self.owner is None:
            return
        await self._session.set_mic(False)  # 1. silence first
        pump, self._pump = self._pump, None  # 2. stop the frame pump
        if pump is not None:
            pump.cancel()
            await asyncio.gather(pump, return_exceptions=True)
        pc, self.pc = self.pc, None  # 3. close the peer
        if pc is not None:
            await pc.close()
        self.owner = None  # 4. clear the owner
        _LOGGER.info("Microphone uplink closed")
        self._changed()

    def _changed(self) -> None:
        if self._on_change:
            self._on_change()


__all__ = ["DoorAudioTrack", "H264RelayTrack", "MicUplink", "ViewerPeers", "WebRtcError"]
