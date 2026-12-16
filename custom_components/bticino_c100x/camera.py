"""Camera entity per external unit, streamed with native WebRTC (spec 04 §1)."""

from __future__ import annotations

import logging

from homeassistant.components.camera import (
    Camera,
    CameraEntityFeature,
    WebRTCAnswer,
    WebRTCError,
    WebRTCSendMessage,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from webrtc_models import RTCIceCandidateInit

from .const import STATE_STREAMING
from .entity import C100xEntity
from .hub import C100xHub
from .webrtc import WebRtcError

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    hub: C100xHub = entry.runtime_data
    units = hub.topology.external_units
    async_add_entities(
        DoorCamera(
            hub,
            f"{entry.entry_id}-{unit.module_id}-camera",
            "Front door" if len(units) == 1 else (unit.name or f"Front door {i}"),
            unit.module_id,
        )
        for i, unit in enumerate(units, start=1)
    )


class DoorCamera(C100xEntity, Camera):
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_brand = "BTicino"
    needs_sip = True

    def __init__(self, hub: C100xHub, unique_id: str, name: str, eu_id: str) -> None:
        Camera.__init__(self)
        C100xEntity.__init__(self, hub, unique_id, name)
        self._eu_id = eu_id
        self._attr_model = "Classe 100X"

    @property
    def is_streaming(self) -> bool:
        session = self.hub.session
        return session.state == STATE_STREAMING and session.eu_id == self._eu_id

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Last decoded frame; never starts a call."""
        return await self.hub.session.snapshot()

    async def async_handle_async_webrtc_offer(
        self, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        try:
            await self.hub.viewers.handle_offer(
                self._eu_id, offer_sdp, session_id,
                lambda sdp: send_message(WebRTCAnswer(answer=sdp)),
            )
        except WebRtcError as err:
            _LOGGER.info("WebRTC offer for the door camera failed: %s", err.code)
            send_message(WebRTCError(code=err.code, message=err.code))

    async def async_on_webrtc_candidate(
        self, session_id: str, candidate: RTCIceCandidateInit
    ) -> None:
        await self.hub.viewers.add_candidate(
            session_id, candidate.candidate, candidate.sdp_mid, candidate.sdp_m_line_index
        )

    def close_webrtc_session(self, session_id: str) -> None:
        self.hass.async_create_task(self.hub.viewers.close_session(session_id))
