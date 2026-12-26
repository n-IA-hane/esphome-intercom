# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Immutable call preconditions shared by PBX operations and HA adapters."""

from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from collections.abc import Iterable

from .activity import CallActivity
from .observations import CallState
from .media import AcceptedLegMedia
from .phases import SessionPhase, LegPhase, LegKind
from .termination import TerminationIntent
from .facts import CallParking

if TYPE_CHECKING:
    from .session import CallSession


@dataclass(frozen=True, slots=True)
class LegSnapshot:
    leg_id: str
    endpoint_id: str
    sip_call_id: str
    role: str
    state: CallState
    phase: LegPhase
    media_observation: Any = None
    kind: LegKind = LegKind.SIP
    offer_peer_leg_id: str = ""
    accepted_media: AcceptedLegMedia | None = None


@dataclass(frozen=True, slots=True)
class CallStateSnapshot:
    """Immutable result of a committed mutation, never a second call owner."""

    call_id: str
    generation: int
    owner: str
    state: CallState
    phase: SessionPhase
    caller: str
    callee: str
    route_kind: str
    legs: tuple[LegSnapshot, ...]
    participants: tuple[str, ...]
    topology: tuple[tuple[str, str], ...]
    media_contracts: tuple[tuple[str, tuple[str, ...]], ...]
    revision: int = field(compare=False)
    sequence: int = field(compare=False)
    absorbed_into_call_id: str = ""
    absorbed_call_ids: tuple[str, ...] = ()
    activities: tuple[CallActivity, ...] = ()
    presentation_facts: tuple[tuple[str, Any], ...] = ()
    termination_intent: TerminationIntent | None = None
    endpoint_roles: tuple[tuple[str, str], ...] = ()
    event_facts: tuple[tuple[str, Any], ...] = field(default=(), compare=False)
    projection_facts: tuple[tuple[str, tuple[tuple[str, Any], ...]], ...] = field(default=(), compare=False)
    new_activities: tuple[CallActivity, ...] = field(default=(), compare=False)
    parking: CallParking | None = None
    answer_committed: bool = False
    application_active: bool = field(default=False, compare=False)
    icon_revision: int = 0

    def without_media_observations(self) -> "CallStateSnapshot":
        """The call occurrence, excluding a participant's media acknowledgement.

        A camera refusal still refreshes its view, but it does not invalidate
        an unchanged call-state guard. Ownership, phases, topology, activities
        and accepted contracts retain their ordinary occurrence semantics.
        """
        return replace(self, icon_revision=0, legs=tuple(replace(leg, media_observation=None) for leg in self.legs))

    @classmethod
    def capture(cls, session: "CallSession", media_contracts: Iterable[tuple[str, tuple[str, ...]]] = (),
                presentation_facts: Iterable[tuple[str, Any]] = ()) -> "CallStateSnapshot":
        return cls(
            session.call_id, session.generation, session.owner, session.state,
            session.phase, session.caller, session.callee, session.route_kind,
            tuple(LegSnapshot(leg.leg_id, leg.endpoint_id, leg.sip_call_id,
                              leg.role, leg.state, leg.phase, leg.media_observation,
                              leg.kind, leg.offer_peer_leg_id, leg.accepted_media)
                  for leg in session.legs.values()),
            tuple(sorted(session.endpoint_claims)),
            tuple((key, getattr(session.participants, key)) for key in (
                "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id", "endpoint_id",
            )) + (("bridge_dest_call_id", session.relations.bridge_dest_call_id),),
            tuple(media_contracts),
            session.revision, session.event_context.sequence,
            session.absorbed_into_call_id, session.absorbed_call_ids,
            session.call_activities, tuple(presentation_facts),
            session.termination_intent,
            tuple(sorted(session.endpoint_claims.items())),
            new_activities=session._pending_activities,
            parking=session.parking,
            answer_committed=session.answer_committed,
            application_active=session.control.application is not None,
            icon_revision=session.icon_revision,
        )


@dataclass(frozen=True, slots=True)
class CallPrecondition:
    """One accepted operation refers to this owner and revision, not a UI event."""

    call_id: str
    generation: int
    owner: str
    sequence: int
    control: object

    @classmethod
    def capture(cls, session: 'CallSession') -> "CallPrecondition":
        return cls(session.call_id, session.generation, session.owner,
                   session.event_context.sequence, session.control)

    def matches(self, session: 'CallSession | None') -> bool:
        return bool(session is not None and session.live
                    and not session.absorbed_into_call_id
                    and session.call_id == self.call_id
                    and session.generation == self.generation
                    and session.control is self.control
                    and session.event_context.sequence == self.sequence)
