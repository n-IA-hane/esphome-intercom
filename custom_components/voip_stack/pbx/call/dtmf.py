# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Call-owned keypad input; protocol events and HA projections are not queues.

One current application may acquire the digits from its selected side. The
buffer belongs to that acquisition, so ending a wait or replacing an
application cannot give a successor an old digit or an old timeout.
"""

from __future__ import annotations

import asyncio
from ...core.task_runtime import create_deferred_task
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .application import ApplicationIdentity
    from .session import CallSession
from ...core.clock import Clock, EventLoopClock, result_until
from enum import StrEnum
import math


DTMF_DIGITS = "0123456789*#ABCD"


class DtmfSource(StrEnum):
    CALLER = "caller"
    CALLEE = "callee"


class DigitCompletion(StrEnum):
    TERMINATOR = "terminator"
    LIMIT = "limit"
    PAUSE = "pause"
    TIMEOUT = "timeout"
    CANCEL = "cancel"


@dataclass(frozen=True, slots=True)
class DigitCollection:
    digits: str
    completion: DigitCompletion

    @property
    def received(self) -> bool:
        return self.completion in {DigitCompletion.TERMINATOR, DigitCompletion.LIMIT,
                                   DigitCompletion.PAUSE}


@dataclass(frozen=True, slots=True)
class DigitPolicy:
    """Collection policy, independent of how each digit reached the call."""

    maximum: int
    terminator: str = ""
    cancel_digit: str = ""
    allowed: str = DTMF_DIGITS
    total_timeout: float | None = None
    first_digit_timeout: float | None = None
    inter_digit_timeout: float | None = None
    complete_on_pause: bool = False
    complete_at_maximum: bool = True

    def __post_init__(self) -> None:
        if isinstance(self.maximum, bool) or not isinstance(self.maximum, int) or self.maximum <= 0:
            raise ValueError("Digit collection requires a positive maximum")
        for value in (self.terminator, self.cancel_digit):
            if value and (len(value) != 1 or value not in DTMF_DIGITS):
                raise ValueError("A keypad terminator or cancellation key must be one digit")
        if self.terminator and self.terminator == self.cancel_digit:
            raise ValueError("The completion key and cancellation key must differ")
        if not self.allowed or any(digit not in DTMF_DIGITS for digit in self.allowed):
            raise ValueError("Invalid allowed keypad digits")
        for duration in (self.total_timeout, self.first_digit_timeout, self.inter_digit_timeout):
            if duration is not None and (isinstance(duration, bool) or not isinstance(duration, (int, float))
                                      or not math.isfinite(duration) or duration <= 0):
                raise ValueError("A digit timeout must be positive or explicitly unlimited")


DEFAULT_MENU_INPUT = DigitPolicy(maximum=32, inter_digit_timeout=3.0, terminator="")


class DtmfInputClosed(RuntimeError):
    """The captured input acquisition no longer belongs to the application."""


class DtmfAcquisition:
    def __init__(self, source: CallDtmfInput, application: ApplicationIdentity, side: DtmfSource) -> None:
        self.source, self.application, self.side = source, application, side
        self.control = source.session.control
        registry = source.session.state_runtime
        self._clock: Clock = registry.clock if registry is not None else EventLoopClock()
        self._digits: asyncio.Queue[tuple[str, float | None]] = asyncio.Queue(maxsize=64)
        self._closed = False
        self._collecting = False
        self._on_digit: Callable[[], None] | None = None

    @property
    def current(self) -> bool:
        session = self.source.session
        return (not self._closed and self.source.active is self and session.live
                and not session.absorbed_into_call_id and session.control is self.control
                and self.control.application is self.application)

    @property
    def pending(self) -> bool:
        return self.current and not self._digits.empty()

    def require_current(self) -> None:
        if not self.current:
            raise DtmfInputClosed("The keypad input owner has changed")

    def on_digit(self, callback: Callable[[], None]) -> None:
        """Register the prompt interruption under the same acquisition."""
        self.require_current()
        if self._on_digit is not None and callback is not self._on_digit:
            raise RuntimeError("The keypad acquisition already has an interrupt observer")
        self._on_digit = callback

    def _feed(self, digit: str) -> bool:
        if not self.current:
            return False
        try:
            # A key interrupting a prompt can precede collection. In that case
            # the first interval starts when the collector opens.
            self._digits.put_nowait((digit, self._clock.time() if self._collecting else None))
        except asyncio.QueueFull:
            return False
        if self._on_digit is not None:
            self._on_digit()
        return True

    async def next_digit(self, timeout: float | None = None) -> str:
        if timeout is not None and timeout <= 0:
            self.require_current()
            raise TimeoutError
        result = await self.collect(DigitPolicy(maximum=1, total_timeout=timeout))
        if not result.received:
            raise TimeoutError
        return result.digits

    async def _next_until(self, deadline: float | None) -> tuple[str, float | None]:
        self.require_current()
        try:
            if not self._digits.empty():
                digit, arrived = self._digits.get_nowait()
            elif deadline is None:
                digit, arrived = await self._digits.get()
            elif self._clock.time() >= deadline:
                raise TimeoutError
            else:
                # This acquisition drains its exact queue waiter on timeout or
                # cancellation; a later acquisition owns a different queue.
                pending = create_deferred_task(self._digits.get(), name="keypad-digit")
                digit, arrived = await result_until(pending, deadline, clock=self._clock)
        except asyncio.QueueShutDown as error:
            raise DtmfInputClosed("The keypad input has ended") from error
        self.require_current()
        # Both the timer and the reader may finish in the same loop turn.
        if deadline is not None and arrived is not None and arrived >= deadline:
            raise TimeoutError
        return digit, arrived

    async def collect(self, policy: DigitPolicy) -> DigitCollection:
        if not isinstance(policy, DigitPolicy):
            raise TypeError("Digit collection requires DigitPolicy")
        self.require_current()
        if self._collecting:
            raise RuntimeError("This keypad acquisition is already collecting digits")
        self._collecting = True
        digits = ""
        since = self._clock.time()
        end = since + policy.total_timeout if policy.total_timeout is not None else None
        try:
            while True:
                delay = policy.inter_digit_timeout if digits else policy.first_digit_timeout
                interval_end = since + delay if delay is not None else None
                total_first = end is not None and (interval_end is None or end <= interval_end)
                try:
                    digit, arrived = await self._next_until(end if total_first else interval_end)
                except TimeoutError:
                    completion = (DigitCompletion.PAUSE if digits and policy.complete_on_pause
                                  and not total_first else DigitCompletion.TIMEOUT)
                    return DigitCollection(digits, completion)
                if digit == policy.cancel_digit:
                    return DigitCollection(digits, DigitCompletion.CANCEL)
                if digit == policy.terminator:
                    return DigitCollection(digits, DigitCompletion.TERMINATOR)
                if digit not in policy.allowed or len(digits) >= policy.maximum:
                    raise ValueError("Invalid keypad selection")
                if arrived is not None:
                    since = max(since, arrived)
                digits += digit
                if len(digits) == policy.maximum and policy.complete_at_maximum:
                    return DigitCollection(digits, DigitCompletion.LIMIT)
        finally:
            self._collecting = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._on_digit = None
        self._digits.shutdown(immediate=True)
        if self.source.active is self:
            self.source.active = None


class CallDtmfInput:
    """The single internal recipient of admitted digits for one call."""

    def __init__(self, session: CallSession) -> None:
        self.session = session
        self.active: DtmfAcquisition | None = None

    def acquire(self, application: ApplicationIdentity, *, source: DtmfSource) -> DtmfAcquisition:
        self.session.ensure_live()
        if not isinstance(source, DtmfSource):
            raise TypeError("A keypad source requires DtmfSource")
        if self.session.control.application is not application or application.session is not self.session:
            raise DtmfInputClosed("Only the current application may acquire call input")
        previous = self.active
        if previous is not None:
            if previous.current:
                if previous.application is application and previous.side is source:
                    return previous
                raise RuntimeError("Call input is already acquired")
            previous.close()
        acquisition = DtmfAcquisition(self, application, source)
        self.active = acquisition
        return acquisition

    def feed(self, digit: str, *, source: DtmfSource, application: ApplicationIdentity | None = None) -> bool:
        if not isinstance(source, DtmfSource):
            raise TypeError("An admitted digit requires DtmfSource")
        if len(digit) != 1 or digit not in DTMF_DIGITS or not self.session.live:
            return False
        if application is not None and self.session.control.application is not application:
            return False
        acquisition = self.active
        if acquisition is None or acquisition.side is not source:
            return False
        return acquisition._feed(digit)

    def close(self) -> None:
        if self.active is not None:
            self.active.close()
