# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Explicit per-call automation deadlines.

Deadlines only emit an event. They never alter SIP routing by themselves, so
installations without automation rules keep the normal phonebook dial plan.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from ...pbx.operations.deadline import CallDeadline

from .automation_routing import deadline_is_current
from ...pbx.call.observations import TERMINAL_STATES
from ..runtime.entry import call_projection, call_runtime_artifacts as call_registry
from ..runtime.errors import service_error as _service_error
from ..runtime.call_guards import require_command_occurrence
from ..presentation.occurrence_events import fire_call_occurrence


def cancel_call_deadline(hass: HomeAssistant, call_id: str) -> None:
    """Cancel an armed deadline, if present."""
    deadline = call_registry(hass).resource_for(str(call_id or "").strip(), "deadline")
    if deadline is not None:
        deadline.cancel()


async def async_set_call_deadline(hass: HomeAssistant, data: dict) -> None:
    """Arm a state-guarded calling/ringing timeout event."""
    call_id = str(data.get("call_id") or "").strip()
    phase = str(data.get("phase") or "").strip().lower()
    timeout = float(data.get("timeout") or 0)
    expected_state = str(data.get("expected_state") or "").strip().lower()
    expected_sequence = int(data.get("expected_sequence") or 0)
    registry = call_registry(hass)
    occurrence = require_command_occurrence(registry, call_id, data)
    context = registry.event_context(call_id)
    if context is None:
        raise _service_error(
            f"unknown or ended call_id {call_id}",
            "call_unknown_or_ended",
            call_id=call_id,
        )
    allowed_states = {
        "calling": {"calling", "connecting"},
        "ringing": {"ringing", "remote_ringing"},
    }[phase]
    if context.state not in allowed_states:
        raise _service_error(
            f"call_id {call_id} is {context.state}, not in the {phase} phase",
            "call_phase_mismatch",
            call_id=call_id,
            state=context.state,
            phase=phase,
        )
    session = registry.sessions.get(registry.resolve_session_id(call_id))
    owned = bool(
        (session is not None and session.state not in TERMINAL_STATES)
        or registry.artifact_for(call_id, "pending_invite") is not None
        or registry.resource_for(call_id, "preanswered") is not None
        or registry.bridge_link_for(call_id)
        or registry.resource_for(call_id, "softphone_media") is not None
    )
    if not owned:
        raise _service_error(
            f"call_id {call_id} is no longer active",
            "call_inactive",
            call_id=call_id,
        )
    if expected_state and context.state != expected_state:
        raise _service_error(
            f"call_id {call_id} is {context.state}, expected {expected_state}",
            "call_state_mismatch",
            call_id=call_id,
            actual=context.state,
            expected=expected_state,
        )
    if expected_sequence and context.sequence != expected_sequence:
        raise _service_error(
            f"call_id {call_id} sequence is {context.sequence}, expected {expected_sequence}",
            "call_sequence_mismatch",
            call_id=call_id,
            actual=context.sequence,
            expected=expected_sequence,
        )

    cancel_call_deadline(hass, call_id)
    armed_state = context.state
    armed_sequence = context.sequence

    def expired() -> None:
        if occurrence is not None and (not occurrence.current or call_projection(hass) is not registry):
            return
        current = registry.event_context(call_id)
        if current is None:
            return
        if not deadline_is_current(
            current.state,
            current.sequence,
            armed_state=armed_state,
            armed_sequence=armed_sequence,
        ):
            return
        fire_call_occurrence(
            hass, f"{phase}_timeout_requested", scope="automation_deadline", call_id=call_id,
            details={
                "phase": phase,
                "timeout": timeout,
                "armed_state": armed_state,
                "armed_sequence": armed_sequence,
            },
        )

    if session is None or not session.live:
        raise _service_error(
            f"call_id {call_id} is no longer active",
            "call_inactive",
            call_id=call_id,
        )
    deadline = CallDeadline(registry, session, f"deadline:{call_id}", expired)
    deadline.arm(registry.clock, timeout)
