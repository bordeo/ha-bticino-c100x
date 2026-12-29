"""Minimal SIP-over-TLS user agent for the Classe 100X cloud proxy (spec 02)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from email.utils import formatdate
import json
import logging
import secrets
import socket
import ssl
from typing import Any

from .api import SipAccount
from .certificate import CertPaths
from .const import USER_AGENT_SIP, legrand
from .sip_message import (
    SipMessage,
    StreamFramer,
    digest_authorization,
    new_branch,
    random_hex,
    split_header_list,
    tag_of,
    uri_of,
)

_LOGGER = logging.getLogger(__name__)

LOCAL_HOSTPORT = "127.0.0.1:5060"
REGISTER_EXPIRES = 600

STATE_REGISTERED = "registered"
STATE_CONNECTING = "connecting"
STATE_DISCONNECTED = "disconnected"
STATE_ERROR = "error"


class SipError(Exception):
    """A SIP transaction ended with a non-2xx status (or a protocol problem)."""

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason if status is None else f"{reason} ({status})")
        self.reason = reason
        self.status = status


class SipTimeout(SipError):
    def __init__(self, what: str) -> None:
        super().__init__(f"{what} timed out")


class SipDisconnected(SipError):
    def __init__(self) -> None:
        super().__init__("SIP link closed")


class SipNotRegistered(SipError):
    def __init__(self) -> None:
        super().__init__("not registered")


class SipRejected(SipError):
    """Account or certificate refused (TLS alert or 403 on REGISTER)."""


@dataclass(slots=True)
class Dialog:
    call_id: str
    local_uri: str
    local_tag: str
    remote_to: str
    remote_target: str
    route_set: list[str]
    cseq: int
    generation: int


@dataclass(slots=True)
class SipTimings:
    register_interval: float = 180.0
    register_timeout: float = 15.0
    keepalive_interval: float = 30.0
    invite_timeout: float = 20.0
    bye_timeout: float = 20.0
    message_timeout: float = 20.0
    ring_busy_delay: float = 2.0
    release_reregister_wait: float = 60.0
    backoff: tuple[float, ...] = (1.0, 2.0, 5.0, 30.0)


@dataclass(slots=True)
class SipCallbacks:
    on_state: Callable[[str], None] | None = None
    on_ring: Callable[[str], None] | None = None
    on_remote_bye: Callable[[str], None] | None = None
    on_reconnected: Callable[[int], None] | None = None
    # Return True when a new certificate was provisioned (try again once).
    on_rejected: Callable[[], Awaitable[bool]] | None = None
    on_fatal: Callable[[], None] | None = None


def _alert(err: BaseException) -> bool:
    return isinstance(err, ssl.SSLError) and not isinstance(
        err, ssl.SSLCertVerificationError
    ) and "ALERT" in str(getattr(err, "reason", "") or err).upper()


class SipClient:
    """SIP user agent over mutual TLS.

    Keeps a single proxy connection with its REGISTER binding and carries no
    more than one monitoring dialog at a time.
    """

    dialog: Dialog | None
    last_invite_status: int | None

    def __init__(self, account: SipAccount, cert_paths: CertPaths, *,
                 sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
                 timings: SipTimings | None = None,
                 callbacks: SipCallbacks | None = None,
                 host: str | None = None, port: int | None = None) -> None:
        self.state, self.generation = STATE_DISCONNECTED, 0
        self.dialog = self.last_invite_status = None
        self.account, self._paths = account, cert_paths
        self.t = timings if timings is not None else SipTimings()
        self._cb = callbacks if callbacks is not None else SipCallbacks()
        self._host, self._port, self._sleep = host, port, sleep

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._pending: dict[tuple[str, int, str], asyncio.Future[SipMessage]] = {}
        self._dead: asyncio.Event = asyncio.Event()
        self._registered = asyncio.Event()
        self._closing_alert = False
        self._stopping = False
        self._supervisor: asyncio.Task | None = None
        self._conn_tasks: set[asyncio.Task] = set()
        self._ring_calls: set[str] = set()
        self._nc = 0
        self._reg_call_id = ""
        self._reg_tag = ""
        self._reg_cseq = 0
        self._invite_lock = asyncio.Lock()

    # ------------------------------------------------------------------ props
    @property
    def server_host(self) -> str:
        return self._host or legrand("SIP_SERVER")

    @property
    def server_port(self) -> int:
        return int(self._port or legrand("SIP_PORT"))

    @property
    def aor(self) -> str:
        return f"sip:{self.account.username}@{self.account.domain}"

    @property
    def door_uri(self) -> str:
        return f"sip:c100x@{self.account.domain}"

    @property
    def registered(self) -> bool:
        return self.state == STATE_REGISTERED and self._registered.is_set()

    def _set_state(self, state: str) -> None:
        if state != self.state:
            _LOGGER.info("SIP registration state: %s -> %s", self.state, state)
            self.state = state
            if self._cb.on_state:
                self._cb.on_state(state)

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self._supervisor is None:
            self._stopping = False
            self._supervisor = asyncio.get_running_loop().create_task(
                self._supervise(), name="bticino_c100x_sip"
            )

    async def stop(self) -> None:
        self._stopping = True
        task, self._supervisor = self._supervisor, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        await self._close_connection()
        self._set_state(STATE_DISCONNECTED)

    async def wait_registered(self, timeout: float) -> bool:
        if self.registered:
            return True
        try:
            await asyncio.wait_for(self._registered.wait(), timeout)
        except TimeoutError:
            return False
        return self.registered

    async def _supervise(self) -> None:
        failures = 0
        retried_rejection = False
        while not self._stopping:
            self._set_state(STATE_CONNECTING)
            try:
                await self._connect()
                await self.register()
                failures = 0
                retried_rejection = False
                self.generation += 1
                self._set_state(STATE_REGISTERED)
                self._registered.set()
                if self.generation > 1 and self._cb.on_reconnected:
                    self._cb.on_reconnected(self.generation)
                self._spawn(self._keepalive_loop())
                self._spawn(self._refresh_loop())
                await self._dead.wait()
                _LOGGER.warning("SIP link lost; reconnecting")
            except asyncio.CancelledError:
                raise
            except SipRejected:
                await self._close_connection()
                _LOGGER.warning("SIP account or certificate rejected by the proxy")
                if not retried_rejection and self._cb.on_rejected is not None:
                    retried_rejection = True
                    try:
                        renewed = await self._cb.on_rejected()
                    except Exception:  # noqa: BLE001
                        renewed = False
                    if renewed:
                        continue
                self._set_state(STATE_ERROR)
                if self._cb.on_fatal:
                    self._cb.on_fatal()
                return
            except ssl.SSLCertVerificationError:
                _LOGGER.warning("SIP proxy certificate not trusted by the stored CA")
            except (OSError, SipError, TimeoutError) as err:
                _LOGGER.warning("SIP connection attempt failed: %s", type(err).__name__)
            await self._close_connection()
            if self._stopping:
                break
            self._set_state(STATE_DISCONNECTED)
            delay = self.t.backoff[min(failures, len(self.t.backoff) - 1)]
            failures += 1
            _LOGGER.debug("SIP reconnect in %s s", delay)
            await self._sleep(delay)

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task:
        task = asyncio.get_running_loop().create_task(coro)  # type: ignore[arg-type]
        self._conn_tasks.add(task)
        task.add_done_callback(self._conn_tasks.discard)
        return task

    def _ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=str(self._paths.ca))
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        # Python 3.13 turns on strict RFC 5280 checks; a private CA such as
        # Legrand's may omit extensions those checks demand. Chain and hostname
        # verification stay on.
        ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
        ctx.load_cert_chain(str(self._paths.cert), str(self._paths.key))
        return ctx

    async def _connect(self) -> None:
        loop = asyncio.get_running_loop()
        ctx = await loop.run_in_executor(None, self._ssl_context)
        host, port = self.server_host, self.server_port
        # A fresh DNS lookup on every attempt.
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        infos.sort(key=lambda info: info[0] != socket.AF_INET)  # IPv4 first
        address = infos[0][4][0]
        self._dead = asyncio.Event()
        self._closing_alert = False
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(address, port, ssl=ctx, server_hostname=host), 20
            )
        except ssl.SSLError as err:
            if _alert(err):
                raise SipRejected("tls alert") from err
            raise
        sock = writer.get_extra_info("socket")
        if sock is not None:
            _enable_keepalive(sock)
        self._reader, self._writer = reader, writer
        self._spawn(self._read_loop(reader))
        _LOGGER.debug("SIP TLS connection established")

    async def _close_connection(self) -> None:
        for task in list(self._conn_tasks):
            task.cancel()
        for task in list(self._conn_tasks):
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._conn_tasks.clear()
        writer, self._writer, self._reader = self._writer, None, None
        self._registered.clear()
        self._fail_pending()
        if writer is not None:
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 2)
            except (OSError, TimeoutError, ssl.SSLError, asyncio.CancelledError):
                pass

    def _fail_pending(self) -> None:
        pending, self._pending = self._pending, {}
        for fut in pending.values():
            if not fut.done():
                fut.set_exception(SipDisconnected())

    def _mark_dead(self, why: str) -> None:
        if not self._dead.is_set():
            _LOGGER.debug("SIP link marked dead: %s", why)
            self._registered.clear()
            self._dead.set()
        self._fail_pending()

    # ------------------------------------------------------------------ I/O
    async def _write(self, data: bytes) -> None:
        writer = self._writer
        if writer is None:
            raise SipDisconnected()
        async with self._write_lock:
            try:
                writer.write(data)
                await writer.drain()
            except (OSError, RuntimeError, ssl.SSLError) as err:
                self._mark_dead("write error")
                raise SipDisconnected() from err

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        framer = StreamFramer()
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    self._mark_dead("eof")
                    return
                for item in framer.feed(chunk):
                    if item == StreamFramer.PING:
                        await self._write(b"\r\n")
                    elif item == StreamFramer.PONG:
                        _LOGGER.debug("SIP keepalive pong")
                    elif isinstance(item, SipMessage):
                        await self._dispatch(item)
        except asyncio.CancelledError:
            raise
        except (OSError, ssl.SSLError, SipError) as err:
            self._closing_alert = _alert(err)
            self._mark_dead(type(err).__name__)

    async def _dispatch(self, msg: SipMessage) -> None:
        if msg.is_response:
            num, method = msg.cseq
            key = (msg.call_id, num, method)
            if msg.status < 200:
                _LOGGER.debug("SIP %s provisional %s", method, msg.status)
                return
            fut = self._pending.pop(key, None)
            if fut is not None and not fut.done():
                fut.set_result(msg)
            return
        await self._handle_request(msg)

    async def _keepalive_loop(self) -> None:
        while True:
            await asyncio.sleep(self.t.keepalive_interval)
            try:
                await self._write(b"\r\n\r\n")
            except SipDisconnected:
                return

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self.t.register_interval)
            try:
                await self.register(refresh=True)
                _LOGGER.debug("SIP registration refreshed")
            except (SipError, OSError) as err:
                _LOGGER.warning("SIP registration refresh failed: %s", err.reason
                                if isinstance(err, SipError) else type(err).__name__)
                self._mark_dead("refresh failed")
                return

    # --------------------------------------------------------- transactions
    def _base_headers(
        self, method: str, uri_to: str, call_id: str, from_tag: str, cseq: int, branch: str
    ) -> list[tuple[str, str]]:
        return [
            ("Via", f"SIP/2.0/TLS {LOCAL_HOSTPORT};branch={branch};rport"),
            ("Max-Forwards", "70"),
            ("From", f"<{self.aor}>;tag={from_tag}"),
            ("To", uri_to),
            ("Call-ID", call_id),
            ("CSeq", f"{cseq} {method}"),
            ("User-Agent", USER_AGENT_SIP),
        ]

    async def _send_and_wait(
        self, msg: SipMessage, timeout: float, what: str
    ) -> SipMessage:
        num, method = msg.cseq
        key = (msg.call_id, num, method)
        fut: asyncio.Future[SipMessage] = asyncio.get_running_loop().create_future()
        self._pending[key] = fut
        try:
            await self._write(msg.encode())
            return await asyncio.wait_for(fut, timeout)
        except TimeoutError as err:
            raise SipTimeout(what) from err
        finally:
            self._pending.pop(key, None)

    async def _out_of_dialog(
        self,
        method: str,
        uri: str,
        *,
        to: str,
        call_id: str,
        from_tag: str,
        cseq: int,
        extra: list[tuple[str, str]],
        body: bytes,
        timeout: float,
    ) -> tuple[SipMessage, int]:
        """Send with one digest round; returns (final response, CSeq used)."""
        auth_header: tuple[str, str] | None = None
        for attempt in range(2):
            branch = new_branch()
            headers = self._base_headers(method, to, call_id, from_tag, cseq, branch)
            headers.append(("Date", formatdate(usegmt=True)))
            headers.extend(extra)
            if auth_header:
                headers.append(auth_header)
            req = SipMessage(f"{method} {uri} SIP/2.0", headers, body)
            resp = await self._send_and_wait(req, timeout, method)
            if method == "INVITE" and resp.status >= 300:
                await self._ack_failure(req, resp)
            if resp.status not in (401, 407):
                return resp, cseq
            if attempt == 1:
                raise SipError(f"{method} digest rejected", resp.status)
            challenge_name = "WWW-Authenticate" if resp.status == 401 else "Proxy-Authenticate"
            reply_name = "Authorization" if resp.status == 401 else "Proxy-Authorization"
            challenge = resp.get(challenge_name) or ""
            self._nc += 1
            auth_header = (
                reply_name,
                digest_authorization(
                    challenge,
                    method=method,
                    uri=uri,
                    username=self.account.username,
                    password=self.account.password,
                    default_realm=self.account.domain,
                    nc=self._nc,
                ),
            )
            cseq += 1
        raise SipError("unreachable")  # pragma: no cover

    async def _ack_failure(self, invite: SipMessage, resp: SipMessage) -> None:
        num, _ = invite.cseq
        headers = [
            ("Via", invite.get("via") or ""),
            ("Max-Forwards", "70"),
            ("From", invite.get("from") or ""),
            ("To", resp.get("to") or invite.get("to") or ""),
            ("Call-ID", invite.call_id),
            ("CSeq", f"{num} ACK"),
            ("Route", self._proxy_route()),
            ("User-Agent", USER_AGENT_SIP),
        ]
        try:
            await self._write(SipMessage(f"ACK {invite.uri} SIP/2.0", headers).encode())
        except SipDisconnected:
            pass

    def _proxy_route(self) -> str:
        return f"<sip:{self.server_host};transport=tls;lr>"

    def _contact(self) -> str:
        return f"<{self.aor};transport=tls>"

    # ------------------------------------------------------------ REGISTER
    async def register(self, refresh: bool = False) -> None:
        if not refresh or not self._reg_call_id:
            self._reg_call_id = random_hex(12)
            self._reg_tag = random_hex(6)
            self._reg_cseq = 0
        self._reg_cseq += 1
        extra = [
            ("Contact", f"<sip:{self.account.username}@{LOCAL_HOSTPORT};transport=tls>"
                        f";expires={REGISTER_EXPIRES}"),
            ("Expires", str(REGISTER_EXPIRES)),
        ]
        try:
            resp, used = await self._out_of_dialog(
                "REGISTER",
                f"sip:{self.account.domain}",
                to=f"<{self.aor}>",
                call_id=self._reg_call_id,
                from_tag=self._reg_tag,
                cseq=self._reg_cseq,
                extra=extra,
                body=b"",
                timeout=self.t.register_timeout,
            )
        except SipDisconnected:
            if self._closing_alert and not refresh:
                raise SipRejected("tls alert") from None
            raise
        self._reg_cseq = used
        if resp.status == 403:
            raise SipRejected("register forbidden", 403)
        if not 200 <= resp.status < 300:
            raise SipError("REGISTER failed", resp.status)

    # -------------------------------------------------------------- INVITE
    async def invite(self, sdp_offer: str) -> str:
        """Open the monitoring dialog; returns the SDP answer."""
        if not self.registered:
            raise SipNotRegistered()
        async with self._invite_lock:
            if self.dialog is not None:
                raise SipError("dialog already active")
            call_id, tag = random_hex(12), random_hex(6)
            generation = self.generation
            resp, cseq = await self._out_of_dialog(
                "INVITE",
                self.door_uri,
                to=f"<{self.door_uri}>",
                call_id=call_id,
                from_tag=tag,
                cseq=1,
                extra=[
                    ("Contact", self._contact()),
                    ("Route", self._proxy_route()),
                    ("Content-Type", "application/sdp"),
                    ("Accept", "application/sdp"),
                ],
                body=sdp_offer.encode(),
                timeout=self.t.invite_timeout,
            )
            self.last_invite_status = resp.status
            if resp.status >= 300:
                _LOGGER.warning("Monitoring INVITE rejected with status %s", resp.status)
                raise SipError("INVITE rejected", resp.status)
            remote_to = resp.get("to") or ""
            contact = resp.get("contact")
            routes = split_header_list(resp.get_all("record-route"))
            dialog = Dialog(
                call_id=call_id,
                local_uri=self.aor,
                local_tag=tag,
                remote_to=remote_to,
                remote_target=uri_of(contact) if contact else self.door_uri,
                route_set=list(reversed(routes)),
                cseq=cseq,
                generation=generation,
            )
            has_tag = tag_of(remote_to) is not None
            if has_tag:
                await self._send_in_dialog(dialog, "ACK", cseq)
            ctype = (resp.get("content-type") or "").split(";")[0].strip().lower()
            if not has_tag or ctype != "application/sdp" or not resp.body.strip():
                if has_tag:
                    self.dialog = dialog
                    await self.bye()
                raise SipError("INVITE answer invalid")
            self.dialog = dialog
            _LOGGER.info("Monitoring dialog established")
            return resp.text_body

    def _in_dialog_message(self, dialog: Dialog, method: str, cseq: int) -> SipMessage:
        headers = [
            ("Via", f"SIP/2.0/TLS {LOCAL_HOSTPORT};branch={new_branch()};rport"),
            ("Max-Forwards", "70"),
            ("From", f"<{dialog.local_uri}>;tag={dialog.local_tag}"),
            ("To", dialog.remote_to),
            ("Call-ID", dialog.call_id),
            ("CSeq", f"{cseq} {method}"),
        ]
        headers.extend(("Route", route) for route in dialog.route_set)
        headers.append(("Contact", self._contact()))
        headers.append(("User-Agent", USER_AGENT_SIP))
        return SipMessage(f"{method} {dialog.remote_target} SIP/2.0", headers)

    async def _send_in_dialog(self, dialog: Dialog, method: str, cseq: int) -> None:
        await self._write(self._in_dialog_message(dialog, method, cseq).encode())

    async def bye(self) -> None:
        """End our dialog; never raises for timeouts or a dead link."""
        dialog, self.dialog = self.dialog, None
        if dialog is None:
            return
        dialog.cseq += 1
        msg = self._in_dialog_message(dialog, "BYE", dialog.cseq)
        try:
            resp = await self._send_and_wait(msg, self.t.bye_timeout, "BYE")
            _LOGGER.debug("BYE answered with %s", resp.status)
        except SipError as err:
            _LOGGER.info("BYE not confirmed: %s", err.reason)

    def forget_dialog(self, call_id: str | None = None) -> None:
        if self.dialog is not None and (call_id is None or self.dialog.call_id == call_id):
            self.dialog = None

    # ------------------------------------------------------------- MESSAGE
    async def _send_release(self, lock_id: str) -> None:
        payload = {
            "jsonrpc": "2.0",
            "id": str(secrets.randbelow(2**31)),
            "method": "lock.setStatus",
            "params": [
                {"status": "open", "receiver": {"plant": {"coal": {"id": lock_id}}}}
            ],
        }
        body = json.dumps(payload, separators=(",", ":")).encode()
        resp, _ = await self._out_of_dialog(
            "MESSAGE",
            self.door_uri,
            to=f"<{self.door_uri}>",
            call_id=random_hex(12),
            from_tag=random_hex(6),
            cseq=1,
            extra=[
                ("Contact", self._contact()),
                ("Route", self._proxy_route()),
                ("Content-Type", "text/plain"),
            ],
            body=body,
            timeout=self.t.message_timeout,
        )
        if not 200 <= resp.status < 300:
            raise SipError("door release rejected", resp.status)

    async def open_door(self, lock_id: str) -> None:
        """Send one user-requested release; retry once if the link dropped."""
        if not self.registered:
            raise SipNotRegistered()
        try:
            await self._send_release(lock_id)
        except SipDisconnected:
            _LOGGER.warning("SIP link dropped during door release; waiting to retry once")
            if not await self.wait_registered(self.t.release_reregister_wait):
                raise
            await self._send_release(lock_id)
        _LOGGER.info("Door release accepted by the proxy")

    async def _send_staircase(self, relay_id: str) -> None:
        payload = {
            "jsonrpc": "2.0",
            "id": str(secrets.randbelow(2**31)),
            "method": "light.setStatus",
            "params": [
                {
                    "action": "Stairlight",
                    "status": "on",
                    "receiver": {
                        "plant": {"coal": {"id": relay_id}, "module": {"id": None}}
                    },
                }
            ],
        }
        body = json.dumps(payload, separators=(",", ":")).encode()
        resp, _ = await self._out_of_dialog(
            "MESSAGE",
            self.door_uri,
            to=f"<{self.door_uri}>",
            call_id=random_hex(12),
            from_tag=random_hex(6),
            cseq=1,
            extra=[
                ("Contact", self._contact()),
                ("Route", self._proxy_route()),
                ("Content-Type", "text/plain"),
            ],
            body=body,
            timeout=self.t.message_timeout,
        )
        if not 200 <= resp.status < 300:
            raise SipError("staircase relay rejected", resp.status)

    async def pulse_staircase(self, relay_id: str) -> None:
        """Pulse a staircase relay exactly once. Never retried.

        The relay may drive a gate, where a second pulse can stop or reverse a
        movement that is already under way.
        """
        if not self.registered:
            raise SipNotRegistered()
        await self._send_staircase(relay_id)
        _LOGGER.info("Staircase relay accepted by the proxy")

    # ------------------------------------------------------ incoming requests
    def _response(self, req: SipMessage, status: int, reason: str, add_tag: bool) -> bytes:
        headers = [("Via", v) for v in req.get_all("via")]
        to = req.get("to") or ""
        if add_tag and tag_of(to) is None:
            to = f"{to};tag={random_hex(6)}"
        headers += [
            ("From", req.get("from") or ""),
            ("To", to),
            ("Call-ID", req.call_id),
            ("CSeq", req.get("cseq") or ""),
            ("User-Agent", USER_AGENT_SIP),
        ]
        return SipMessage(f"SIP/2.0 {status} {reason}", headers).encode()

    async def _reply(self, req: SipMessage, status: int, reason: str) -> None:
        try:
            await self._write(self._response(req, status, reason, req.method == "INVITE"))
        except SipDisconnected:
            pass

    async def _handle_request(self, req: SipMessage) -> None:
        method = req.method
        if method == "ACK":
            self._ring_calls.discard(req.call_id)
            return
        if method == "INVITE":
            sender = (req.get("from") or "").casefold()
            if f"c100x@{self.account.domain}".casefold() in sender:
                # Keep one To tag for both responses of this ring.
                tagged = SipMessage(req.start_line, list(req.headers), req.body)
                to = tagged.get("to") or ""
                if tag_of(to) is None:
                    tagged.headers = [
                        (k, f"{v};tag={random_hex(6)}" if k.lower() in ("to", "t") else v)
                        for k, v in tagged.headers
                    ]
                await self._reply(tagged, 180, "Ringing")
                self._ring_calls.add(req.call_id)
                self._spawn(self._busy_later(tagged))
                _LOGGER.info("Doorbell ring received")
                if self._cb.on_ring:
                    self._cb.on_ring(req.call_id)
            else:
                await self._reply(req, 486, "Busy Here")
            return
        if method == "BYE":
            await self._reply(req, 200, "OK")
            if self.dialog is not None and self.dialog.call_id == req.call_id:
                self.dialog = None
                _LOGGER.info("Door ended the monitoring dialog")
                if self._cb.on_remote_bye:
                    self._cb.on_remote_bye(req.call_id)
            return
        if method in ("CANCEL", "OPTIONS", "MESSAGE"):
            await self._reply(req, 200, "OK")
            return
        await self._reply(req, 486, "Busy Here")

    async def _busy_later(self, req: SipMessage) -> None:
        await asyncio.sleep(self.t.ring_busy_delay)
        await self._reply(req, 486, "Busy Here")


def _enable_keepalive(sock: socket.socket) -> None:
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, name):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
    except OSError:
        pass


__all__ = sorted(
    {"Dialog", "SipClient", "SipCallbacks", "SipDisconnected", "SipError",
     "SipNotRegistered", "SipRejected", "SipTimeout", "SipTimings"}
)
