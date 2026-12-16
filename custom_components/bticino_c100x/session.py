"""Monitoring session state machine, one per config entry (spec 03 §7-§8)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import Any

from .const import (
    STATE_CONNECTING,
    STATE_ENDING,
    STATE_ERROR,
    STATE_IDLE,
    STATE_STREAMING,
    safe_error_code,
)
from .media import DoorMedia, MediaSetupError, jpeg_from_keyframe
from .sdp import SdpError, negotiate, redact
from .sip import SipClient, SipDisconnected, SipError, SipNotRegistered, SipTimeout

_LOGGER = logging.getLogger(__name__)


class SessionError(Exception):
    """Start/end refused or failed; ``code`` is safe to show."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


MediaFactory = Callable[..., DoorMedia]


class MonitoringSession:
    eu_id: str | None
    last_error: str | None
    session_error: str | None

    def __init__(
        self,
        *,
        sip: Callable[[], SipClient | None],
        visible_eus: Callable[[], list[str]],
        media_factory: MediaFactory,
        on_change: Callable[[], None] | None = None,
        on_ended: Callable[[], Awaitable[None]] | None = None,
        executor: Callable[..., Awaitable[Any]] | None = None,
        first_video_timeout: float = 15.0,
        video_gap_timeout: float = 10.0,
        idle_timeout: float = 10.0,
        reregister_wait: float = 10.0,
    ) -> None:
        # Timeouts in seconds; tests inject short values.
        self.first_video_timeout, self.video_gap_timeout = first_video_timeout, video_gap_timeout
        self.idle_timeout, self.reregister_wait = idle_timeout, reregister_wait
        self._factory, self._executor = media_factory, executor
        self._sip_getter, self._visible = sip, visible_eus
        self._on_ended, self._on_change = on_ended, on_change

        self.state, self.viewers = STATE_IDLE, 0
        self.eu_id = self.last_error = self.session_error = None
        self.media: DoorMedia | None = None
        self.audio_codec: tuple[str, int] | None = None  # (name, payload type)
        self.talkback_kind = "none"
        self._sip: SipClient | None = None
        self._sip_generation = 0
        self._lock = asyncio.Lock()
        self._setup: asyncio.Task | None = None
        self._teardown: asyncio.Task | None = None
        self._timers: dict[str, asyncio.Task] = {}
        self._ready = asyncio.Event()
        self._last_keyframe: Any = None
        self._jpeg: bytes | None = None
        self._jpeg_src: Any = None
        self._bg: set[asyncio.Task] = set()

    def _background(self, coro: Awaitable[Any]) -> None:
        task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def async_close(self) -> None:
        """End any session and wait for background work (unload)."""
        await self.end()
        if self._bg:
            await asyncio.gather(*list(self._bg), return_exceptions=True)
        for name in list(self._timers):
            self._cancel_timer(name)

    # ---------------------------------------------------------- helpers --
    @property
    def active(self) -> bool:
        return self.state in (STATE_CONNECTING, STATE_STREAMING)

    @property
    def mic_on(self) -> bool:
        return bool(self.media and self.media.mic_on)

    def _set_state(self, state: str) -> None:
        if state != self.state:
            _LOGGER.info("Monitoring session: %s -> %s", self.state, state)
            self.state = state
            if state == STATE_STREAMING:
                self._ready.set()
            else:
                self._ready.clear()
        self._notify()

    def _notify(self) -> None:
        if self._on_change:
            self._on_change()

    def _timer(self, name: str, delay: float, action: Callable[[], Awaitable[Any]]) -> None:
        self._cancel_timer(name)

        async def _run() -> None:
            await asyncio.sleep(delay)
            self._timers.pop(name, None)
            await action()

        self._timers[name] = asyncio.get_running_loop().create_task(_run())

    def _cancel_timer(self, name: str) -> None:
        task = self._timers.pop(name, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    # ------------------------------------------------------------ start --
    async def start(self, eu_id: str) -> None:
        if self._teardown is not None:
            await asyncio.shield(self._teardown)
        async with self._lock:
            if self.state not in (STATE_IDLE, STATE_ERROR):
                raise SessionError("session_active")
            if eu_id not in self._visible():
                raise SessionError("unknown_camera")
            sip = self._sip_getter()
            if sip is None:
                raise SessionError("sip_disconnected")
            self._sip = sip
            self._sip_generation = sip.generation
            self.eu_id = eu_id
            self.session_error = None
            self.audio_codec = None
            self.talkback_kind = "none"
            self._set_state(STATE_CONNECTING)
            self._setup = asyncio.get_running_loop().create_task(self._run_setup(eu_id))
        try:
            await asyncio.shield(self._setup)
        except asyncio.CancelledError:
            if self._setup is not None and not self._setup.done():
                await self._shutdown(send_bye=True, final=STATE_IDLE, error=None)
            raise

    async def _run_setup(self, eu_id: str) -> None:
        try:
            await self._negotiate(eu_id)
        except asyncio.CancelledError:
            raise
        except SessionError as err:
            await self._fail(err.code, from_setup=True)
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected monitoring setup failure")
            await self._fail("internal", from_setup=True)
            raise SessionError("internal") from None

    async def _negotiate(self, eu_id: str) -> None:
        sip = self._sip
        assert sip is not None
        media = self._factory(
            eu_id,
            on_first_video=self._first_video,
            on_relay_exit=self._relay_exit,
        )
        self.media = media
        try:
            offer = await media.prepare()
        except MediaSetupError as err:
            raise SessionError(err.code) from None
        except OSError:
            raise SessionError("internal") from None
        _LOGGER.debug("Monitoring offer prepared:\n%s", redact(offer))
        try:
            try:
                answer = await sip.invite(offer)
            except (SipDisconnected, SipNotRegistered):
                _LOGGER.info("SIP link down at INVITE; waiting for re-registration")
                if not await sip.wait_registered(self.reregister_wait):
                    raise
                self._sip_generation = sip.generation
                answer = await sip.invite(offer)
        except SipTimeout:
            raise SessionError("sip_timeout") from None
        except (SipDisconnected, SipNotRegistered):
            raise SessionError("sip_disconnected") from None
        except SipError as err:
            raise SessionError(
                f"sip_rejected_{err.status}" if err.status else "sdp_invalid"
            ) from None
        _LOGGER.debug("Monitoring answer:\n%s", redact(answer))
        try:
            negotiated = negotiate(answer)
        except SdpError as err:
            _LOGGER.warning("Door answer rejected: %s", err)
            raise SessionError(err.code) from None
        _LOGGER.info("Door answer audio summary: %s", negotiated.summary)
        if negotiated.audio_codec is not None:
            self.audio_codec = (negotiated.audio_codec.name, negotiated.audio_codec.payload_type)
        self._timer("first_video", self.first_video_timeout, self._no_video)
        await media.start(negotiated)
        self.talkback_kind = media.talkback_kind
        self._notify()

    # ----------------------------------------------------------- events --
    def _first_video(self) -> None:
        if self.state != STATE_CONNECTING:
            return
        self._cancel_timer("first_video")
        self._set_state(STATE_STREAMING)
        _LOGGER.info("Monitoring session first_frame")
        self._timer("gap", 1.0, self._gap_check)
        if self.viewers == 0:
            self._timer("idle", self.idle_timeout, self._idle_end)

    async def _no_video(self) -> None:
        if self.state == STATE_CONNECTING:
            await self._fail("no_video")

    async def _gap_check(self) -> None:
        media = self.media
        if self.state != STATE_STREAMING or media is None:
            return
        last = media.last_video_at or 0.0
        if time.monotonic() - last > self.video_gap_timeout:
            await self._fail("video_timeout")
            return
        self._timer("gap", min(1.0, self.video_gap_timeout / 4), self._gap_check)

    def _relay_exit(self) -> None:
        if self.active:
            self._background(self._fail("ffmpeg_exit"))

    def remote_bye(self, call_id: str | None = None) -> None:
        if self.active:
            _LOGGER.info("Monitoring session ended by the door (remote ended)")
            self._background(self._shutdown(send_bye=False, final=STATE_IDLE, error=None))

    def sip_reconnected(self, generation: int) -> None:
        if self.active and generation != self._sip_generation:
            _LOGGER.info("SIP link replaced during monitoring; ending session")
            self.last_error = "sip_disconnected"
            self._background(self._shutdown(send_bye=True, final=STATE_IDLE, error=None))

    def viewer_joined(self) -> None:
        self.viewers += 1
        self._cancel_timer("idle")
        self._notify()

    def viewer_left(self) -> None:
        self.viewers = max(0, self.viewers - 1)
        if self.viewers == 0 and self.active:
            self._timer("idle", self.idle_timeout, self._idle_end)
        self._notify()

    async def _idle_end(self) -> None:
        if self.viewers == 0 and self.active:
            _LOGGER.info("No viewers for %s s; ending monitoring", self.idle_timeout)
            await self.end()

    async def wait_streaming(self, timeout: float) -> bool:
        if self.state == STATE_STREAMING:
            return True
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
        except TimeoutError:
            return False
        return self.state == STATE_STREAMING

    # ------------------------------------------------------------ end ----
    async def end(self) -> None:
        if self._teardown is not None:
            await asyncio.shield(self._teardown)
            return
        if self.state == STATE_ERROR:
            self.session_error = None
            self._set_state(STATE_IDLE)
            return
        if not self.active:
            return
        await self._shutdown(send_bye=True, final=STATE_IDLE, error=None, ending=True)

    async def _fail(self, code: str, from_setup: bool = False) -> None:
        safe = safe_error_code(code) or "internal"
        _LOGGER.warning("Monitoring session error: %s", safe)
        await self._shutdown(send_bye=True, final=STATE_ERROR, error=safe,
                             from_setup=from_setup)

    async def _shutdown(
        self,
        *,
        send_bye: bool,
        final: str,
        error: str | None,
        ending: bool = False,
        from_setup: bool = False,
    ) -> None:
        if self._teardown is None:
            if error is not None:
                self.last_error = error
                self.session_error = error
            elif final == STATE_IDLE:
                self.session_error = None
            if ending:
                self._set_state(STATE_ENDING)
            self._teardown = asyncio.get_running_loop().create_task(
                self._do_teardown(send_bye, final, from_setup)
            )
        await asyncio.shield(self._teardown)

    async def _do_teardown(self, send_bye: bool, final: str, from_setup: bool) -> None:
        try:
            for name in list(self._timers):
                self._cancel_timer(name)
            setup = self._setup
            self._setup = None
            if setup is not None and not from_setup and not setup.done():
                setup.cancel()
                await asyncio.gather(setup, return_exceptions=True)
            media, self.media = self.media, None
            if media is not None:
                await media.stop_loops()  # 1. silence, primers, mic
            if self._on_ended is not None:
                try:
                    await self._on_ended()  # closes the browser mic uplink
                except Exception:  # noqa: BLE001
                    _LOGGER.debug("Uplink close during teardown failed")
            sip = self._sip
            if sip is not None:
                if send_bye and sip.dialog is not None:
                    await sip.bye()  # 2.
                else:
                    sip.forget_dialog()
            if media is not None:
                await media.stop_relay()  # 3. media pipeline
                media.close_sockets()  # 4.
                await media.close_codecs()  # 5.
                if media.video_hub.last_keyframe is not None:
                    self._last_keyframe = media.video_hub.last_keyframe
                media.detach_tracks()  # 7. (6: no key files on disk)
            self.viewers = 0
            self._set_state(final)
        finally:
            self._teardown = None

    # ------------------------------------------------------------ mic ----
    async def set_mic(self, enabled: bool) -> None:
        async with self._lock:
            if self.media is not None:
                self.media.set_mic(enabled)
        self._notify()

    def push_mic_pcm(self, pcm: bytes) -> None:
        if self.media is not None:
            self.media.push_mic_pcm(pcm)

    @property
    def uplink_rate(self) -> int:
        return self.media.uplink_rate if self.media else 8000

    # -------------------------------------------------------- snapshot ---
    async def snapshot(self) -> bytes | None:
        keyframe = None
        if self.media is not None:
            keyframe = self.media.video_hub.last_keyframe
        keyframe = keyframe or self._last_keyframe
        if keyframe is None:
            return self._jpeg
        if keyframe is not self._jpeg_src and self._executor is not None:
            jpeg = await self._executor(jpeg_from_keyframe, keyframe.data)
            if jpeg:
                self._jpeg, self._jpeg_src = jpeg, keyframe
        return self._jpeg
