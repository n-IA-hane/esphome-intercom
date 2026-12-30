# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Shared RFC 3261 transaction timers for every SIP transport role."""

from __future__ import annotations

import asyncio

from .task_runtime import create_deferred_task
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

from . import sip


SIP_T1 = 0.5
SIP_T2 = 4.0
SIP_TIMER_B = 64 * SIP_T1
SIP_TIMER_F = 64 * SIP_T1
SIP_TIMER_H = 64 * SIP_T1

# Application default for initial outbound INVITEs, independent of Timer B.
DEFAULT_SIP_INVITE_TIMEOUT = 8
SIP_DIALOG_IDLE = 300.0


def reinvite_retry_delay(*, owns_call_id: bool) -> float:
    """Choose the RFC 3261 glare backoff in ten-millisecond units."""
    return (210 + secrets.randbelow(191) if owns_call_id else secrets.randbelow(201)) / 100

_T = TypeVar("_T")
_C = TypeVar("_C")
ResponseReader = Callable[[float | None], Awaitable[_T | None]]
AsyncSend = Callable[[], Awaitable[None]]
SyncSend = Callable[[], bool | None]
SessionRefreshSend = Callable[
    ...,
    Awaitable[sip.SipMessage | None],
]
type SipTransactionKey = tuple[str, int, str]


class ByeDelivery:
    """Release the session at the first BYE write, independently of Timer F."""

    def __init__(self) -> None:
        self._written = asyncio.get_running_loop().create_future()

    def sent(self) -> None:
        if not self._written.done():
            self._written.set_result(True)

    async def wait(self, owner: asyncio.Task) -> bool:
        # A failed send or crossed BYE can complete the owner without a write.
        await asyncio.wait((owner, self._written), return_when=asyncio.FIRST_COMPLETED)
        return self._written.done()


@dataclass(frozen=True, slots=True)
class SessionTimerDriver:
    state: sip.SipSessionTimer
    send: SessionRefreshSend
    local_role: str
    now: Callable[[], float]
    refresh_method: str = "UPDATE"
    last_media: Callable[[], float] | None = None
    request_pending: Callable[[], bool] | None = None

    def __post_init__(self) -> None:
        if self.last_media is not None and not self.state.interval and not self.state.probe_at:
            self.state.probe_at = self.now() + SIP_DIALOG_IDLE

    @property
    def deadline(self) -> float:
        if not self.state.interval:
            return self.state.probe_at
        return self.state.refresh_at if self.state.local_refresher else self.state.expiration_notice_at

    async def advance(self) -> str:
        deadline = self.deadline
        if not deadline or self.now() < deadline:
            return "waiting"
        if not self.state.interval and self.last_media is not None:
            # RFC 3261 sections 11 and 12.2.1.2. Silence, hold and
            # one-way media can prompt a check but cannot end the call.
            if self.request_pending is not None and self.request_pending():
                # Waiting behind another request cannot count as a failed probe.
                self.state.probe_at = self.now() + SIP_T2
                return "waiting"
            received = self.last_media()
            since = self.state.contact_changed_at or self.now() - SIP_DIALOG_IDLE
            self.state.contact_changed_at = 0.0
            if received and received > since:
                self.state.probe_at = received + SIP_DIALOG_IDLE
                return "waiting"
            try:
                response = await self.send("OPTIONS", extra_headers=(("Accept", "application/sdp;q=0"),))
            except ConnectionAbortedError:
                raise
            except OSError:
                response = None
            self.state.probe_at = self.now() + SIP_DIALOG_IDLE
            if (not self.state.interval and self.last_media() == received
                    and (response is None or response.status_code in {408, 481})):
                return "transport_unreachable"
            return "waiting"
        if not self.state.local_refresher:
            return "session_timer_expired"
        result = await self.refresh()
        if not self.state.interval and self.last_media is not None:
            self.state.probe_at = self.now() + SIP_DIALOG_IDLE
        return result

    async def refresh(self) -> str:
        method = self.state.refresh_method or self.refresh_method
        expiration = self.state.deadline
        interval_retry = False
        glare_retry = False
        for _attempt in range(4):
            remaining = expiration - self.now() if expiration else None
            if remaining is not None and remaining <= 0:
                return "session_timer_failed"
            try:
                async with asyncio.timeout(remaining):
                    response = await self.send(method, extra_headers=(
                        ("Supported", "timer"),
                        ("Session-Expires", f"{self.state.interval};refresher={self.local_role}"),
                    ))
            except TimeoutError:
                return "session_timer_failed"
            result = sip.apply_session_refresh_response(
                self.state,
                response,
                local_role=self.local_role,
                now=self.now(),
            )
            if result == "unsupported" and method == "UPDATE":
                method = "INVITE"
                self.state.refresh_method = method
                continue
            if result == "retry" and not interval_retry:
                interval_retry = True
                continue
            if result == "retry_later" and not glare_retry:
                glare_retry = True
                delay = reinvite_retry_delay(owns_call_id=self.local_role == "uac")
                if expiration and self.now() + delay >= expiration:
                    return "session_timer_failed"
                await asyncio.sleep(delay)
                continue
            if result == "retry_later" and expiration and self.now() < expiration:
                # Preserve the original lease after bounded glare retries.
                # Reaching it wakes the same owner, which then ends the call.
                self.state.refresh_at = expiration
                return "waiting"
            if result == "rejected" and expiration and self.now() < expiration:
                # RFC 4028: a non-terminal rejection does not revoke the
                # established lease. Retry a temporary server failure once;
                # another rejection waits for the original expiry, not a loop.
                retry_at = expiration
                if response.status_code in {500, 503} and not self.state.transient_retry_used:
                    self.state.transient_retry_used = True
                    value = response.header("Retry-After")
                    try:
                        delay = int(value.split(";", 1)[0].split(" ", 1)[0]) if value else 5
                        if delay >= 0:
                            retry_at = min(expiration, self.now() + max(1, delay))
                    except ValueError:
                        pass  # A malformed hint cannot move the live deadline.
                self.state.refresh_at = retry_at
                return "waiting"
            return "refreshed" if result == "refreshed" else "session_timer_failed"
        return "session_timer_failed"

    async def run(self) -> str:
        while deadline := self.deadline:
            await asyncio.sleep(max(0.0, deadline - self.now()))
            outcome = await self.advance()
            if outcome not in {"refreshed", "waiting"}:
                return outcome
        return "disabled"


def transaction_key(message: sip.SipMessage) -> SipTransactionKey | None:
    """Return a message transaction key, or none for malformed input."""
    try:
        cseq = sip.parse_cseq(message.header("CSeq"))
        vias = message.header_values("Via")
        branch = sip.parse_via(vias[0] if vias else "").branch
    except (TypeError, ValueError, sip.SipError):
        return None
    return cseq.method, cseq.number, branch


def matches_response(
    message: sip.SipMessage,
    *,
    method: str,
    cseq: int,
    branch: str,
) -> bool:
    key = transaction_key(message) if message.is_response else None
    return bool(
        key is not None and key == (method.upper(), int(cseq), branch) and branch
    )


def same_request_transaction(
    current: sip.SipMessage,
    previous: sip.SipMessage | None,
) -> bool:
    if previous is None or current.method != previous.method:
        return False
    key = transaction_key(current)
    previous_key = transaction_key(previous)
    return bool(
        key is not None
        and previous_key is not None
        and key[0] == current.method
        and previous_key[0] == previous.method
        and key[2]
        and key == previous_key
        and current.header("Call-ID") == previous.header("Call-ID")
        and sip.extract_tag(current.header("From")) == sip.extract_tag(previous.header("From"))
        and sip.extract_tag(current.header("To")) == sip.extract_tag(previous.header("To"))
    )


def matches_invite_error_ack(
    ack: sip.SipMessage,
    invite: sip.SipMessage,
) -> bool:
    ack_key = transaction_key(ack)
    invite_key = transaction_key(invite)
    if (
        ack.method != "ACK"
        or ack.header("Call-ID") != invite.header("Call-ID")
        or ack_key is None
        or invite_key is None
        or not ack_key[2]
        or ack_key[1] != invite_key[1]
        or invite_key[0] != "INVITE"
        or ack_key[2] != invite_key[2]
    ):
        return False
    try:
        ack_via = sip.parse_via(ack.header_values("Via")[0])
        invite_via = sip.parse_via(invite.header_values("Via")[0])
    except (IndexError, TypeError, ValueError, sip.SipError):
        return False
    return ack_via.host == invite_via.host and ack_via.port == invite_via.port


class SipClientTransaction(Generic[_T]):
    """One UAC response timer with UDP retransmission and reliable fallback."""

    def __init__(
        self,
        *,
        transport: str,
        timeout: float,
        method: str = "OPTIONS",
        t1: float = SIP_T1,
        t2: float = SIP_T2,
    ) -> None:
        if float(timeout) < 0 or float(t1) <= 0 or float(t2) < float(t1):
            raise ValueError("invalid SIP transaction timers")
        self.reliable = str(transport or "UDP").upper() in {"TCP", "TLS", "WS", "WSS"}
        self.timeout = float(timeout)
        self.method = method
        self.t1 = float(t1)
        self.t2 = float(t2)
        loop = asyncio.get_running_loop()
        self.deadline = loop.time() + self.timeout
        self.interval = self.t1
        self.next_retransmit = loop.time() + self.interval
        self.retransmissions = 0
        self._read_window: asyncio.Timeout | None = None

    @property
    def remaining(self) -> float | None:
        if self.deadline is None:
            return None
        return max(0.0, self.deadline - asyncio.get_running_loop().time())

    def reset_deadline(self, timeout: float | None) -> None:
        """Set an application wait, or remove it in INVITE proceeding state."""

        if timeout is None:
            self.deadline = None
        else:
            if float(timeout) < 0:
                raise ValueError("invalid SIP transaction timeout")
            self.timeout = float(timeout)
            self.deadline = asyncio.get_running_loop().time() + self.timeout
        if self._read_window is not None and not self._read_window.expired():
            self._read_window.reschedule(self.deadline)

    def restart_retransmissions(self) -> None:
        """Restart Timer A/E after an authenticated request is rebuilt."""

        self.interval = self.t1
        self.next_retransmit = asyncio.get_running_loop().time() + self.interval
        if self.deadline is None:
            self.reset_deadline(self.timeout)

    def wake_reader(self) -> None:
        """Let the sole response owner select a newly started transaction."""
        if self._read_window is not None and not self._read_window.expired():
            self._read_window.reschedule(asyncio.get_running_loop().time())

    async def receive(
        self,
        reader: ResponseReader[_T],
        retransmit: AsyncSend,
        *,
        retransmit_enabled: bool = True,
    ) -> _T | None:
        """Return one response, retransmitting UDP until deadline when allowed."""

        loop = asyncio.get_running_loop()
        while True:
            remaining = self.remaining
            if remaining is not None and remaining <= 0:
                return None
            read_timeout = remaining
            if not self.reliable and retransmit_enabled:
                read_timeout = min(
                    read_timeout if read_timeout is not None else float("inf"),
                    max(0.0, self.next_retransmit - loop.time()),
                )
            try:
                async with asyncio.timeout_at(
                    None if read_timeout is None else loop.time() + read_timeout
                ) as window:
                    self._read_window = window
                    response = await reader(read_timeout)
            except asyncio.TimeoutError:
                response = None
            finally:
                self._read_window = None
            if response is not None:
                return response
            if self.reliable or not retransmit_enabled or (self.deadline is not None and loop.time() >= self.deadline):
                return None
            await retransmit()
            self.retransmissions += 1
            self.interval = (self.interval * 2.0 if self.method == "INVITE"
                             else min(self.interval * 2.0, self.t2))
            self.next_retransmit = loop.time() + self.interval


class _TransactionInactive(Exception):
    """Stop a transaction whose owning dialog was retired while reading."""


async def async_run_dialog_request_transaction(
    *,
    send: Callable[[], bool | None],
    read: Callable[[float], Awaitable[tuple[sip.SipMessage, _C] | None]],
    matches: Callable[[sip.SipMessage], bool],
    active: Callable[[], bool],
    transport: str,
    timeout: float,
    method: str = "OPTIONS",
    on_request: Callable[[sip.SipMessage, _C], Awaitable[None]] | None = None,
    on_provisional: Callable[[sip.SipMessage, _C], Awaitable[None]] | None = None,
    on_final: Callable[[sip.SipMessage, _C], None] | None = None,
    on_unmatched: Callable[[sip.SipMessage, _C], None] | None = None,
    on_sent: Callable[[], None] | None = None,
) -> sip.SipMessage | None:
    """Run one owned transaction with method-specific provisional handling."""

    transaction = SipClientTransaction[tuple[sip.SipMessage, _C]](
        transport=transport,
        timeout=timeout,
        method=method,
    )

    async def receive(read_timeout: float) -> tuple[sip.SipMessage, _C] | None:
        deadline = asyncio.get_running_loop().time() + read_timeout
        while active():
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                return None
            received = await read(remaining)
            if received is None:
                return None
            message, context = received
            if message.is_request:
                if on_request is not None:
                    await on_request(message, context)
                continue
            if matches(message):
                return received
            if on_unmatched is not None:
                on_unmatched(message, context)
        return None

    async def retransmit() -> None:
        if not active():
            raise _TransactionInactive
        if send() is False:
            raise ConnectionError("SIP signaling path is unavailable")

    if not active() or send() is False:
        return None
    if on_sent is not None:
        on_sent()
    proceeding = False
    while active():
        try:
            received = await transaction.receive(
                receive,
                retransmit,
                retransmit_enabled=not (method == "INVITE" and proceeding),
            )
        except _TransactionInactive:
            return None
        if received is None:
            return None
        response, context = received
        if int(response.status_code or 0) >= 200:
            if on_final is not None:
                on_final(response, context)
            return response
        proceeding = True
        # Timer A stops in Proceeding; non-INVITE Timer E continues at T2.
        if method != "INVITE" and not transaction.reliable:
            transaction.interval = transaction.t2
            transaction.next_retransmit = asyncio.get_running_loop().time() + transaction.t2
        if on_provisional is not None:
            await on_provisional(response, context)
    return None


@dataclass(frozen=True, slots=True)
class ServerTransactionResult:
    retransmissions: int
    timed_out: bool


async def async_run_server_transaction(
    *,
    send: Callable[[], bool | None],
    active: Callable[[], bool],
    transport: str,
    timeout: float,
    t1: float = SIP_T1,
    t2: float = SIP_T2,
    retransmit_reliable: bool = False,
) -> ServerTransactionResult:
    """Run Timer G/H or a 2xx retransmit timer until ACK/state completion."""

    if float(timeout) < 0 or float(t1) <= 0 or float(t2) < float(t1):
        raise ValueError("invalid SIP server transaction timers")
    reliable = str(transport or "UDP").upper() in {"TCP", "TLS", "WS", "WSS"}
    loop = asyncio.get_running_loop()
    deadline = loop.time() + float(timeout)
    interval = float(t1)
    retransmissions = 0
    while active():
        remaining = deadline - loop.time()
        if remaining <= 0:
            return ServerTransactionResult(retransmissions, True)
        await asyncio.sleep(min(interval, remaining))
        if not active():
            return ServerTransactionResult(retransmissions, False)
        if loop.time() >= deadline:
            return ServerTransactionResult(retransmissions, True)
        if not reliable or retransmit_reliable:
            if send() is not False:
                retransmissions += 1
            interval = min(interval * 2.0, float(t2))
    return ServerTransactionResult(retransmissions, False)


class SipInvite2xxTransaction:
    """Own one INVITE 2xx retransmission timer and its matching ACK."""

    def __init__(self) -> None:
        self.request: sip.SipMessage | None = None
        self.cseq = 0
        self.retransmissions = 0
        self.task: asyncio.Task[None] | None = None

    @property
    def active(self) -> bool:
        return self.request is not None

    def cancel(self) -> None:
        task = self.task
        self.task = None
        self.request = None
        self.cseq = 0
        if task is not None and task is not asyncio.current_task():
            task.cancel()

    def acknowledge(
        self,
        request: sip.SipMessage,
        matches_dialog: Callable[[sip.SipMessage], bool],
    ) -> bool:
        if self.request is None or request.method != "ACK":
            return False
        try:
            cseq = sip.parse_cseq(request.header("CSeq"))
        except (TypeError, ValueError, sip.SipError):
            return False
        if (
            cseq.method != "ACK"
            or cseq.number != self.cseq
            or not matches_dialog(request)
        ):
            return False
        self.cancel()
        return True

    def start(
        self,
        request: sip.SipMessage,
        *,
        transport: str,
        send: SyncSend,
        on_timeout: Callable[[], Awaitable[None]],
        still_owned: Callable[[], bool] = lambda: True,
        timeout: float = SIP_TIMER_B,
        t1: float = SIP_T1,
        t2: float = SIP_T2,
        task_name: str | None = None,
    ) -> bool:
        try:
            cseq = sip.parse_cseq(request.header("CSeq"))
        except (TypeError, ValueError, sip.SipError):
            return False
        if request.method != "INVITE" or cseq.method != "INVITE":
            return False
        self.cancel()
        self.request = request
        self.cseq = cseq.number
        self.retransmissions = 0

        async def run() -> None:
            def retransmit() -> bool | None:
                sent = send()
                if sent is not False:
                    self.retransmissions += 1
                return sent

            try:
                result = await async_run_server_transaction(
                    send=retransmit,
                    active=lambda: self.active and still_owned(),
                    transport=transport,
                    timeout=timeout,
                    t1=t1,
                    t2=t2,
                    retransmit_reliable=True,
                )
                if result.timed_out and self.active:
                    await on_timeout()
            except asyncio.CancelledError:
                return
            finally:
                if self.task is asyncio.current_task():
                    self.task = None

        self.task = create_deferred_task(run(), name=task_name)
        return True
