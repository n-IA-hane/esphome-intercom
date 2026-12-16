# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish the established HA event for a digit admitted by its live Call."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from ...pbx.call.observations import CallState
from ...pbx.call.session import CallSession
from ...pbx.runtime.registry import CallRegistry
from ..runtime.event_types import CALL_EVENT_SCHEMA_VERSION, canonical_call_origin
from ..configuration.const import SIP_DTMF_EVENT
from . import call_occurrence


def publish_dtmf_event(
    hass: HomeAssistant,
    registry: CallRegistry,
    session: CallSession,
    *,
    call_id: str,
    dest_call_id: str,
    caller: str,
    callee: str,
    side: str,
    digit: str,
    transport: str,
) -> None:
    """Publish one canonical in-dialog DTMF occurrence."""

    source_is_caller = side == "left"
    event_context = registry.event_context(call_id)
    state = (
        event_context.state if event_context is not None else CallState.IN_CALL.value
    )
    session_metadata = session.metadata
    call_origin = canonical_call_origin(
        session.routing_origin.ingress or session.routing_origin.origin,
        session.route_kind,
    )
    payload = {
        "schema_version": CALL_EVENT_SCHEMA_VERSION,
        "event_type": "dtmf",
        "state": state,
        "sip_state": state,
        "call_id": call_id,
        "dest_call_id": dest_call_id,
        "caller": caller,
        "callee": callee,
        "source": caller if source_is_caller else callee,
        "source_leg": "caller" if source_is_caller else "callee",
        "side": side,
        "digit": digit,
        "transport": transport,
        "direction": str(session_metadata.get("direction") or "incoming"),
        "scope": "sip_bridge",
        "actor": "sip_bridge",
        "ingress": call_origin,
        "origin": call_origin,
        "route_kind": session.route_kind,
        "automation_control": "ha_anchored",
    }
    payload.update(call_occurrence.event_fields(registry, call_id, state))
    from .trunk_events import add_trunk_names

    add_trunk_names(hass, payload)
    # An application reports its own accepted menu choice or PIN entry.
    if session.control.application is None:
        from ..diagnostics.keypad import keypad_progress
        keypad_progress(hass, session.generation, payload["source"], "DTMF received", digit)
    context = registry.ha_context(call_id)
    if context is None:
        hass.bus.async_fire(SIP_DTMF_EVENT, payload)
    else:
        hass.bus.async_fire(SIP_DTMF_EVENT, payload, context=context)
