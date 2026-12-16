"""SIP message model, stream framing and digest helper (RFC 3261 / RFC 7616 MD5)."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import re
import secrets

CRLF = "\r\n"
_COMPACT = {
    "i": "call-id",
    "l": "content-length",
    "f": "from",
    "t": "to",
    "v": "via",
    "m": "contact",
    "c": "content-type",
}


def canonical(name: str) -> str:
    low = name.strip().lower()
    return _COMPACT.get(low, low)


def random_hex(nbytes: int = 8) -> str:
    return secrets.token_hex(nbytes)


def new_branch() -> str:
    return "z9hG4bK" + secrets.token_hex(10)


@dataclass(slots=True)
class SipMessage:
    start_line: str
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    # -- classification
    @property
    def is_response(self) -> bool:
        return self.start_line.startswith("SIP/2.0 ")

    @property
    def status(self) -> int:
        try:
            return int(self.start_line.split(" ", 2)[1])
        except (IndexError, ValueError):
            return 0

    @property
    def method(self) -> str:
        return "" if self.is_response else self.start_line.split(" ", 1)[0].upper()

    @property
    def uri(self) -> str:
        parts = self.start_line.split(" ")
        return parts[1] if len(parts) > 1 and not self.is_response else ""

    # -- headers
    def get(self, name: str, default: str | None = None) -> str | None:
        want = canonical(name)
        for key, value in self.headers:
            if canonical(key) == want:
                return value
        return default

    def get_all(self, name: str) -> list[str]:
        want = canonical(name)
        return [value for key, value in self.headers if canonical(key) == want]

    @property
    def call_id(self) -> str:
        return self.get("call-id", "") or ""

    @property
    def cseq(self) -> tuple[int, str]:
        raw = (self.get("cseq", "") or "").split()
        try:
            return int(raw[0]), raw[1].upper()
        except (IndexError, ValueError):
            return 0, ""

    @property
    def text_body(self) -> str:
        return self.body.decode("utf-8", "replace")

    def encode(self) -> bytes:
        lines = [self.start_line]
        lines.extend(f"{k}: {v}" for k, v in self.headers if canonical(k) != "content-length")
        lines.append(f"Content-Length: {len(self.body)}")
        return (CRLF.join(lines) + CRLF + CRLF).encode("utf-8") + self.body


def parse_message(head: bytes, body: bytes) -> SipMessage:
    text = head.decode("utf-8", "replace")
    raw_lines = text.split("\r\n")
    start, rest = raw_lines[0], raw_lines[1:]
    headers: list[tuple[str, str]] = []
    for line in rest:
        if not line:
            continue
        if line[0] in " \t" and headers:  # folded continuation
            name, value = headers[-1]
            headers[-1] = (name, value + " " + line.strip())
            continue
        name, sep, value = line.partition(":")
        if sep:
            headers.append((name.strip(), value.strip()))
    return SipMessage(start, headers, body)


class StreamFramer:
    """Splits a TLS byte stream into SIP messages and CRLF keepalives."""

    PING = "ping"
    PONG = "pong"

    def __init__(self) -> None:
        self._buf = bytearray()

    def feed(self, data: bytes) -> list[SipMessage | str]:
        self._buf += data
        out: list[SipMessage | str] = []
        while self._buf:
            if self._buf.startswith(b"\r\n\r\n"):
                del self._buf[:4]
                out.append(self.PING)
                continue
            if self._buf.startswith(b"\r\n"):
                if len(self._buf) == 2:
                    break  # could be the first half of a ping; wait for more
                del self._buf[:2]
                out.append(self.PONG)
                continue
            end = self._buf.find(b"\r\n\r\n")
            if end < 0:
                break
            head = bytes(self._buf[:end])
            msg = parse_message(head, b"")
            try:
                length = int(msg.get("content-length", "0") or 0)
            except ValueError:
                length = 0
            total = end + 4 + length
            if len(self._buf) < total:
                break
            msg.body = bytes(self._buf[end + 4 : total])
            del self._buf[:total]
            out.append(msg)
        return out


# -- header value helpers ---------------------------------------------------

_PARAM_RE = re.compile(r'([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|([^,\s]+))')


def parse_auth_params(value: str) -> dict[str, str]:
    _, _, params = value.partition(" ")
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3))
            for m in _PARAM_RE.finditer(params)}


def tag_of(header: str | None) -> str | None:
    if not header:
        return None
    hit = re.search(r";\s*tag=([^;>\s]+)", header.split(">", 1)[-1] if ">" in header else header)
    return hit.group(1) if hit else None


def uri_of(header: str) -> str:
    if "<" in header:
        return header.split("<", 1)[1].split(">", 1)[0]
    return header.split(";", 1)[0].strip()


def split_header_list(values: list[str]) -> list[str]:
    """Split comma-joined header entries, ignoring commas inside <...>."""
    items: list[str] = []
    for value in values:
        depth, start = 0, 0
        for idx, char in enumerate(value):
            if char == "<":
                depth += 1
            elif char == ">":
                depth -= 1
            elif char == "," and depth == 0:
                items.append(value[start:idx].strip())
                start = idx + 1
        tail = value[start:].strip()
        if tail:
            items.append(tail)
    return items


def _md5(text: str) -> str:
    return hashlib.md5(text.encode("utf-8"), usedforsecurity=False).hexdigest()


def digest_authorization(
    challenge: str,
    *,
    method: str,
    uri: str,
    username: str,
    password: str,
    default_realm: str,
    nc: int,
    cnonce: str | None = None,
) -> str:
    """Build the Authorization header value answering an MD5 digest challenge."""
    params = parse_auth_params(challenge)
    realm = params.get("realm") or default_realm
    nonce = params.get("nonce", "")
    offered = [q.strip() for q in (params.get("qop") or "auth").split(",") if q.strip()]
    qop = offered[0] if offered else "auth"
    cnonce = cnonce or random_hex(8)
    count = f"{nc:08x}"
    ha1 = _md5(f"{username}:{realm}:{password}")
    ha2 = _md5(f"{method}:{uri}")
    response = _md5(f"{ha1}:{nonce}:{count}:{cnonce}:{qop}:{ha2}")
    parts = [
        f'username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri}"',
        f'response="{response}"',
        "algorithm=MD5",
        f"qop={qop}",
        f"nc={count}",
        f'cnonce="{cnonce}"',
    ]
    if "opaque" in params:
        parts.append(f'opaque="{params["opaque"]}"')
    return "Digest " + ", ".join(parts)
