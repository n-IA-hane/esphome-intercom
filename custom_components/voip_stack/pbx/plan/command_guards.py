# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Reject stale call command preconditions before entering an operation."""

from __future__ import annotations

from typing import TYPE_CHECKING
from .errors import PlanAdmissionError
from ..call.causes import TerminalReason

if TYPE_CHECKING:
    from ..call.registry import CallRegistryOperations
    from ..call.session import CallEventContext
    from ..call.snapshots import CallPrecondition


def validate_call_snapshot(
    registry: CallRegistryOperations, call_id: str, *, expected_state: str = "",
    expected_sequence: int = 0, precondition: CallPrecondition | None = None, endpoint_id: str = "",
) -> CallEventContext | None:
    """Translate legacy event guards once, retaining strict operation ownership."""

    def service_error(message: str, key: str, **values: str | int) -> PlanAdmissionError:
        return PlanAdmissionError(TerminalReason.CANCELLED, message, code=key, values=values)

    if registry.absorbed_into_call_id(call_id):
        raise service_error("The consultation was absorbed into another call",
                            "call_changed_during_operation", call_id=call_id)
    session = registry.control_session(call_id)
    context = registry.event_context(call_id)
    if precondition is not None and not precondition.matches(session):
        raise service_error("The call changed during the operation",
                            "call_changed_during_operation", call_id=call_id)
    actual = context.state if context is not None else "ended"
    if endpoint_id and session is not None:
        leg = session.legs.get(f"browser:{endpoint_id}")
        if leg is None:
            matching = [item for item in session.legs.values() if item.endpoint_id == endpoint_id]
            leg = matching[0] if len(matching) == 1 else None
        if leg is not None:
            actual = leg.state
        elif endpoint_id not in session.endpoint_claims:
            actual = "not_participant"
    expected = str(expected_state or "").strip().lower()
    # These are the two endpoint perspectives of the same unanswered phase.
    ringing = {"ringing", "remote_ringing"}
    if expected and actual != expected and not {actual, expected} <= ringing:
        raise service_error(f"call_id {call_id} is {actual}, expected {expected}",
                            "call_state_mismatch", call_id=call_id,
                            actual=actual, expected=expected)
    sequence = context.sequence if context is not None else 0
    if expected_sequence and sequence != int(expected_sequence):
        raise service_error(
            f"call_id {call_id} sequence is {sequence}, expected {expected_sequence}",
            "call_sequence_mismatch", call_id=call_id,
            actual=sequence, expected=expected_sequence,
        )
    return context
