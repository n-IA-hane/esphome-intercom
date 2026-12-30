# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed inputs, acceptance policy and results of one group of Dial offers."""

from __future__ import annotations

from typing import Protocol, TYPE_CHECKING
import asyncio
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import KW_ONLY, dataclass, field
from enum import StrEnum

from ..call.causes import TerminalReason
from ..call.termination import TerminationIntent


if TYPE_CHECKING:
    from ..plan.phone_directory import CallerReference
    from ..call.route_selection import RouteChoice
    from ..call.session import CallSession
    from ..call.termination import TerminationPreparation


class DialDisposition(StrEnum):
    ANSWERED = "answered"
    BUSY = "busy"
    DND = "dnd"
    DECLINED = "declined"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    MEDIA_INCOMPATIBLE = "media_incompatible"
    AUTH_FAILED = "auth_failed"
    CANCELLED = "cancelled"
    SOURCE_CANCELLED = "source_cancelled"
    REROUTE = "reroute"
    PROTOCOL_ERROR = "protocol_error"


_TERMINAL_REASON = {
    DialDisposition.BUSY: TerminalReason.BUSY,
    DialDisposition.DND: TerminalReason.DND,
    DialDisposition.DECLINED: TerminalReason.DECLINED,
    DialDisposition.TIMEOUT: TerminalReason.TIMEOUT,
    DialDisposition.MEDIA_INCOMPATIBLE: TerminalReason.MEDIA_INCOMPATIBLE,
    DialDisposition.AUTH_FAILED: TerminalReason.AUTH_REQUIRED_UNSUPPORTED,
    DialDisposition.CANCELLED: TerminalReason.CANCELLED,
    DialDisposition.SOURCE_CANCELLED: TerminalReason.CANCELLED,
    DialDisposition.PROTOCOL_ERROR: TerminalReason.PROTOCOL_ERROR,
    DialDisposition.UNAVAILABLE: TerminalReason.TRANSPORT_UNREACHABLE,
}


def terminal_reason(disposition: DialDisposition, fallback: TerminalReason) -> TerminalReason:
    """Translate one fork disposition into its stable public reason."""

    return _TERMINAL_REASON.get(disposition, fallback)


class LegCloseMode(StrEnum):
    """Required signaling cleanup for a losing or abandoned branch."""

    CANCEL_OR_BYE = "cancel_or_bye"
    ANSWERED_ELSEWHERE = "answered_elsewhere"
    BYE = "bye"
    CLOSE = "close"


@dataclass(frozen=True, slots=True)
class DialOutcome:
    disposition: DialDisposition
    _: KW_ONLY
    reason: str = ""
    cause: TerminalReason | None = None
    termination_intent: TerminationIntent | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.disposition, DialDisposition):
            raise TypeError("Dial outcomes require a closed disposition")
        if self.cause is not None and not isinstance(self.cause, TerminalReason):
            raise TypeError("Dial outcomes require a closed cause")
        if self.termination_intent is not None:
            if not isinstance(self.termination_intent, TerminationIntent):
                raise TypeError("A terminal Dial outcome requires TerminationIntent")
            if self.cause is not None and self.cause is not self.termination_intent.reason:
                raise ValueError("A Dial outcome cannot change its terminal decision")
        if ((self.cause is not None or self.termination_intent is not None) and self.disposition in {
                DialDisposition.ANSWERED, DialDisposition.REROUTE}):
            raise ValueError("An accepted or rerouted offer has no failure cause")

    def prepare_observation(self, session: CallSession) -> TerminationPreparation | None:
        """Local branch outcomes carry no independent wire termination to publish."""
        return None

    @property
    def answered(self) -> bool:
        return self.disposition is DialDisposition.ANSWERED

    @property
    def terminal_reason(self) -> TerminalReason | None:
        """Closed public cause; the original wire result remains diagnostic."""
        if self.disposition in {DialDisposition.ANSWERED, DialDisposition.REROUTE}:
            return None
        return (self.termination_intent.reason if self.termination_intent is not None
            else self.cause or _TERMINAL_REASON[self.disposition])

    @property
    def detail(self) -> str:
        if self.termination_intent is not None:
            return self.termination_intent.detail
        cause = self.terminal_reason
        return self.reason if cause is not None and self.reason != cause.value else ""



@dataclass(frozen=True, slots=True, kw_only=True)
class CommandDialOutcome(DialOutcome):
    """Retain the admitted external decision when a document answers or declines."""

    choice: RouteChoice


def reduce_dial_failures(outcomes: list[DialOutcome]) -> DialOutcome:
    """Reduce causes/cardinality, without interpreting a wire status or detail."""
    if len(outcomes) == 1:
        return outcomes[0]
    if outcomes and outcomes[0].termination_intent is not None and all(
            item.termination_intent == outcomes[0].termination_intent for item in outcomes):
        # One account command can close several offered documents. Those
        # branches carry one admitted decision, not a new routing failure.
        return outcomes[0]
    dispositions = [outcome.disposition for outcome in outcomes]
    if dispositions and all(item is DialDisposition.DECLINED for item in dispositions):
        return DialOutcome(DialDisposition.DECLINED)
    if any(item is DialDisposition.TIMEOUT for item in dispositions):
        return DialOutcome(DialDisposition.TIMEOUT, cause=TerminalReason.NO_ANSWER
            if any(item.terminal_reason is TerminalReason.NO_ANSWER for item in outcomes)
            else TerminalReason.TIMEOUT)
    if any(item is DialDisposition.BUSY for item in dispositions):
        return DialOutcome(DialDisposition.BUSY)
    if any(item is DialDisposition.DND for item in dispositions):
        return DialOutcome(DialDisposition.DND)
    if dispositions and all(item is DialDisposition.MEDIA_INCOMPATIBLE for item in dispositions):
        return DialOutcome(DialDisposition.MEDIA_INCOMPATIBLE)
    return DialOutcome(DialDisposition.UNAVAILABLE)


DialOperation = Callable[[], Coroutine[object, object, DialOutcome]]
CloseOperation = Callable[[LegCloseMode], Coroutine[object, object, None]]
WinnerCommit = Callable[["DialCandidate", DialOutcome], bool]


@dataclass(frozen=True, slots=True)
class IncomingPresentation:
    """Immutable hints for local recipients of a single Dial attempt."""

    display_name: str
    caller_number: str
    ringtone_source: str = ""
    alert_info: str = ""
    caller_photo_ref: tuple[str, str] | None = None
    caller_icon_uri: str = field(default="", repr=False)
    caller_contact: CallerReference | None = field(default=None, repr=False, kw_only=True)


class AccountOfferObserver(Protocol):
    """Observe the offers for one admitted set of logical account candidates."""

    @property
    def queue_id(self) -> str: ...
    @property
    def endpoints(self) -> tuple[str, ...]: ...
    def owns_reservation(self, endpoint_id: str) -> bool: ...
    def started(self, endpoint_id: str, *, rang: bool) -> None: ...
    def ended(self, endpoint_id: str, outcome: str) -> None: ...
    def adopted(self, endpoint_id: str) -> None: ...


@dataclass(frozen=True, slots=True)
class DialCandidate:
    candidate_id: str
    dial: DialOperation
    close: CloseOperation
    tier: int = 0
    order: int = 0
    endpoint_id: str = ""
    control: bool = False
    confirm: Callable[[], Coroutine[object, object, bool]] | None = None
    adopt: Callable[[], Awaitable[bool]] | None = None
    transferred: Callable[[], bool] | None = None
    before_close: Callable[[LegCloseMode], None] | None = None
    keeps_offer_open: bool = True
    on_expiry: Callable[[], DialOutcome] | None = None

    def expired(self) -> DialOutcome:
        """Capture a pending branch's result before any cancellation or cleanup."""
        if self.on_expiry is not None:
            return self.on_expiry()
        return DialOutcome(DialDisposition.TIMEOUT, cause=TerminalReason.NO_ANSWER)


@dataclass(frozen=True, slots=True)
class ForkRetirement:
    """Accepted revocation with one Call-owned, independently awaitable drain."""

    drain: asyncio.Task[None]

    async def wait(self) -> None:
        """Join the exact cleanup without letting one waiter cancel its owner."""
        await asyncio.shield(self.drain)


RetireFork = Callable[[Callable[[], Awaitable[None]]], ForkRetirement | None]


@dataclass(frozen=True, slots=True)
class ForkResult:
    outcome: DialOutcome
    winner: DialCandidate | None = None
    attempted: tuple[str, ...] = ()
    retirement: ForkRetirement | None = None


@dataclass(frozen=True, slots=True)
class ForkAllResult:
    """All independently accepted branches, retained until their owner closes."""

    outcomes: tuple[tuple[DialCandidate, DialOutcome], ...]

    @property
    def answered(self) -> tuple[DialCandidate, ...]:
        return tuple(candidate for candidate, outcome in self.outcomes if outcome.answered)


@dataclass(frozen=True, slots=True)
class DialAcceptance:
    """Adoption cardinality is independent from tier and launch scheduling."""

    limit: int | None = None
    independent_memberships: bool = False

    def __post_init__(self) -> None:
        if self.limit is not None and (isinstance(self.limit, bool)
                or not isinstance(self.limit, int) or self.limit < 1):
            raise ValueError("An acceptance limit must be a positive count or unlimited")
