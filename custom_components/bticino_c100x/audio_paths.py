"""Door-side audio helpers: G.711, Speex decoding, downlink decoders, uplink encoders.

Speex encoders and gain come from Alex's ``audio_codec`` module; this file adds
the pieces it does not cover (G.711 both ways, Speex decoding, and choosing an
uplink encoder for the negotiated codec).
"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, byref, c_int, c_short, c_void_p
import logging
from typing import Any

from . import audio_codec
from .sdp import Codec

_LOGGER = logging.getLogger(__name__)

OPUS_SILENCE = b"\xf8\xff\xfe"  # 20 ms Opus CELT frame of digital silence
ALAW_SILENCE_BYTE = 0xD5
ULAW_SILENCE_BYTE = 0xFF


# ---------------------------------------------------------------- G.711 ----
def _ulaw_encode_sample(sample: int) -> int:
    bias, clip = 0x84, 32635
    sign = 0x80 if sample < 0 else 0
    magnitude = min(-sample if sample < 0 else sample, clip) + bias
    exponent = max(magnitude.bit_length() - 8, 0)
    exponent = min(exponent, 7)
    mantissa = (magnitude >> (exponent + 3)) & 0x0F
    return ~(sign | (exponent << 4) | mantissa) & 0xFF


def _ulaw_decode_sample(code: int) -> int:
    code = ~code & 0xFF
    sign, exponent, mantissa = code & 0x80, (code >> 4) & 0x07, code & 0x0F
    value = (((mantissa << 3) + 0x84) << exponent) - 0x84
    return -value if sign else value


def _alaw_encode_sample(sample: int) -> int:
    sign = 0x00 if sample < 0 else 0x80
    magnitude = min(-sample - 1 if sample < 0 else sample, 32767) >> 3
    if magnitude < 32:
        code = magnitude >> 1
    else:
        exponent = magnitude.bit_length() - 5
        code = (exponent << 4) | ((magnitude >> exponent) & 0x0F)
    return (sign | code) ^ 0x55


def _alaw_decode_sample(code: int) -> int:
    code ^= 0x55
    sign, exponent, mantissa = code & 0x80, (code >> 4) & 0x07, code & 0x0F
    if exponent == 0:
        value = (mantissa << 4) + 8
    else:
        value = ((mantissa << 4) + 0x108) << (exponent - 1)
    return value if sign else -value


_ULAW_DEC = [_ulaw_decode_sample(i) for i in range(256)]
_ALAW_DEC = [_alaw_decode_sample(i) for i in range(256)]


def g711_decode(payload: bytes, alaw: bool) -> bytes:
    table = _ALAW_DEC if alaw else _ULAW_DEC
    out = bytearray(len(payload) * 2)
    for i, code in enumerate(payload):
        out[2 * i : 2 * i + 2] = table[code].to_bytes(2, "little", signed=True)
    return bytes(out)


def g711_encode(pcm: bytes, alaw: bool) -> bytes:
    enc = _alaw_encode_sample if alaw else _ulaw_encode_sample
    return bytes(
        enc(int.from_bytes(pcm[i : i + 2], "little", signed=True))
        for i in range(0, len(pcm) - 1, 2)
    )


class G711Encoder:
    alive = True

    def __init__(self, alaw: bool) -> None:
        self._alaw = alaw

    def encode(self, pcm: bytes) -> bytes:
        return g711_encode(pcm, self._alaw)

    def encode_silence(self) -> bytes:
        return bytes([ALAW_SILENCE_BYTE if self._alaw else ULAW_SILENCE_BYTE]) * 160

    def close(self) -> None:
        return None


# ---------------------------------------------------------- Speex decode ----
_SPEEX_GET_FRAME_SIZE = 3
_SPEEX_SET_ENH = 0


class SpeexDecoder:
    """In-process libspeex decoder (narrowband or wideband) via ctypes."""

    def __init__(self, sample_rate: int = 8000) -> None:
        lib = audio_codec._load_libspeex()  # noqa: SLF001 - shared vendored loader
        self._lib = lib
        lib.speex_decoder_init.restype = c_void_p
        lib.speex_decoder_init.argtypes = [c_void_p]
        lib.speex_decoder_ctl.argtypes = [c_void_p, c_int, c_void_p]
        lib.speex_decode_int.argtypes = [c_void_p, c_void_p, POINTER(c_short)]
        lib.speex_decoder_destroy.argtypes = [c_void_p]
        mode = "speex_wb_mode" if sample_rate == 16000 else "speex_nb_mode"
        mode_addr = ctypes.addressof(ctypes.c_char.in_dll(lib, mode))
        self._state = lib.speex_decoder_init(mode_addr)
        if not self._state:
            raise OSError("speex_decoder_init failed")
        enh = c_int(1)
        lib.speex_decoder_ctl(self._state, _SPEEX_SET_ENH, byref(enh))
        size = c_int(0)
        lib.speex_decoder_ctl(self._state, _SPEEX_GET_FRAME_SIZE, byref(size))
        self.frame_samples = size.value or sample_rate // 50
        self._bits = audio_codec._SpeexBits()  # noqa: SLF001
        lib.speex_bits_init(byref(self._bits))

    def decode(self, payload: bytes) -> bytes:
        lib = self._lib
        buf = ctypes.create_string_buffer(payload, len(payload))
        lib.speex_bits_read_from(byref(self._bits), buf, len(payload))
        out = bytearray()
        pcm = (c_short * self.frame_samples)()
        for _ in range(8):  # at most a handful of frames per RTP packet
            if lib.speex_decode_int(self._state, byref(self._bits), pcm) != 0:
                break
            out += bytes(pcm)
            if lib.speex_bits_remaining(byref(self._bits)) < 5:
                break
        return bytes(out)

    def close(self) -> None:
        if self._state:
            self._lib.speex_bits_destroy(byref(self._bits))
            self._lib.speex_decoder_destroy(self._state)
            self._state = None


class _AvDecoder:
    """Opus (or anything PyAV knows) to s16 mono PCM."""

    def __init__(self, codec: Codec) -> None:
        import av  # noqa: PLC0415

        self._ctx = av.CodecContext.create("opus", "r")
        self._ctx.sample_rate = codec.clock_rate
        self._resampler = av.AudioResampler(format="s16", layout="mono", rate=codec.clock_rate)
        self._av = av

    def decode(self, payload: bytes) -> bytes:
        out = bytearray()
        for frame in self._ctx.decode(self._av.Packet(payload)):
            for res in self._resampler.resample(frame):
                out += bytes(res.planes[0])[: res.samples * 2]
        return bytes(out)

    def close(self) -> None:
        return None


class DownlinkDecoder:
    """Decode the door's audio payloads to s16le mono at ``rate``."""

    def __init__(self, codec: Codec) -> None:
        name = codec.name.lower()
        self.rate = codec.clock_rate
        self._impl: Any
        if name == "speex":
            self._impl = SpeexDecoder(codec.clock_rate)
        elif name in ("pcma", "pcmu"):
            self._impl = None
            self._alaw = name == "pcma"
        else:
            self._impl = _AvDecoder(codec)
            self.rate = 48000

    def decode(self, payload: bytes) -> bytes:
        if self._impl is None:
            return g711_decode(payload, self._alaw)
        return self._impl.decode(payload)

    def close(self) -> None:
        if self._impl is not None:
            self._impl.close()


# ---------------------------------------------------------- uplink side ----
async def make_uplink_encoder(codec: Codec, ffmpeg_path: str | None) -> tuple[str, Any]:
    """Return (kind, encoder) where kind is ``native``, ``ffmpeg`` or ``none``."""
    name = codec.name.lower()
    if name in ("pcma", "pcmu"):
        return "native", G711Encoder(alaw=name == "pcma")
    if name == "speex":
        try:
            return "native", audio_codec.SpeexNativeEncoder(sample_rate=codec.clock_rate)
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("In-process Speex encoder unavailable (%s)", type(err).__name__)
        path = audio_codec.resolve_ffmpeg(ffmpeg_path)
        if path:
            enc = audio_codec.SpeexFfmpegEncoder(
                ffmpeg_path=path, sample_rate=codec.clock_rate,
                payload_type=codec.payload_type,
            )
            try:
                await enc.start()
                if enc.alive:
                    return "ffmpeg", enc
            except Exception as err:  # noqa: BLE001
                _LOGGER.info("ffmpeg Speex encoder unavailable (%s)", type(err).__name__)
            await enc.close()
        return "none", None
    if name == "opus":
        try:
            return "native", audio_codec.OpusEncoder(sample_rate=48000, channels=1)
        except Exception as err:  # noqa: BLE001
            _LOGGER.info("Opus encoder unavailable (%s)", type(err).__name__)
    return "none", None


def silence_payload(codec: Codec, kind: str, encoder: Any) -> bytes:
    """One 20 ms silence payload in the negotiated codec."""
    name = codec.name.lower()
    if name == "pcma":
        return bytes([ALAW_SILENCE_BYTE]) * 160
    if name == "pcmu":
        return bytes([ULAW_SILENCE_BYTE]) * 160
    if name == "opus":
        return OPUS_SILENCE
    canned = audio_codec.speex_silence_frame(codec.clock_rate)
    if canned is not None:
        return canned
    if kind == "native" and encoder is not None:
        try:
            return encoder.encode_silence()
        except Exception:  # noqa: BLE001
            pass
    return audio_codec.SPEEX_8000_SILENCE_FRAME
