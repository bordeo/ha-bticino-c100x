"""Per-entry runtime: cloud, certificate, SIP, session, ring handling."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timedelta
import logging
from pathlib import Path
import shutil
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import api as cloud
from .auth import AuthError, TokenManager, TokenSet
from .certificate import CertPaths, needs_renewal, provision, stored_expiry
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_AUDIO_GAIN_DB,
    CONF_GATEWAY_ID,
    CONF_HOME_ID,
    CONF_LOCK_IDS,
    CONF_REFRESH_TOKEN,
    CONF_TOKEN_EXPIRES_AT,
    DEFAULT_AUDIO_GAIN_DB,
    DOMAIN,
    EVENT_RING,
    RING_MEMORY,
    RING_WINDOW_SECONDS,
    STORAGE_VERSION,
    signal_update,
)
from .media import DoorMedia
from .session import MonitoringSession
from .sip import STATE_DISCONNECTED, SipCallbacks, SipClient, SipError
from .webrtc import MicUplink, ViewerPeers

_LOGGER = logging.getLogger(__name__)

REGISTER_WAIT_AT_SETUP = 15.0


def signal_ring(entry_id: str) -> str:
    return f"{DOMAIN}_ring_{entry_id}"


def cert_folder(hass: HomeAssistant, entry_id: str) -> Path:
    return Path(hass.config.path(".storage", DOMAIN, entry_id))


class C100xHub:
    """Everything one config entry needs at runtime."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.paths = CertPaths(cert_folder(hass, entry.entry_id))
        self.tokens: TokenManager | None = None
        self.api: cloud.LegrandApi | None = None
        self.topology = cloud.Topology(gateway_id=entry.data.get(CONF_GATEWAY_ID))
        self.client_id: str | None = None
        self.user_oid: str | None = None
        self.sip: SipClient | None = None
        self.sip_state = STATE_DISCONNECTED
        self.cert_expiry: datetime | None = None
        self.last_ring: datetime | None = None
        self.ringing = False
        self._seen_calls: deque[str] = deque(maxlen=RING_MEMORY)
        self._ring_off: CALLBACK_TYPE | None = None
        self._unsubs: list[CALLBACK_TYPE] = []
        self._cert_lock = asyncio.Lock()
        self.session = MonitoringSession(
            sip=lambda: self.sip,
            visible_eus=lambda: [m.module_id for m in self.topology.external_units],
            media_factory=self._make_media,
            on_change=self.notify,
            on_ended=self._close_uplink,
            executor=hass.async_add_executor_job,
        )
        self.viewers = ViewerPeers(self.session, self.turn_servers)
        self.mic = MicUplink(self.session, self.turn_servers, on_change=self.notify)

    # ------------------------------------------------------------ helpers --
    @property
    def gateway_id(self) -> str:
        return str(self.entry.data.get(CONF_GATEWAY_ID) or self.topology.gateway_id or "")

    @property
    def selected_lock_ids(self) -> list[str]:
        chosen = self.entry.options.get(CONF_LOCK_IDS, self.entry.data.get(CONF_LOCK_IDS, []))
        visible = {m.module_id for m in self.topology.locks}
        return [lock for lock in chosen if lock in visible]

    @property
    def registered(self) -> bool:
        return bool(self.sip and self.sip.registered)

    @callback
    def notify(self) -> None:
        async_dispatcher_send(self.hass, signal_update(self.entry.entry_id))

    def turn_servers(self) -> list[Any]:
        turn = self.hass.data.get(DOMAIN, {}).get("turn")
        return list(turn.ice_servers()) if turn is not None else []

    def _make_media(self, eu_id: str, **callbacks: Any) -> DoorMedia:
        gain = float(self.entry.options.get(CONF_AUDIO_GAIN_DB, DEFAULT_AUDIO_GAIN_DB))
        ffmpeg = None
        ffmpeg_mgr = self.hass.data.get("ffmpeg")
        if ffmpeg_mgr is not None:
            ffmpeg = getattr(ffmpeg_mgr, "binary", None)
        return DoorMedia(eu_id, gain_db=gain, ffmpeg_path=ffmpeg, **callbacks)

    async def _close_uplink(self) -> None:
        await self.mic.close_uplink()

    async def _save_tokens(self, tokens: TokenSet) -> None:
        data = {
            **self.entry.data,
            CONF_ACCESS_TOKEN: tokens.access_token,
            CONF_REFRESH_TOKEN: tokens.refresh_token,
            CONF_TOKEN_EXPIRES_AT: tokens.expires_at,
        }
        self.hass.config_entries.async_update_entry(self.entry, data=data)

    # -------------------------------------------------------------- setup --
    async def async_setup(self) -> None:
        data = self.entry.data
        restored = None
        if data.get(CONF_ACCESS_TOKEN):
            restored = TokenSet(
                data[CONF_ACCESS_TOKEN],
                data.get(CONF_REFRESH_TOKEN),
                float(data.get(CONF_TOKEN_EXPIRES_AT) or 0),
            )
        self.tokens = TokenManager(
            data[CONF_USERNAME], data[CONF_PASSWORD], restored, self._save_tokens
        )
        self.api = cloud.LegrandApi(
            async_get_clientsession(self.hass), self.tokens.async_access_token
        )
        try:
            self.user_oid = await self.tokens.async_user_oid()
            modules = await self.api.modules(data[CONF_HOME_ID])
            self.topology = cloud.build_topology(modules)
            if not self.topology.gateway_id:
                self.topology.gateway_id = data.get(CONF_GATEWAY_ID)
            stored = await self.store.async_load() or {}
            self.client_id = stored.get("client_id")
            if not self.client_id:
                self.client_id = cloud.new_client_id()
                await self.store.async_save({**stored, "client_id": self.client_id})
            account = await cloud.ensure_sip_account(
                self.api, self.gateway_id, self.client_id, self.user_oid
            )
            await self.async_check_certificate(force=False)
        except AuthError as err:
            if err.is_invalid_credentials:
                raise ConfigEntryAuthFailed("credentials_rejected") from err
            raise ConfigEntryNotReady(f"cloud login failed ({err.reason_code})") from err
        except cloud.ApiError as err:
            raise ConfigEntryNotReady(
                f"cloud API failed ({err.reason}, status {err.status})"
            ) from err
        _LOGGER.info(
            "Topology: %s lock(s), %s external unit(s), %s staircase relay(s)",
            len(self.topology.locks),
            len(self.topology.external_units),
            len(self.topology.staircases),
        )
        self.sip = SipClient(
            account,
            self.paths,
            callbacks=SipCallbacks(
                on_state=self._sip_state_changed,
                on_ring=self.handle_ring,
                on_remote_bye=self.session.remote_bye,
                on_reconnected=self.session.sip_reconnected,
                on_rejected=self._reprovision_after_rejection,
                on_fatal=self._sip_fatal,
            ),
        )
        self.sip.start()
        if not await self.sip.wait_registered(REGISTER_WAIT_AT_SETUP):
            _LOGGER.warning("SIP not registered yet; it keeps retrying in the background")
        self._unsubs.append(
            async_track_time_interval(self.hass, self._daily_check, timedelta(days=1))
        )

    async def async_check_certificate(self, force: bool) -> None:
        """Provision the client certificate when missing, near expiry or forced."""
        async with self._cert_lock:
            expiry = await self.hass.async_add_executor_job(stored_expiry, self.paths)
            if not force and not needs_renewal(expiry):
                self.cert_expiry = expiry
                return
            assert self.api is not None and self.tokens is not None
            plant = await self.api.plant(self.entry.data[CONF_HOME_ID])
            self.cert_expiry = await provision(
                self.hass.async_add_executor_job,
                async_get_clientsession(self.hass),
                self.api,
                self.paths,
                client_id=self.client_id or "",
                user_oid=self.user_oid or await self.tokens.async_user_oid(),
                gateway_id=self.gateway_id,
                plant=plant,
            )
            self.notify()

    async def _daily_check(self, _now: datetime) -> None:
        try:
            await self.async_check_certificate(force=False)
        except (AuthError, cloud.ApiError) as err:
            _LOGGER.warning("Daily certificate check failed: %s", type(err).__name__)
            self._maybe_reauth(err)

    def _maybe_reauth(self, err: Exception) -> None:
        if isinstance(err, AuthError) and err.is_invalid_credentials:
            self.entry.async_start_reauth(self.hass)

    async def _reprovision_after_rejection(self) -> bool:
        try:
            await self.async_check_certificate(force=True)
        except (AuthError, cloud.ApiError) as err:
            self._maybe_reauth(err)
            return False
        return True

    @callback
    def _sip_fatal(self) -> None:
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            f"sip_rejected_{self.entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="sip_rejected",
        )

    @callback
    def _sip_state_changed(self, state: str) -> None:
        self.sip_state = state
        self.notify()

    # --------------------------------------------------------------- ring --
    @callback
    def handle_ring(self, call_id: str) -> None:
        if call_id in self._seen_calls:
            return
        self._seen_calls.append(call_id)
        if self.ringing:
            _LOGGER.debug("Ring debounced (same visitor)")
            return
        self.last_ring = dt_util.utcnow()
        self.ringing = True
        self._ring_off = async_call_later(self.hass, RING_WINDOW_SECONDS, self._ring_done)
        async_dispatcher_send(self.hass, signal_ring(self.entry.entry_id))
        self.hass.bus.async_fire(
            EVENT_RING, {"gateway_id": self.gateway_id, "call_id": call_id}
        )
        self.notify()

    @callback
    def _ring_done(self, _now: Any) -> None:
        self._ring_off = None
        self.ringing = False
        self.notify()

    # ---------------------------------------------------------- actions --
    async def open_door(self, lock_id: str) -> None:
        if self.sip is None:
            raise SipError("not registered")
        await self.sip.open_door(lock_id)

    async def pulse_staircase(self, relay_id: str) -> None:
        """Pulse a visible staircase relay once. Never retried."""
        if relay_id not in {module.module_id for module in self.topology.staircases}:
            raise SipError("staircase relay is not visible")
        if self.sip is None:
            raise SipError("not registered")
        await self.sip.pulse_staircase(relay_id)

    # ----------------------------------------------------------- unload --
    async def async_shutdown(self) -> None:
        await self.viewers.close_all()
        await self.session.async_close()
        await self.mic.close_uplink()
        if self.sip is not None:
            await self.sip.stop()
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._ring_off is not None:
            self._ring_off()
            self._ring_off = None

    def diagnostics_snapshot(self) -> dict[str, Any]:
        media = self.session.media
        return {
            "sip_registered": self.registered,
            "sip_state": self.sip_state,
            "certificate_expiry": self.cert_expiry.isoformat() if self.cert_expiry else None,
            "last_ring": self.last_ring.isoformat() if self.last_ring else None,
            "last_error": self.session.last_error,
            "session_error": self.session.session_error,
            "session_state": self.session.state,
            "lock_count": len(self.selected_lock_ids),
            "camera_count": len(self.topology.external_units),
            "microphone_enabled": self.session.mic_on,
            "talkback_encoder": self.session.talkback_kind,
            "audio_codec": (
                {"name": self.session.audio_codec[0], "payload_type": self.session.audio_codec[1]}
                if self.session.audio_codec else None
            ),
            "viewers": self.session.viewers,
            "uplink": media.uplink_counters() if media else None,
            "last_invite_status": self.sip.last_invite_status if self.sip else None,
        }


def remove_entry_files(hass: HomeAssistant, entry_id: str) -> None:
    shutil.rmtree(cert_folder(hass, entry_id), ignore_errors=True)
