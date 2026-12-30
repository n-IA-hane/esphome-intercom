# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Committed route and transfer receipts retained by a single Call."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Protocol, TYPE_CHECKING

from .causes import TerminalReason

if TYPE_CHECKING:
    from .session import CallSession
    from .operations import CallOperation


class RouteCommitReceipt(Protocol):
    """A published application, bridge, or Dial winner on one exact Call."""

    @property
    def session(self) -> CallSession: ...
    @property
    def current(self) -> bool: ...
    def require_current(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ForwardAdmissionReceipt:
    """The exact worker and route captured by the forwarding admission owner.

    A worker may already have completed when its command waiter resumes. Its
    identity therefore travels with the admission result, never through a
    subsequent lookup of a task label or the Call's next routing operation.
    Submitted decisions and refused admissions have no new route operation.
    """

    session: CallSession
    task: asyncio.Task[TransferResult]
    operation: CallOperation | None


@dataclass(frozen=True, slots=True)
class TransferResult:
    status: str
    destination: str = ""
    reason: str = ""
    committed: bool = False
    owner: str = ""
    generation: int = 0
    call_id: str = ""
    continuation: asyncio.Task[TransferResult | None] | None = field(default=None, repr=False, compare=False)
    sip_status: int = 0
    detail: str = ""
    receipt: RouteCommitReceipt | None = field(default=None, repr=False, compare=False)
    cause: TerminalReason | None = None

    def __post_init__(self) -> None:
        if self.cause is not None and not isinstance(self.cause, TerminalReason):
            raise TypeError("Transfer results require a closed operation cause")

    def committed_for(self, session: CallSession, *, participant_retired: bool = False) -> bool:
        """A completed departure survives a later handoff within this same call."""
        return bool(self.committed and self.receipt is not None and self.receipt.session is session
                    and (participant_retired or self.receipt.current))
