# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Canonical selection of existing call participants.

Policy selects a participation by identity or by its current conversation role.
Only its permanent driver knows how that participant signals or carries media.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from dataclasses import dataclass
from typing import Literal, TYPE_CHECKING

from ..call.phases import LegPhase, ParticipantExitScope
from ..call.leg_driver import DriverCapability

if TYPE_CHECKING:
    from ..call.control import CallControl
    from ..call.leg_driver import PreparedParticipationMove
    from ..call.session import CallLeg, CallSession, SessionHandoff
    from ..call.media import MediaLeg, MediaStreamOwner
    from ..call.termination import TerminationIntent, TerminationPreparation
    from ..call.leg_driver import ParticipantFailure
    from ..call.registry import CallRegistryOperations

type EndObserver = Callable[[TerminationIntent], Awaitable[None] | None]

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ParticipantResources:
    """Exact permanent driver and media owner, without a transport lookup."""

    leg: CallLeg
    driver: ParticipantDriver
    media: MediaLeg | None
    ports: tuple[MediaStreamOwner, ...]

    @property
    def current(self) -> bool:
        """A rollback may withdraw only resources it originally captured."""
        return (
            self.leg.has_driver(self.driver)
            and self.leg.media is self.media
            and self.leg.media_ports is self.ports
        )


def live_participants(session: CallSession) -> tuple[CallLeg, ...]:
    return tuple(leg for leg in session.legs.values()
        if leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
        and leg.driver is not None
        and DriverCapability.APPLICATION in leg.driver.capabilities)


def select_participant(session: CallSession, *, leg_id: str = "", endpoint_id: str = "", peer_of: str = "") -> CallLeg:
    """Select once; ambiguity is a refusal, never an arbitrary first transport.

    A caller role belongs to the current membership and survives transfer. The
    original public call ID is deliberately not treated as an alias for a leg.
    """
    session.ensure_live()
    candidates = live_participants(session)
    if leg_id:
        candidates = tuple(leg for leg in candidates if leg.leg_id == leg_id)
    elif peer_of:
        referrers = tuple(leg for leg in candidates
            if leg.leg_id == peer_of or leg.endpoint_id == peer_of)
        if len(referrers) != 1:
            raise RuntimeError("The referring participation is no longer unique")
        candidates = tuple(leg for leg in candidates if leg is not referrers[0]
            and leg.role not in {"candidate", "ringing"})
    elif endpoint_id:
        candidates = tuple(leg for leg in candidates if leg.endpoint_id == endpoint_id)
    else:
        callers = tuple(leg for leg in candidates if leg.role in {"caller", "source", "trunk"})
        if callers:
            candidates = callers
        elif session.participants.source_endpoint_id:
            candidates = tuple(leg for leg in candidates
                if leg.endpoint_id == session.participants.source_endpoint_id)
    if len(candidates) != 1:
        raise RuntimeError("The call has no unique selected participation")
    selected = candidates[0]
    driver = selected.driver
    if driver is None:
        raise RuntimeError("The selected participation has no permanent driver")
    driver.require_current()
    return selected


class ParticipantDriver:
    """Identity/lifetime shared by permanent protocol drivers."""

    def __init__(self, registry: CallRegistryOperations, session: CallSession, leg: CallLeg) -> None:
        self.registry, self.session, self.leg = registry, session, leg
        self._termination_observers: dict[object, tuple[CallSession, CallControl, EndObserver]] = {}

    @property
    def leg_id(self) -> str:
        return self.leg.leg_id

    @property
    def endpoint_id(self) -> str:
        return self.leg.endpoint_id

    def current(self) -> bool:
        session = self.session
        return (self.registry.get_session(session.call_id) is session and session.live
            and not session.absorbed_into_call_id
            and session.legs.get(self.leg_id) is self.leg and self.leg.has_driver(self)
            and self.leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED})

    def require_current(self) -> None:
        if not self.current():
            raise RuntimeError("The selected participation has ended or moved")

    def reparent(self, session: CallSession) -> None:
        if session.legs.get(self.leg_id) is not self.leg:
            raise RuntimeError("Only the membership owner may reparent a driver")
        self.session = session

    @property
    def answered(self) -> bool:
        """Whether this participant has accepted its signaling contract."""
        return self.leg.phase in {LegPhase.ANSWERED, LegPhase.HELD}

    def bind_media(self, kind: Literal["audio", "video"], stream: MediaStreamOwner) -> None:
        """Synchronize an optional driver-owned transport reference.

        The core owns the permanent MediaLeg. Native frame drivers already
        use that owner directly and need no additional transport binding.
        """
        self.require_current()

    def prepare_reparent(self, target_session: CallSession) -> PreparedParticipationMove:
        return ParticipantReparent(self, target_session)

    def capture_resources(self) -> ParticipantResources:
        """Capture the driver's exact resources for provisional rollback."""
        return ParticipantResources(self.leg, self, self.leg.media, self.leg.media_ports)

    @property
    def lifetime_task(self) -> asyncio.Task[None] | None:
        return None

    def ensure_watcher(self) -> asyncio.Task[None] | None:
        """Frame and incoming protocol lifetimes are reported by their ingress."""
        self.require_current()
        return None

    def prepare_failure(self, intent: TerminationIntent, outcome: ParticipantFailure | None = None, *,
                        relay_response: bool = True) -> TerminationPreparation | None:
        """Capture optional protocol work before revoking this participation.

        A frame driver has no terminal wire response to synthesize. The core
        still captures and drains the call's owned resources on termination.
        """
        self.require_current()
        return None

    async def send_signaling_dtmf(self, digit: str, *, duration_ms: int) -> bool:
        """Use a protocol fallback without re-entering the PCM sender lock."""
        self.require_current()
        return False

    def observe_termination(self, callback: EndObserver) -> Callable[[], None]:
        """Observe this membership, without another protocol lifetime loop."""
        self.require_current()
        token = object()
        self._termination_observers[token] = self.session, self.session.control, callback

        def remove() -> None:
            self._termination_observers.pop(token, None)

        return remove

    async def hangup(self, intent: TerminationIntent) -> None:
        self.require_current()
        await self.registry.close_leg(self.session.call_id, self.leg,
            reason=intent.reason)

    async def report_termination(self, intent: TerminationIntent) -> bool:
        """Apply a committed participant's report to its exact current owner.

        Drivers start this observer only after the PBX adopts the offer. An
        unaccepted offer belongs to Dial instead. Reparenting transfers the
        same observer; a removed leg can no longer terminate a successor.
        """
        if not self.current():
            return False
        session = self.session
        callbacks = tuple(callback for owner, control, callback in self._termination_observers.values()
            if owner is session and control is session.control)
        self._termination_observers.clear()
        if self.leg.exit_scope is ParticipantExitScope.PARTICIPANT:
            await self.registry.retire_participation(session, self.leg, reason=intent.reason)
        else:
            await self.registry.terminate_call_wait(session.call_id, intent=intent,
                generation=session.generation)
        for callback in callbacks:
            try:
                result = callback(intent)
                if result is not None:
                    await session.create_cleanup_task(_wait_observer(result), name=f"participant-ended:{self.leg_id}")
            except Exception:
                _LOGGER.exception("Participant observer failed call_id=%s leg_id=%s",
                    session.call_id, self.leg_id)
        return True


async def _wait_observer(result: Awaitable[None]) -> None:
    await result


class ParticipantReparent:
    """Default transport work for a core-owned membership move."""

    def __init__(self, driver: ParticipantDriver, target_session: CallSession) -> None:
        self.driver, self.source_session, self.target_session = driver, driver.session, target_session
        self.validate()

    def validate(self) -> None:
        self.driver.require_current()
        self.target_session.ensure_live()
        if self.driver.session is not self.source_session:
            raise RuntimeError("The participation already moved")

    def preserve(self, handoff: SessionHandoff) -> None:
        handoff.preserve(self.driver, "session")

    def publish(self) -> None:
        if self.target_session.legs.get(self.driver.leg_id) is not self.driver.leg:
            raise RuntimeError("The core did not move this participation")
        self.driver.reparent(self.target_session)

    async def retire(self) -> None:
        return
