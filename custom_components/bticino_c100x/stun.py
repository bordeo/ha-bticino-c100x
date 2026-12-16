"""Just enough RFC 5389 STUN for NAT mapping, primers and the media responder."""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import struct

MAGIC = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_SUCCESS = 0x0101
ATTR_MAPPED = 0x0001
ATTR_XOR_MAPPED = 0x0020
STUN_SERVER = ("stun.linphone.org", 3478)


def binding_request(txid: bytes | None = None) -> tuple[bytes, bytes]:
    """Return (packet, transaction id): 20-byte header, no attributes."""
    tid = txid or os.urandom(12)
    return struct.pack("!HHI", BINDING_REQUEST, 0, MAGIC) + tid, tid


def is_stun(packet: bytes) -> bool:
    return (
        len(packet) >= 20
        and packet[0] < 4
        and struct.unpack_from("!I", packet, 4)[0] == MAGIC
    )


def is_rtp_or_rtcp(packet: bytes) -> bool:
    return len(packet) >= 12 and 128 <= packet[0] <= 191


def _xor_address(ip: str, port: int) -> bytes:
    addr = ipaddress.ip_address(ip)
    xport = port ^ (MAGIC >> 16)
    if addr.version == 4:
        xip = int(addr) ^ MAGIC
        return struct.pack("!BBHI", 0, 1, xport, xip)
    raise ValueError("only IPv4 is used on the media path")


def binding_success(txid: bytes, sender: tuple[str, int]) -> bytes:
    value = _xor_address(sender[0], sender[1])
    attr = struct.pack("!HH", ATTR_XOR_MAPPED, len(value)) + value
    return struct.pack("!HHI", BINDING_SUCCESS, len(attr), MAGIC) + txid + attr


def parse_mapped_address(packet: bytes, txid: bytes | None = None) -> tuple[str, int] | None:
    """Read XOR-MAPPED-ADDRESS (or MAPPED-ADDRESS) from a Binding Success."""
    if len(packet) < 20:
        return None
    msg_type, length, cookie = struct.unpack_from("!HHI", packet, 0)
    if msg_type != BINDING_SUCCESS or cookie != MAGIC:
        return None
    if txid is not None and packet[8:20] != txid:
        return None
    pos, end = 20, min(len(packet), 20 + length)
    plain: tuple[str, int] | None = None
    while pos + 4 <= end:
        atype, alen = struct.unpack_from("!HH", packet, pos)
        value = packet[pos + 4 : pos + 4 + alen]
        if atype in (ATTR_XOR_MAPPED, ATTR_MAPPED) and len(value) >= 8 and value[1] == 1:
            port = struct.unpack_from("!H", value, 2)[0]
            raw_ip = struct.unpack_from("!I", value, 4)[0]
            if atype == ATTR_XOR_MAPPED:
                port ^= MAGIC >> 16
                raw_ip ^= MAGIC
                return str(ipaddress.IPv4Address(raw_ip)), port
            plain = (str(ipaddress.IPv4Address(raw_ip)), port)
        pos += 4 + ((alen + 3) & ~3)
    return plain


class StunError(Exception):
    """No usable mapping from the STUN server."""


async def query_mapping(
    sock: socket.socket,
    server: tuple[str, int] = STUN_SERVER,
    *,
    attempts: int = 3,
    timeout: float = 1.0,
) -> tuple[str, int]:
    """Send Binding Requests from a non-blocking UDP socket and return the mapping.

    Used before the socket is handed to its datagram transport.
    """
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(server[0], server[1], family=socket.AF_INET,
                                   type=socket.SOCK_DGRAM)
    target = infos[0][4]
    for _ in range(attempts):
        packet, txid = binding_request()
        await loop.sock_sendto(sock, packet, target)
        try:
            deadline = loop.time() + timeout
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                data, _ = await asyncio.wait_for(loop.sock_recvfrom(sock, 2048), remaining)
                mapped = parse_mapped_address(data, txid)
                if mapped:
                    return mapped
        except TimeoutError:
            continue
    raise StunError("stun_failed")
