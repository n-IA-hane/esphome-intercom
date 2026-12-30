# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Permanent participant operations, independent of signaling technology.

A driver belongs to a CallLeg for its lifetime. Routing applications select
participants; they never reconstruct a different driver for each operation.
Remote device commands are a separate capability from answering this leg.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Literal, Protocol, TYPE_CHECKING

from .application import ApplicationDriver, ApplicationMedia

if TYPE_CHECKING:
    from .answer import AnswerCommitResult
    from .retirement import AfterRetirement
    from .media import MediaStreamOwner
    from .session import CallLeg, CallSession, SessionHandoff
    from .termination import TerminationIntent, TerminationPreparation
    from .causes import TerminalReason
    from .registry import CallRegistryOperations


class DriverCapability(StrEnum):
    DOCUMENT_CONTROL = "document_control"
    ANSWER = "answer"
    INDICATE = "indicate"
    DTMF = "dtmf"
    APPLICATION = "application"
    REFER = "refer"
    VIDEO = "video"


class ParticipantFailure(Protocol):
    """The terminal cause carried to the driver along with its physical evidence."""

    @property
    def terminal_reason(self) -> TerminalReason | None: ...


class CapturedParticipantResources(Protocol):
    """Identity of physical resources captured by their permanent driver."""

    @property
    def current(self) -> bool:
        """Whether all captured resources still belong to that participation."""
        ...


class PreparedParticipationRetirement(Protocol):
    """An exact predecessor detached at commit and drained by its driver."""

    committed: bool

    def validate(self) -> CallSession | None:
        """Reject a preparation whose captured participant changed."""
        ...

    def commit(self) -> CallLeg | None:
        """Detach the captured participation inside the common transaction."""
        ...

    def preserve_handoff(self, handoff: SessionHandoff) -> None: ...

    def retire(self, *, after: AfterRetirement | None = None) -> None:
        """Schedule one physical drain and its admitted completion work."""
        ...


class PreparedParticipationMove(Protocol):
    """Driver work accompanying one core-owned move between two Calls."""

    def validate(self) -> None:
        """Validate the source membership before publication."""
        ...

    def preserve(self, handoff: SessionHandoff) -> None:
        """Capture exact driver state for transaction rollback."""
        ...

    def publish(self) -> None:
        """Bind the same driver to the newly committed Call membership."""
        ...

    async def retire(self) -> None: ...


class LegDriver[Source = object](ApplicationDriver[ApplicationMedia], Protocol):
    """Operations the PBX invokes on one permanent participant.

    The source handle retains its concrete type for the composed connection
    factory. PBX admission only carries its identity: it does not inspect the
    codec, network address, device context, or signaling object behind it.
    """

    @property
    def leg_id(self) -> str: ...
    @property
    def endpoint_id(self) -> str: ...
    @property
    def registry(self) -> CallRegistryOperations: ...
    @property
    def session(self) -> CallSession: ...
    @property
    def leg(self) -> CallLeg: ...
    @property
    def capabilities(self) -> frozenset[DriverCapability]: ...

    def current(self) -> bool: ...
    def reparent(self, session: CallSession) -> None: ...

    @property
    def answered(self) -> bool: ...

    def bind_media(self, kind: Literal["audio", "video"], stream: MediaStreamOwner) -> None: ...

    @property
    def lifetime_task(self) -> asyncio.Task[None] | None: ...
    def ensure_watcher(self) -> asyncio.Task[None] | None: ...
    def observe_termination(self, callback: Callable[[TerminationIntent], Awaitable[None] | None]) -> Callable[[], None]: ...
    def prepare_failure(self, intent: TerminationIntent, outcome: ParticipantFailure | None = None, *,
                        relay_response: bool = True) -> TerminationPreparation | None: ...

    async def acquire_source(self) -> Source: ...
    async def prepare_answer(self) -> None: ...
    def capture_resources(self) -> CapturedParticipantResources: ...
    def prepare_retirement(self, *, transaction: asyncio.Future[object] | None = None) -> PreparedParticipationRetirement: ...
    def prepare_reparent(self, target_session: CallSession) -> PreparedParticipationMove: ...

    def preserve_membership(self, handoff: SessionHandoff) -> None: ...
    def publish_membership(self) -> None: ...

    async def answer(self, *, connected_party: str, route_kind: str,
                     owner: str | None = None, media: object | None = None) -> AnswerCommitResult: ...
    async def indicate(self, indication: Literal["ringing", "forwarded", "queued", "progress"], *, media: object | None = None) -> bool: ...
    async def send_dtmf(self, digit: str, *, duration_ms: int) -> bool: ...
    async def hangup(self, intent: TerminationIntent) -> None: ...
