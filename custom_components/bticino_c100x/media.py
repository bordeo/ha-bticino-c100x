"""Door media leg: UDP sockets, STUN, SRTP, H.264 relay, audio down/uplink (spec 03)."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
import logging

import random
import socket
import struct
import time
from typing import Any

from pylibsrtp import Error as SrtpError, Policy, Session as SrtpSession

from . import audio_codec, stun
from .audio_paths import DownlinkDecoder, make_uplink_encoder, silence_payload
from .sdp import NegotiatedMedia, PublicPorts, build_offer, new_srtp_key

_LOGGER = logging.getLogger(__name__)

FRAME_SECONDS = 0.02
PCM48_FRAME_BYTES = 960 * 2


class MediaSetupError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _srtp(key: bytes, outbound: bool) -> SrtpSession:
    policy = Policy(
        key=key,
        ssrc_type=Policy.SSRC_ANY_OUTBOUND if outbound else Policy.SSRC_ANY_INBOUND,
        srtp_profile=Policy.SRTP_PROFILE_AES128_CM_SHA1_80,
    )
    return SrtpSession(policy=policy)


def rtp_payload(packet: bytes) -> tuple[int, bool, int, int, bytes] | None:
    """Return (pt, marker, seq, timestamp, payload) of a plain RTP packet."""
    if len(packet) < 12 or packet[0] >> 6 != 2:
        return None
    first, second, seq, ts = struct.unpack_from("!BBHI", packet, 0)
    offset = 12 + 4 * (first & 0x0F)
    if first & 0x10 and len(packet) >= offset + 4:
        offset += 4 + 4 * struct.unpack_from("!H", packet, offset + 2)[0]
    end = len(packet)
    if first & 0x20 and end > offset:
        end -= packet[-1]
    if offset > end:
        return None
    return second & 0x7F, bool(second & 0x80), seq, ts, packet[offset:end]


# ------------------------------------------------------------------ H.264 --
@dataclass(slots=True)
class AccessUnit:
    timestamp: int
    data: bytes  # Annex B
    keyframe: bool


class H264Depacketizer:
    """RFC 6184 single NAL, STAP-A and FU-A to Annex-B access units."""

    START = b"\x00\x00\x00\x01"

    def __init__(self) -> None:
        self._nals: list[bytes] = []
        self._ts: int | None = None
        self._fu: bytearray | None = None
        self._sps: bytes | None = None
        self._pps: bytes | None = None

    def _flush(self) -> AccessUnit | None:
        if not self._nals or self._ts is None:
            self._nals = []
            return None
        types = {nal[0] & 0x1F for nal in self._nals}
        key = 5 in types
        nals = self._nals
        if key:
            if 7 not in types and self._sps:
                nals = [self._sps, *nals]
            if 8 not in types and self._pps:
                nals = [nals[0], self._pps, *nals[1:]] if 7 not in types and self._sps else [self._pps, *nals]
        self._nals = []
        return AccessUnit(self._ts, b"".join(self.START + n for n in nals), key)

    def _add(self, nal: bytes) -> None:
        if not nal:
            return
        kind = nal[0] & 0x1F
        if kind == 7:
            self._sps = nal
        elif kind == 8:
            self._pps = nal
        self._nals.append(nal)

    def feed(self, payload: bytes, marker: bool, timestamp: int) -> list[AccessUnit]:
        out: list[AccessUnit] = []
        if self._ts is not None and timestamp != self._ts:
            if (au := self._flush()) is not None:
                out.append(au)
            self._fu = None
        self._ts = timestamp
        if not payload:
            return out
        kind = payload[0] & 0x1F
        if 1 <= kind <= 23:
            self._add(payload)
        elif kind == 24:  # STAP-A
            pos = 1
            while pos + 2 <= len(payload):
                size = struct.unpack_from("!H", payload, pos)[0]
                self._add(payload[pos + 2 : pos + 2 + size])
                pos += 2 + size
        elif kind == 28 and len(payload) >= 2:  # FU-A
            indicator, header = payload[0], payload[1]
            if header & 0x80:
                self._fu = bytearray([(indicator & 0xE0) | (header & 0x1F)])
            if self._fu is not None:
                self._fu += payload[2:]
                if header & 0x40:
                    self._add(bytes(self._fu))
                    self._fu = None
        if marker and (au := self._flush()) is not None:
            out.append(au)
        return out


class VideoHub:
    """Fan out access units to viewer tracks; keeps the current GOP for late joiners."""

    GOP_LIMIT = 600

    def __init__(self) -> None:
        self._subs: set[asyncio.Queue[AccessUnit | None]] = set()
        self._gop: list[AccessUnit] = []
        self.last_keyframe: AccessUnit | None = None
        self.units = 0
        self.closed = False

    def publish(self, au: AccessUnit) -> None:
        self.units += 1
        if au.keyframe:
            self._gop = [au]
            self.last_keyframe = au
        elif self._gop and len(self._gop) < self.GOP_LIMIT:
            self._gop.append(au)
        for queue in list(self._subs):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(au)

    def subscribe(self, replay: bool = True) -> asyncio.Queue[AccessUnit | None]:
        queue: asyncio.Queue[AccessUnit | None] = asyncio.Queue(maxsize=self.GOP_LIMIT + 60)
        if replay:
            for au in self._gop:
                queue.put_nowait(au)
        if self.closed:
            queue.put_nowait(None)
        self._subs.add(queue)
        return queue

    def replay_into(self, queue: asyncio.Queue[AccessUnit | None]) -> None:
        """Re-send the current GOP so a stalled viewer can resync."""
        for au in self._gop:
            if not queue.full():
                queue.put_nowait(au)

    def unsubscribe(self, queue: asyncio.Queue[AccessUnit | None]) -> None:
        self._subs.discard(queue)

    def close(self) -> None:
        self.closed = True
        for queue in list(self._subs):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(None)


class AudioFanout:
    """48 kHz s16 mono PCM chunks for the viewers' audio tracks."""

    def __init__(self) -> None:
        self._subs: list[deque[bytes]] = []
        self.closed = False

    def push(self, pcm48: bytes) -> None:
        for buf in self._subs:
            buf.append(pcm48)

    def subscribe(self) -> deque[bytes]:
        buf: deque[bytes] = deque(maxlen=50)
        self._subs.append(buf)
        return buf

    def unsubscribe(self, buf: deque[bytes]) -> None:
        self._subs = [b for b in self._subs if b is not buf]

    def close(self) -> None:
        self.closed = True


def jpeg_from_keyframe(annexb: bytes) -> bytes | None:
    """Decode one IDR access unit and encode it as JPEG (blocking; run in executor)."""
    import av  # noqa: PLC0415

    try:
        decoder = av.CodecContext.create("h264", "r")
        frames = list(decoder.decode(av.Packet(annexb)))
        frames += list(decoder.decode(None))
        if not frames:
            return None
        frame = frames[-1].reformat(format="yuvj420p")
        encoder = av.CodecContext.create("mjpeg", "w")
        encoder.width, encoder.height = frame.width, frame.height
        encoder.pix_fmt = "yuvj420p"
        encoder.time_base = Fraction(1, 25)
        packets = list(encoder.encode(frame)) + list(encoder.encode(None))
        return b"".join(bytes(p) for p in packets) or None
    except Exception:  # noqa: BLE001
        return None


# ----------------------------------------------------------------- sockets --
def _bind_pair(host: str) -> tuple[socket.socket, socket.socket]:
    for _ in range(64):
        base = random.randrange(20000, 60000, 2)
        rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            rtp.bind((host, base))
            rtcp.bind((host, base + 1))
        except OSError:
            rtp.close()
            rtcp.close()
            continue
        rtp.setblocking(False)
        rtcp.setblocking(False)
        return rtp, rtcp
    raise OSError("no free even/odd UDP port pair")


class _Endpoint(asyncio.DatagramProtocol):
    """One media socket: answers STUN, hands RTP/RTCP to a callback."""

    def __init__(self, on_packet: Callable[[bytes, tuple[str, int]], None] | None) -> None:
        self._on_packet = on_packet
        self.transport: asyncio.DatagramTransport | None = None
        self.stun_seen = 0

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        if data and data[0] < 4:
            if stun.is_stun(data):
                self.stun_seen += 1
                if struct.unpack_from("!H", data, 0)[0] == stun.BINDING_REQUEST and self.transport:
                    try:
                        self.transport.sendto(stun.binding_success(data[8:20], addr), addr)
                    except (OSError, ValueError):
                        pass
            return
        if stun.is_rtp_or_rtcp(data) and self._on_packet is not None:
            self._on_packet(data, addr)

    def error_received(self, exc: Exception) -> None:
        _LOGGER.debug("Media socket error: %s", type(exc).__name__)


@dataclass(slots=True)
class UplinkStats:
    sent_times: deque[float] = field(default_factory=lambda: deque(maxlen=400))
    max_lag_ms: float = 0.0
    dropped: int = 0
    packets: int = 0

    def frames_last_5s(self) -> int:
        cutoff = time.monotonic() - 5
        return sum(1 for t in self.sent_times if t >= cutoff)


class DoorMedia:
    """Everything on the UDP side of one monitoring call."""

    def __init__(
        self,
        eu_id: str,
        *,
        gain_db: float = 12.0,
        stun_server: tuple[str, int] = stun.STUN_SERVER,
        bind_host: str = "0.0.0.0",
        ffmpeg_path: str | None = None,
        on_first_video: Callable[[], None] | None = None,
        on_relay_exit: Callable[[], None] | None = None,
        primer_fast: float = 1.5,
        primer_slow: float = 20.0,
    ) -> None:
        self.primer_fast, self.primer_slow = primer_fast, primer_slow
        self._on_first_video, self._on_relay_exit = on_first_video, on_relay_exit
        self._bind_host, self._stun_server = bind_host, stun_server
        self.eu_id, self.gain_db, self._ffmpeg = eu_id, gain_db, ffmpeg_path

        self.audio_key = new_srtp_key()
        self.video_key = new_srtp_key()
        self._socks: dict[str, socket.socket] = {}
        self._eps: dict[str, _Endpoint] = {}
        self.public: PublicPorts | None = None
        self.negotiated: NegotiatedMedia | None = None
        self.video_hub = VideoHub()
        self.audio_out = AudioFanout()
        self.first_video_at: float | None = None
        self.last_video_at: float | None = None
        self.last_audio_at: float | None = None
        self.video_packets = 0
        self.srtp_failures = 0
        self.primers_sent: list[float] = []

        self._tasks: set[asyncio.Task] = set()
        self._relay: asyncio.Task | None = None
        self._video_q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=4000)
        self._srtp_video_in: SrtpSession | None = None
        self._srtp_audio_in: SrtpSession | None = None
        self._srtp_audio_out: SrtpSession | None = None
        self._depack = H264Depacketizer()
        self._decoder: DownlinkDecoder | None = None
        self._resampler: Any = None
        self._pcm48 = bytearray()

        self.talkback_kind = "none"
        self._encoder: Any = None
        self._silence = b""
        self.mic_on = False
        self._mic_buf = bytearray()
        self._pcm_q: deque[bytes] = deque()
        self._enc_q: deque[bytes] = deque()
        self._enc_wakeup = asyncio.Event()
        self.uplink = UplinkStats()
        self._ssrc = random.getrandbits(32)
        self._seq = random.getrandbits(16)
        self._ts = random.getrandbits(32)
        self._first_packet = True
        self._stopping = False

    # ------------------------------------------------------------ prepare --
    async def prepare(self) -> str:
        """Bind sockets, learn the NAT mappings and return the SDP offer."""
        loop = asyncio.get_running_loop()
        a_rtp, a_rtcp = await loop.run_in_executor(None, _bind_pair, self._bind_host)
        self._socks.update(audio_rtp=a_rtp, audio_rtcp=a_rtcp)
        v_rtp, v_rtcp = await loop.run_in_executor(None, _bind_pair, self._bind_host)
        self._socks.update(video_rtp=v_rtp, video_rtcp=v_rtcp)
        mapped: dict[str, tuple[str, int]] = {}
        try:
            for name, sock in self._socks.items():
                mapped[name] = await stun.query_mapping(sock, self._stun_server)
        except (stun.StunError, OSError) as err:
            raise MediaSetupError("stun_failed") from err
        ips = {ip for ip, _ in mapped.values()}
        if len(ips) != 1:
            _LOGGER.warning("STUN: inconsistent public address across media sockets")
            raise MediaSetupError("stun_failed")
        self.public = PublicPorts(
            ip=ips.pop(),
            audio_rtp=mapped["audio_rtp"][1],
            audio_rtcp=mapped["audio_rtcp"][1],
            video_rtp=mapped["video_rtp"][1],
            video_rtcp=mapped["video_rtcp"][1],
        )
        _LOGGER.debug("STUN mappings ready for 4 media sockets")
        return build_offer(self.eu_id, self.public, self.audio_key, self.video_key)

    # -------------------------------------------------------------- start --
    async def start(self, negotiated: NegotiatedMedia) -> None:
        loop = asyncio.get_running_loop()
        self.negotiated = negotiated
        self._srtp_video_in = _srtp(negotiated.video_key, outbound=False)
        handlers: dict[str, Callable[[bytes, tuple[str, int]], None] | None] = {
            "audio_rtp": self._on_audio_packet,
            "audio_rtcp": None,
            "video_rtp": self._on_video_packet,
            "video_rtcp": None,
        }
        for name, sock in self._socks.items():
            endpoint = _Endpoint(handlers[name])
            await loop.create_datagram_endpoint(lambda ep=endpoint: ep, sock=sock)
            self._eps[name] = endpoint
        self._relay = loop.create_task(self._video_relay(), name="bticino_c100x_video_relay")
        self._relay.add_done_callback(self._relay_done)
        self._spawn(self._primer_loop())
        codec = negotiated.audio_codec
        if codec is not None and negotiated.audio_key is not None:
            self._srtp_audio_in = _srtp(negotiated.audio_key, outbound=False)
            self._srtp_audio_out = _srtp(self.audio_key, outbound=True)
            try:
                self._decoder = DownlinkDecoder(codec)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Audio decoder unavailable: %s", type(err).__name__)
            self.talkback_kind, self._encoder = await make_uplink_encoder(codec, self._ffmpeg)
            self._silence = silence_payload(codec, self.talkback_kind, self._encoder)
            _LOGGER.info(
                "Door audio %s/%s (PT %s); talkback encoder: %s",
                codec.name, codec.clock_rate, codec.payload_type, self.talkback_kind,
            )
            self._spawn(self._uplink_loop())
            if self.talkback_kind != "none":
                self._spawn(self._encoder_loop())
        else:
            _LOGGER.info("Door answered without audio; video only")

    def _spawn(self, coro: Any) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @property
    def talkback_available(self) -> bool:
        return self.talkback_kind != "none"

    # -------------------------------------------------------------- video --
    def _on_video_packet(self, data: bytes, _addr: tuple[str, int]) -> None:
        if data[1] & 0x7F in range(72, 77):  # RTCP sent to the RTP port
            return
        try:
            self._video_q.put_nowait(data)
        except asyncio.QueueFull:
            pass

    async def _video_relay(self) -> None:
        while True:
            packet = await self._video_q.get()
            self._relay_one(packet)

    def _relay_one(self, packet: bytes) -> None:
        assert self._srtp_video_in is not None
        try:
            plain = self._srtp_video_in.unprotect(packet)
        except SrtpError:
            self.srtp_failures += 1
            return
        parsed = rtp_payload(plain)
        if parsed is None:
            return
        _pt, marker, _seq, ts, payload = parsed
        now = time.monotonic()
        self.video_packets += 1
        self.last_video_at = now
        if self.first_video_at is None:
            self.first_video_at = now
            _LOGGER.info("First video packet from the door")
            if self._on_first_video:
                self._on_first_video()
        for au in self._depack.feed(payload, marker, ts):
            self.video_hub.publish(au)

    def _relay_done(self, task: asyncio.Task) -> None:
        if self._stopping or task.cancelled():
            return
        _LOGGER.warning("Video relay stopped unexpectedly")
        if self._on_relay_exit:
            self._on_relay_exit()

    # ------------------------------------------------------------ primers --
    def _primer_targets(self) -> list[tuple[str, tuple[str, int]]]:
        neg = self.negotiated
        if neg is None:
            return []
        targets = [
            ("video_rtp", (neg.video_address, neg.video_port)),
            ("video_rtcp", (neg.video_address, neg.video_port + 1)),
        ]
        if neg.audio_port and neg.audio_address:
            targets[:0] = [
                ("audio_rtp", (neg.audio_address, neg.audio_port)),
                ("audio_rtcp", (neg.audio_address, neg.audio_port + 1)),
            ]
        return targets

    async def _primer_loop(self) -> None:
        while True:
            self.primers_sent.append(time.monotonic())
            for name, addr in self._primer_targets():
                endpoint = self._eps.get(name)
                if endpoint and endpoint.transport:
                    packet, _ = stun.binding_request()
                    try:
                        endpoint.transport.sendto(packet, addr)
                    except (OSError, ValueError):
                        pass
            await asyncio.sleep(
                self.primer_fast if self.first_video_at is None else self.primer_slow
            )

    # ------------------------------------------------------- audio down ----
    def _on_audio_packet(self, data: bytes, _addr: tuple[str, int]) -> None:
        if self._srtp_audio_in is None or data[1] & 0x7F in range(72, 77):
            return
        try:
            plain = self._srtp_audio_in.unprotect(data)
        except SrtpError:
            self.srtp_failures += 1
            return
        parsed = rtp_payload(plain)
        if parsed is None or self._decoder is None:
            return
        self.last_audio_at = time.monotonic()
        try:
            pcm = self._decoder.decode(parsed[4])
        except Exception:  # noqa: BLE001
            return
        if not pcm:
            return
        pcm = audio_codec.apply_gain_s16(pcm, self.gain_db)
        self._emit_pcm(pcm, self._decoder.rate)

    def _emit_pcm(self, pcm: bytes, rate: int) -> None:
        if rate != 48000:
            import av  # noqa: PLC0415

            if self._resampler is None:
                self._resampler = av.AudioResampler(format="s16", layout="mono", rate=48000)
            frame = av.AudioFrame(format="s16", layout="mono", samples=len(pcm) // 2)
            frame.planes[0].update(pcm)
            frame.sample_rate = rate
            for out in self._resampler.resample(frame):
                self._pcm48 += bytes(out.planes[0])[: out.samples * 2]
        else:
            self._pcm48 += pcm
        while len(self._pcm48) >= PCM48_FRAME_BYTES:
            self.audio_out.push(bytes(self._pcm48[:PCM48_FRAME_BYTES]))
            del self._pcm48[:PCM48_FRAME_BYTES]

    # --------------------------------------------------------- audio up ----
    def set_mic(self, enabled: bool) -> None:
        self.mic_on = enabled and self.talkback_available
        if not enabled:
            self._pcm_q.clear()
            self._enc_q.clear()
            self._mic_buf.clear()
        _LOGGER.info("Talkback %s", "on" if self.mic_on else "off (silence)")

    @property
    def uplink_rate(self) -> int:
        codec = self.negotiated.audio_codec if self.negotiated else None
        if codec is None:
            return 8000
        return audio_codec.talkback_format_for(codec).sample_rate

    def push_mic_pcm(self, pcm: bytes) -> None:
        """Queue s16le mono PCM at ``uplink_rate`` from the browser microphone."""
        if not self.mic_on:
            return
        size = self.uplink_rate // 50 * 2
        self._mic_buf += pcm
        while len(self._mic_buf) >= size:
            if len(self._pcm_q) >= 3:
                self._pcm_q.popleft()
                self.uplink.dropped += 1
            self._pcm_q.append(bytes(self._mic_buf[:size]))
            del self._mic_buf[:size]
        self._enc_wakeup.set()

    async def _encoder_loop(self) -> None:
        while True:
            await self._enc_wakeup.wait()
            self._enc_wakeup.clear()
            while self._pcm_q:
                pcm = self._pcm_q.popleft()
                try:
                    if self.talkback_kind == "ffmpeg":
                        payload = await self._encoder.encode(pcm)
                    else:
                        payload = self._encoder.encode(pcm)
                except Exception:  # noqa: BLE001
                    payload = None
                if not payload:
                    self.uplink.dropped += 1
                    continue
                if not self.mic_on:
                    continue
                if len(self._enc_q) >= 2:
                    self._enc_q.popleft()
                    self.uplink.dropped += 1
                self._enc_q.append(payload)

    def _next_uplink_payload(self) -> bytes:
        if self.mic_on and self._enc_q:
            return self._enc_q.popleft()
        return self._silence

    def _send_uplink(self, payload: bytes) -> None:
        neg = self.negotiated
        endpoint = self._eps.get("audio_rtp")
        if (neg is None or neg.audio_codec is None or endpoint is None
                or endpoint.transport is None or self._srtp_audio_out is None
                or not payload):
            return
        marker = 0x80 if self._first_packet else 0
        self._first_packet = False
        header = struct.pack(
            "!BBHII", 0x80, marker | neg.audio_codec.payload_type,
            self._seq, self._ts, self._ssrc,
        )
        self._seq = (self._seq + 1) & 0xFFFF
        step = 960 if neg.audio_codec.name.lower() == "opus" else 160
        self._ts = (self._ts + step) & 0xFFFFFFFF
        try:
            packet = self._srtp_audio_out.protect(header + payload)
            endpoint.transport.sendto(packet, (neg.audio_address, neg.audio_port))
        except (SrtpError, OSError, ValueError):
            return
        self.uplink.packets += 1
        self.uplink.sent_times.append(time.monotonic())

    async def _uplink_loop(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time()
        while True:
            self._send_uplink(self._next_uplink_payload())
            deadline += FRAME_SECONDS
            lag = loop.time() - deadline
            if lag > 0:
                self.uplink.max_lag_ms = max(self.uplink.max_lag_ms, lag * 1000)
                if lag > FRAME_SECONDS:  # late: skip ahead, never burst
                    deadline = loop.time()
            await asyncio.sleep(max(0.0, deadline - loop.time()))

    def uplink_counters(self) -> dict[str, Any]:
        return {
            "frames_last_5s": self.uplink.frames_last_5s(),
            "max_lag_ms": round(self.uplink.max_lag_ms, 1),
            "dropped_frames": self.uplink.dropped,
        }

    # ----------------------------------------------------------- teardown --
    async def stop_loops(self) -> None:
        """Teardown step 1: stop silence/primer/encoder loops and the mic."""
        self.mic_on = False
        self._pcm_q.clear()
        self._enc_q.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def stop_relay(self) -> None:
        self._stopping = True
        relay, self._relay = self._relay, None
        if relay is not None:
            relay.cancel()
            await asyncio.gather(relay, return_exceptions=True)

    def close_sockets(self) -> None:
        for endpoint in self._eps.values():
            if endpoint.transport is not None:
                endpoint.transport.close()
        for sock in self._socks.values():
            try:
                sock.close()
            except OSError:
                pass
        self._eps.clear()
        self._socks.clear()

    async def close_codecs(self) -> None:
        encoder, self._encoder = self._encoder, None
        if encoder is not None:
            try:
                result = encoder.close()
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001
                pass
        if self._decoder is not None:
            self._decoder.close()
            self._decoder = None

    def detach_tracks(self) -> None:
        self.video_hub.close()
        self.audio_out.close()

    async def close(self) -> None:
        """Full teardown of the media leg (no SIP)."""
        await self.stop_loops()
        await self.stop_relay()
        self.close_sockets()
        await self.close_codecs()
        self.detach_tracks()

    @property
    def open_socket_count(self) -> int:
        return len(self._socks)


__all__ = ["DoorMedia", "MediaSetupError", "VideoHub", "AudioFanout", "jpeg_from_keyframe"]
