# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Restore a retained application only after the exact pickup route loses admission."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from ..call.activity import CallActivityKind
from ..call.causes import TerminalReason
from ..call.facts import CallParticipants
from ..call.observations import CallState
from ..call.phases import LegPhase
from ..call.session import CallLeg, CallSession
from .pickup_admission import PickupAdmission
from ..call.application_receipt import ApplicationCommitReceipt


@dataclass(frozen=True, slots=True)
class RetainedPickupApplication:
    """Captured application receipt and its own playback resumption capability."""

    receipt: ApplicationCommitReceipt
    callee: str
    media_open: Callable[[], bool]
    resume: Callable[[], Awaitable[None]]


async def restore_failed_pickup(
    session: CallSession,
    admission: PickupAdmission,
    retained: RetainedPickupApplication,
    previous_participants: tuple[CallLeg, ...],
    previous_membership: CallParticipants,
) -> None:
    """Restore a retained application only after its exact route rollback."""
    reservation = admission.reservation
    registry = session.state_runtime
    if (
        registry is None
        or reservation is None
        or not reservation.current
        or not retained.receipt.current
        or retained.receipt.session is not session
        or not retained.media_open()
        or registry.resource_for(session.call_id, "relay") is not retained.receipt.media
    ):
        return
    claim = admission.receiving_claim
    with registry.state_operation():
        if claim is not None and claim.current:
            introduced = tuple(
                leg
                for leg in session.legs.values()
                if leg.endpoint_id == admission.endpoint_id
                and all(leg is not previous for previous in previous_participants)
                and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            )
            registry.release_endpoint_claim(
                session.call_id,
                admission.endpoint_id,
                retain_participant=True,
                receipt=claim,
            )
            for leg in introduced:
                registry.observe_leg(
                    session.call_id,
                    leg,
                    role=leg.role,
                    endpoint_id=admission.endpoint_id,
                    state=CallState.CANCELLED,
                    generation=session.generation,
                )
            if introduced:
                session.record_activity(
                    CallActivityKind.PARTICIPANT_RELEASED,
                    endpoint_id=admission.endpoint_id,
                    cause=TerminalReason.CANCELLED,
                    destination=retained.callee,
                )
        registry.transition(
            session.call_id,
            state=CallState.IN_CALL,
            route_kind="parking",
            callee=retained.callee,
            expected_generation=session.generation,
            expected_control=retained.receipt.control,
        )
        current = session.participants

        def restored(value: str, previous: str) -> str:
            return previous if value == admission.endpoint_id else value

        session.update_participants(
            endpoint_id=restored(current.endpoint_id, previous_membership.endpoint_id),
            dest_endpoint_id=restored(
                current.dest_endpoint_id, previous_membership.dest_endpoint_id
            ),
            target_endpoint_id=restored(
                current.target_endpoint_id, previous_membership.target_endpoint_id
            ),
            ring_endpoint_ids=tuple(
                identity
                for identity in current.ring_endpoint_ids
                if identity != admission.endpoint_id
                or identity in previous_membership.ring_endpoint_ids
            ),
        )
    await retained.resume()
