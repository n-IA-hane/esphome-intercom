# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Call-owned outbound keypad sequences through an already committed media sink."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol, runtime_checkable

from ...core.clock import Clock, sleep_until


class DigitSender(Protocol):
    def __call__(self, digit: str, *, duration_ms: int) -> Awaitable[bool] | None: ...


@runtime_checkable
class ConversationKeypad(Protocol):
    """The established two-party connection owns direction and negotiated delivery."""

    def relay_dtmf(self, source_side: str, digit: str, *, duration_ms: int = 160) -> bool: ...
    def schedule_dtmf(self, destination_side: str, digit: str, *,
                      duration_ms: int = 160) -> Awaitable[bool] | None: ...


async def send_dtmf_sequence(digits: str, *, duration_ms: int, gap_ms: int,
                             schedule: DigitSender, require_current: Callable[[], None],
                             clock: Clock) -> bool:
    """Check the captured owner across every transmission and interdigit gap."""
    for index, digit in enumerate(digits):
        require_current()
        transmission = schedule(digit, duration_ms=duration_ms)
        if transmission is None or not await transmission:
            return False
        require_current()
        if index + 1 < len(digits):
            await sleep_until(clock.time() + gap_ms / 1000, clock=clock)
    return True
