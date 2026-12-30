# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish application occurrences against the exact committed Call generation."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.core import HomeAssistant

from ...pbx.call.observations import CallState
from ..runtime.entry import call_runtime_artifacts as call_registry
from ..configuration.const import CALL_EVENT
from . import call_occurrence


_CANONICAL_STATES = frozenset(state.value for state in CallState) | {"route_requested"}
_LIFECYCLE_EVENT_TYPES = frozenset({"answered", "ended", "missed", "failed", "outgoing", "state"})
_AUTOMATION_OCCURRENCES = frozenset({"calling_timeout_requested", "ringing_timeout_requested"})
_OCCURRENCE_RESERVED_FIELDS = frozenset({
    "event", "event_type", "type", "state", "sip_state", "scope", "call_id", "endpoint_id",
    "generation", "revision", "sequence", "terminal_reason", "terminal_detail",
})


def json_event_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [json_event_value(item) for item in value]
    if isinstance(value, tuple):
        return [json_event_value(item) for item in value]
    if isinstance(value, dict):
        return {
            str(key): clean
            for key, item in value.items()
            if (clean := json_event_value(item)) is not None
        }
    return None


def fire_with_call_context(
    hass: HomeAssistant,
    event_type: str,
    payload: dict[str, Any],
    context: Any | None,
) -> dict[str, Any]:
    """Resolve account fields once for this occurrence and its derived events."""

    from .account_fields import ha_event_payload

    projected = ha_event_payload(hass, payload)
    fire_projected_event(hass, event_type, projected, context)
    return projected


def fire_projected_event(
    hass: HomeAssistant,
    event_type: str,
    projected: dict[str, Any],
    context: Any | None,
) -> None:
    """Keep each bus listener's event fields separate from the shared projection."""
    data = projected.copy()
    if context is None:
        hass.bus.async_fire(event_type, data)
    else:
        hass.bus.async_fire(event_type, data, context=context)


def fire_call_occurrence(
    hass: HomeAssistant,
    occurrence: str,
    *,
    scope: str,
    call_id: str = "",
    endpoint_id: str = "",
    generation: int | None = None,
    details: dict[str, Any] | None = None,
    on_published: Callable[[dict[str, Any]], None] | None = None,
) -> None:
    """Publish an application fact without deciding a call's lifecycle.

    The application supplies the occurrence and its own details. The adapter
    reads committed call/participant state after the enclosing operation. A
    room occurrence without a call remains a room occurrence; it cannot claim
    a terminal summary or arm a phone policy by pretending to be a SIP result.
    """
    occurrence = str(occurrence or "").strip()
    if not occurrence or occurrence in _CANONICAL_STATES | _LIFECYCLE_EVENT_TYPES:
        raise ValueError("An application occurrence must be distinct from call lifecycle")
    detail_fields = json_event_value(details or {})
    if _OCCURRENCE_RESERVED_FIELDS.intersection(detail_fields):
        raise ValueError("Application details cannot supply canonical call fields")
    call_id = str(call_id or "").strip()
    endpoint_id = str(endpoint_id or "").strip()
    registry = call_registry(hass)
    session = registry.get_session(registry.resolve_session_id(call_id)) if call_id else None
    if generation is not None and (not call_id
            or call_occurrence.event_fields(registry, call_id, "")["generation"] != generation):
        return

    def publish() -> None:
        # A queued membership event cannot acquire a replacement call that
        # happens to reuse the identifier before the enclosing batch commits.
        current = registry.get_session(registry.resolve_session_id(call_id)) if call_id else None
        if current is not None and current is not session:
            return
        if generation is not None and call_occurrence.event_fields(registry, call_id, "")["generation"] != generation:
            return
        event = dict(detail_fields, event=occurrence, type=occurrence,
            event_type=occurrence if occurrence in _AUTOMATION_OCCURRENCES else "application_occurrence",
            scope=scope)
        if call_id:
            snapshot = session.committed_state if session is not None else None
            context = registry.event_context(call_id)
            state = snapshot.state if snapshot is not None else context.state if context is not None else ""
            leg = None
            if snapshot is not None:
                matching = [item for item in snapshot.legs
                    if (item.endpoint_id == endpoint_id if endpoint_id else
                        call_id in (item.leg_id, item.sip_call_id))]
                if not matching and not endpoint_id and len(snapshot.legs) == 1:
                    matching = list(snapshot.legs)
                leg = matching[0] if len(matching) == 1 else None
                if leg is not None:
                    state = leg.state
                event.update(caller=snapshot.caller, callee=snapshot.callee,
                    route_kind=snapshot.route_kind)
            event.update(call_occurrence.event_fields(registry, call_id, state))
            event["call_id"] = snapshot.call_id if snapshot is not None else call_id
            if snapshot is not None:
                event.update(generation=snapshot.generation, revision=snapshot.revision,
                    sequence=snapshot.sequence, pbx_phase=snapshot.phase, owner=snapshot.owner)
            if leg is not None and leg.endpoint_id:
                event["endpoint_id"] = leg.endpoint_id
            if state in _CANONICAL_STATES:
                event.update(state=state, sip_state=state)
        fire_with_call_context(hass, CALL_EVENT, event,
            call_occurrence.ha_context(registry, call_id, event.get("generation")) if call_id else None)
        if on_published is not None:
            on_published(dict(event))

    registry.publish_after_state_commit(publish)
