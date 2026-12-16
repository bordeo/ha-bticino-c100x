"""SDP for the door leg: the fixed offer, answer validation and key redaction."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from typing import NamedTuple
import os
import re
import secrets

SRTP_SUITE = "AES_CM_128_HMAC_SHA1_80"
SUPPORTED_AUDIO = ("opus", "speex", "pcma", "pcmu")
_STATIC_PT = {0: ("PCMU", 8000), 8: ("PCMA", 8000)}
_INLINE = re.compile(r"(inline:)[^\s|]+")


class SdpError(Exception):
    """Answer rejected; ``code`` is an allowlisted session error code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def redact(sdp: str) -> str:
    """Replace every SRTP inline key with a placeholder (safe to log)."""
    return _INLINE.sub(r"\1<redacted>", sdp)


def new_srtp_key() -> bytes:
    """30 random bytes: 16-byte master key followed by the 14-byte salt."""
    return os.urandom(30)


@dataclass(slots=True, frozen=True)
class PublicPorts:
    ip: str
    audio_rtp: int
    audio_rtcp: int
    video_rtp: int
    video_rtcp: int


def build_offer(
    eu_id: str, ports: PublicPorts, audio_key: bytes, video_key: bytes
) -> str:
    """The monitoring offer, laid out like the official app's (spec 03 §1)."""
    session_id = secrets.randbelow(2**31)
    akey = base64.b64encode(audio_key).decode("ascii")
    vkey = base64.b64encode(video_key).decode("ascii")
    ip = ports.ip
    rows = (
        "v=0",
        f"o=- {session_id} {session_id} IN IP4 {ip}",
        "s=HA C100X",
        f"c=IN IP4 {ip}",
        "t=0 0",
        f"a=DEVADDR:{eu_id}",
        f"m=audio {ports.audio_rtp} RTP/SAVP 96 97 98 8 0 101 100",
        f"a=rtcp:{ports.audio_rtcp} IN IP4 {ip}",
        "a=rtpmap:96 opus/48000/2",
        "a=fmtp:96 useinbandfec=1",
        "a=rtpmap:97 speex/16000",
        "a=rtpmap:98 speex/8000",
        "a=rtpmap:8 PCMA/8000",
        "a=rtpmap:0 PCMU/8000",
        "a=rtpmap:101 telephone-event/48000",
        "a=rtpmap:100 telephone-event/8000",
        "a=ptime:20",
        "a=sendrecv",
        f"a=crypto:1 {SRTP_SUITE} inline:{akey}",
        f"m=video {ports.video_rtp} RTP/SAVP 96",
        f"a=rtcp:{ports.video_rtcp} IN IP4 {ip}",
        "a=rtpmap:96 H264/90000",
        "a=fmtp:96 packetization-mode=1;profile-level-id=42e01f",
        "a=recvonly",
        f"a=crypto:1 {SRTP_SUITE} inline:{vkey}",
    )
    return "\r\n".join(rows) + "\r\n"


# rtpmap entry chosen for a stream (immutable): pt, encoding, rate, channels.
Codec = NamedTuple(
    "Codec", [("payload_type", int), ("name", str), ("clock_rate", int), ("channels", int)]
)
Codec.__new__.__defaults__ = (1,)


@dataclass(slots=True)
class MediaDesc:
    kind: str
    port: int
    proto: str
    payloads: list[int]
    address: str | None = None
    direction: str = "sendrecv"
    rtpmap: dict[int, tuple[str, int, int]] = field(default_factory=dict)
    fmtp: dict[int, str] = field(default_factory=dict)
    crypto: list[tuple[int, str, bytes]] = field(default_factory=list)
    has_ice: bool = False
    has_rtcp_mux: bool = False

    def srtp_key(self) -> bytes | None:
        for _tag, suite, key in self.crypto:
            if suite == SRTP_SUITE and len(key) == 30:
                return key
        return None


@dataclass(slots=True)
class Answer:
    session_address: str | None
    media: list[MediaDesc]

    def find(self, kind: str) -> MediaDesc | None:
        return next((m for m in self.media if m.kind == kind), None)


def _decode_crypto(value: str) -> tuple[int, str, bytes] | None:
    parts = value.split()
    if len(parts) < 3 or not parts[2].startswith("inline:"):
        return None
    material = parts[2][len("inline:") :].split("|", 1)[0]
    try:
        key = base64.b64decode(material + "=" * (-len(material) % 4))
        return int(parts[0]), parts[1], key
    except ValueError:
        return None


def parse_sdp(text: str) -> Answer:
    session_addr: str | None = None
    media: list[MediaDesc] = []
    session_dir = "sendrecv"
    for raw in text.splitlines():
        line = raw.strip()
        if len(line) < 2 or line[1] != "=":
            continue
        kind, value = line[0], line[2:]
        current = media[-1] if media else None
        if kind == "c":
            bits = value.split()
            addr = bits[2].split("/")[0] if len(bits) >= 3 else None
            if current is None:
                session_addr = addr
            else:
                current.address = addr
        elif kind == "m":
            bits = value.split()
            if len(bits) < 3:
                continue
            try:
                port = int(bits[1].split("/")[0])
                pts = [int(p) for p in bits[3:] if p.isdigit()]
            except ValueError:
                continue
            media.append(MediaDesc(bits[0], port, bits[2], pts, direction=session_dir))
        elif kind == "a":
            name, _, rest = value.partition(":")
            if name in ("sendrecv", "sendonly", "recvonly", "inactive"):
                if current is None:
                    session_dir = name
                else:
                    current.direction = name
            elif current is None:
                continue
            elif name == "rtpmap":
                pt, _, enc = rest.partition(" ")
                bits = enc.split("/")
                try:
                    current.rtpmap[int(pt)] = (
                        bits[0],
                        int(bits[1]) if len(bits) > 1 else 8000,
                        int(bits[2]) if len(bits) > 2 else 1,
                    )
                except ValueError:
                    pass
            elif name == "fmtp":
                pt, _, params = rest.partition(" ")
                if pt.isdigit():
                    current.fmtp[int(pt)] = params
            elif name == "crypto":
                parsed = _decode_crypto(rest)
                if parsed:
                    current.crypto.append(parsed)
            elif name.startswith("ice-"):
                current.has_ice = True
            elif name == "rtcp-mux":
                current.has_rtcp_mux = True
    return Answer(session_addr, media)


@dataclass(slots=True)
class NegotiatedMedia:
    video_address: str
    video_port: int
    video_key: bytes
    video_pt: int
    audio_address: str | None
    audio_port: int
    audio_key: bytes | None
    audio_codec: Codec | None
    summary: dict[str, object]


def _codec_for(desc: MediaDesc, pt: int) -> Codec | None:
    if pt in desc.rtpmap:
        name, rate, channels = desc.rtpmap[pt]
        return Codec(pt, name, rate, channels)
    if pt in _STATIC_PT:
        name, rate = _STATIC_PT[pt]
        return Codec(pt, name, rate)
    return None


def negotiate(answer_text: str) -> NegotiatedMedia:
    """Validate the door's answer against spec 03 §2."""
    answer = parse_sdp(answer_text)
    video = answer.find("video")
    if video is None or video.port == 0:
        raise SdpError("sdp_invalid", "answer has no usable video")
    if video.proto.upper() != "RTP/SAVP":
        raise SdpError("sdp_invalid", "video is not RTP/SAVP")
    vkey = video.srtp_key()
    if vkey is None:
        raise SdpError("sdp_invalid", "video has no supported crypto line")
    h264 = [pt for pt in video.payloads
            if (c := _codec_for(video, pt)) and c.name.upper() == "H264"]
    if not h264:
        raise SdpError("sdp_invalid", "video has no H.264 payload")
    if video.direction not in ("sendonly", "sendrecv"):
        raise SdpError("sdp_invalid", "video direction does not send")
    v_addr = video.address or answer.session_address
    if not v_addr:
        raise SdpError("sdp_invalid", "no connection address")

    audio = answer.find("audio")
    summary: dict[str, object] = {}
    a_codec: Codec | None = None
    a_key: bytes | None = None
    a_addr: str | None = None
    a_port = 0
    if audio is not None:
        summary = {
            "audio_port": audio.port,
            "payloads": list(audio.payloads),
            "rtpmap": {pt: "/".join(str(x) for x in v) for pt, v in audio.rtpmap.items()},
            "direction": audio.direction,
            "ice": audio.has_ice or video.has_ice,
            "rtcp_mux": audio.has_rtcp_mux or video.has_rtcp_mux,
        }
    if audio is not None and audio.port != 0:
        if audio.proto.upper() != "RTP/SAVP":
            raise SdpError("sdp_invalid", "audio is not RTP/SAVP")
        a_key = audio.srtp_key()
        if a_key is None:
            raise SdpError("sdp_invalid", "audio has no supported crypto line")
        for pt in audio.payloads:
            codec = _codec_for(audio, pt)
            if codec and codec.name.lower() in SUPPORTED_AUDIO:
                a_codec = codec
                break
        if a_codec is None:
            raise SdpError("unsupported_audio_codec", "no supported audio codec")
        a_addr = audio.address or answer.session_address
        a_port = audio.port
    return NegotiatedMedia(
        video_address=v_addr,
        video_port=video.port,
        video_key=vkey,
        video_pt=h264[0],
        audio_address=a_addr,
        audio_port=a_port,
        audio_key=a_key if a_codec else None,
        audio_codec=a_codec,
        summary=summary,
    )
