"""ICE server lists for the browser and the aiortc peers (spec 04 §3-§4)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

BROWSER_STUN_URLS: tuple[str, ...] = (
    "stun:stun.cloudflare.com:3478",
    "stun:stun.cloudflare.com:53",
    "stun:stun.linphone.org:3478",
)
AIORTC_STUN_URL = "stun:stun.linphone.org:3478"


def _as_url_list(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    return [u for u in raw if isinstance(u, str) and u.startswith(("turn:", "turns:"))]


def turn_servers_from_cloudflare(payload: Any) -> list[dict[str, Any]]:
    """Pick the usable TURN entries out of a Cloudflare generate-ice-servers reply.

    STUN-only entries are dropped (the STUN list is fixed elsewhere); each kept
    entry has ``urls`` (list of turn:/turns: URLs), ``username`` and ``credential``.
    """
    if not isinstance(payload, Mapping):
        return []
    entries = payload.get("iceServers")
    if isinstance(entries, Mapping):
        entries = [entries]
    if not isinstance(entries, list):
        return []
    found: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        user, secret = entry.get("username"), entry.get("credential")
        urls = _as_url_list(entry.get("urls"))
        if urls and isinstance(user, str) and user and isinstance(secret, str) and secret:
            found.append({"urls": urls, "username": user, "credential": secret})
    return found


def aiortc_configuration(turn_servers: Iterable[Any]) -> Any:
    """Build the aiortc RTCConfiguration for one server-side peer.

    With TURN: only the TURN servers (no STUN, so gathering is not held up by
    blocked STUN). Without TURN: the single linphone STUN server. The transport
    policy is always "all" so host candidates are kept.
    """
    from aiortc import RTCConfiguration, RTCIceServer  # noqa: PLC0415
    from aiortc.rtcconfiguration import RTCIceTransportPolicy  # noqa: PLC0415

    policy = RTCIceTransportPolicy.ALL  # never relay-only: LAN viewing must keep working

    relays: list[RTCIceServer] = []
    for item in turn_servers:
        if isinstance(item, Mapping):
            urls, user, cred = item.get("urls"), item.get("username"), item.get("credential")
        else:
            urls = getattr(item, "urls", None)
            user = getattr(item, "username", None)
            cred = getattr(item, "credential", None)
        if urls:
            relays.append(RTCIceServer(urls=urls, username=user, credential=cred))
    if relays:
        return RTCConfiguration(iceServers=relays, iceTransportPolicy=policy)
    return RTCConfiguration(
        iceServers=[RTCIceServer(urls=AIORTC_STUN_URL)], iceTransportPolicy=policy
    )
