# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""A terminal decision and its captured transport work have separate owners."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, TYPE_CHECKING, TypeAlias

from .causes import TerminalReason
from .observations import CallState, terminal_observation

if TYPE_CHECKING:
    from .session import CallSession


class TerminationInitiator(StrEnum):
    """Actor or subsystem that made the terminal decision."""

    LOCAL_USER = "local_user"
    REMOTE_PEER = "remote_peer"
    TIMEOUT = "timeout"
    ROUTING = "routing"
    APPLICATION = "application"
    MEDIA = "media"
    RUNTIME = "runtime"
    INTERNAL = "internal"


@dataclass(frozen=True, slots=True)
class TerminationIntent:
    """One immutable core decision; no wire commands or free state labels."""

    reason: TerminalReason
    initiator: TerminationInitiator = TerminationInitiator.INTERNAL
    observation: CallState | None = None
    detail: str = ""
    actor_endpoint_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.reason, TerminalReason):
            raise TypeError("TerminationIntent requires TerminalReason")
        if not isinstance(self.initiator, TerminationInitiator):
            raise TypeError("TerminationIntent requires TerminationInitiator")
        if self.observation is not None and not isinstance(self.observation, CallState):
            raise TypeError("A terminal observation requires CallState")
        if self.observation is not None and self.observation not in TERMINAL_OBSERVATIONS:
            raise ValueError("A terminal decision cannot publish a live observation")
        if not isinstance(self.detail, str):
            raise TypeError("Terminal diagnostic detail must be text")
        if not isinstance(self.actor_endpoint_id, str):
            raise TypeError("A terminal actor requires an account identity")

    @property
    def state(self) -> CallState:
        return self.observation if self.observation is not None else terminal_observation(self.reason)


TERMINAL_OBSERVATIONS = frozenset({
    CallState.IDLE, CallState.TERMINATED, CallState.BUSY, CallState.DECLINED,
    CallState.CANCELLED, CallState.MEDIA_INCOMPATIBLE,
    CallState.TRANSPORT_UNREACHABLE, CallState.AUTH_REQUIRED_UNSUPPORTED,
    CallState.PROTOCOL_ERROR, CallState.ERROR,
})


class TerminationPreparation(Protocol):
    """Exact-resource work captured synchronously before admission is revoked.

    The implementation belongs to the transport/composition boundary. It may
    keep protocol observations for its projection; the core never interprets
    those observations or chooses a transport command.
    """

    def validate(self, session: CallSession) -> None: ...

    async def run(self) -> None: ...


TerminationPreparer: TypeAlias = Callable[
    ['CallSession', TerminationIntent], TerminationPreparation | None
]
TerminationObserver: TypeAlias = Callable[
    ['CallSession', TerminationIntent], Awaitable[None] | None
]
