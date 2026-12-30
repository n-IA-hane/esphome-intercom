# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish canonical call occurrences through the existing Home Assistant event bus."""

from __future__ import annotations

from ..runtime.entry import integration_services as _integration_services


from . import call_occurrence
from .occurrence_events import (
    _CANONICAL_STATES, fire_projected_event, fire_with_call_context, json_event_value,
)


import logging
from typing import Any

from homeassistant.core import Context, HomeAssistant

from ..runtime.event_types import CALL_ORIGINS, canonical_call_origin, is_logbook_call_summary
from ..configuration.const import (
    CALL_EVENT,
    SIP_CALL_ENDED_EVENT,
    SIP_CALL_STATE_EVENT,
    SIP_INCOMING_CALL_EVENT,
    SIP_ROUTE_REQUEST_EVENT,
)
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.call.observations import CallState
from ...pbx.call.causes import TerminalReason
from ...drivers.sip.outcomes import terminal_reason_fields
from ...drivers.sip.outcomes import sip_public_state as _sip_public_state
from ...core.trace import call_end_message, call_progress

_LOGGER = logging.getLogger("custom_components.voip_stack.websocket_api")


def _direction_for_local(local_name: str, caller: str, callee: str) -> str:
    local = (local_name or "").strip().lower()
    if local and local == (caller or "").strip().lower():
        return "outgoing"
    if local and local == (callee or "").strip().lower():
        return "incoming"
    return ""


def phone_projection_state(state: str, direction: str) -> str:
    """Project the same early SIP state from the selected phone's side."""
    state = _sip_public_state(state)
    return (
        CallState.REMOTE_RINGING.value
        if state == CallState.RINGING.value and direction == "outgoing"
        else state
    )


def canonical_session_fields(
    *,
    state: str,
    local_name: str = "",
    peer_name: str = "",
    caller: str = "",
    callee: str = "",
    direction: str = "",
    call_id: str = "",
) -> dict[str, str]:
    caller = (caller or "").strip()
    callee = (callee or "").strip()
    local_name = (local_name or "").strip()
    peer_name = (peer_name or "").strip()
    if not direction and caller and callee:
        direction = _direction_for_local(local_name, caller, callee)
    if not peer_name:
        peer_name = callee if direction == "outgoing" else caller
    if not local_name:
        local_name = caller if direction == "outgoing" else callee
    role = (
        "caller"
        if direction == "outgoing"
        else "callee"
        if direction == "incoming"
        else ""
    )
    sip_state = phone_projection_state(state, direction)
    return {
        "call_id": call_id or (f"{caller}<->{callee}" if caller and callee else ""),
        "caller": caller,
        "callee": callee,
        "local_name": local_name,
        "peer_name": peer_name,
        "direction": direction,
        "role": role,
        "state": sip_state,
        "sip_state": sip_state,
    }


def _call_event_type(state: str, reason: str | None = None, *, answered: bool = False) -> str:
    state = _sip_public_state(state)
    reason = (reason or "").strip().lower()
    if state in (CallState.RINGING.value, CallState.REMOTE_RINGING.value):
        return "ringing"
    if state == CallState.CALLING.value:
        return "outgoing"
    if state == CallState.IN_CALL.value:
        return "answered"
    if state in (
        "error",
        CallState.MEDIA_INCOMPATIBLE.value,
        CallState.TRANSPORT_UNREACHABLE.value,
        CallState.AUTH_REQUIRED_UNSUPPORTED.value,
    ):
        return "failed"
    if state in (
        CallState.IDLE.value,
        CallState.BUSY.value,
        CallState.DECLINED.value,
        CallState.CANCELLED.value,
    ):
        if reason == TerminalReason.TIMEOUT or (reason == TerminalReason.NO_ANSWER and not answered):
            return "missed"
        return "ended"
    return state or "state"


def fire_call_event(
    hass: HomeAssistant, payload: dict[str, Any], scope: str
) -> dict[str, Any]:
    event = json_event_value(payload) or {}
    state = str(event.get("state") or "").strip().lower()
    if state not in _CANONICAL_STATES:
        raise ValueError("Call lifecycle publication requires a canonical public state")
    # Scope identifies the state owner publishing this occurrence. Transport
    # provenance belongs in origin/source and must not replace the owner.
    event["scope"] = scope
    occurrence_origin = str(event.get("origin") or event["scope"]).strip()
    event.setdefault("direction", "")
    event.setdefault("caller", "")
    event.setdefault("callee", "")
    event.setdefault("dialed_target", event.get("target") or event.get("callee") or "")
    event.setdefault("route_kind", "")
    event["state"] = state
    event["sip_state"] = event["state"]
    call_id = str(event.get("call_id") or "").strip()
    registry = call_registry(hass)
    registry_fields = call_occurrence.event_fields(registry, call_id, state)
    # A later destination can time out after the caller was answered. Even
    # a duration rounded to zero records an answer on this call generation.
    answered = registry_fields.get("duration_seconds") is not None
    reason = event.get("reason") or event.get("terminal_reason")
    event["type"] = _call_event_type(
        state, str(reason) if reason is not None else None, answered=answered
    )
    if event["type"] in {"ended", "missed", "failed"} and event.get("call_id"):
        event.update(terminal_reason_fields(reason or event["state"],
            detail=event.get("terminal_detail", ""),
            sip_status=event.get("sip_status_code") or event.get("code") or 0))
        event["type"] = _call_event_type(state, event["reason"], answered=answered)
    # Both public names describe the committed lifecycle occurrence. Explicit
    # activity or unchanged-state occurrences keep their more specific type.
    event.setdefault("event_type", event["type"])
    session = registry.get_session(registry.resolve_session_id(call_id))
    publisher = _integration_services(hass).get("state_publisher")
    if (
        session is not None
        and publisher is not None
        and scope in {"session", "sip_bridge"}
    ):
        publisher.acknowledge(
            session,
            "phone" if scope == "session" else "sip_bridge",
            str(event.get("endpoint_id") or "") if scope == "session" else "",
        )
    forwardable_state = event["state"] in {
        "route_requested",
        CallState.CONNECTING.value,
        CallState.RINGING.value,
        CallState.REMOTE_RINGING.value,
    }
    event["automation_control"] = (
        "routable"
        if forwardable_state
        and (
            registry.artifact_for(call_id, "pending_invite") is not None
            or registry.artifact_for(call_id, "pending_route") is not None
        )
        else "ha_anchored"
        if call_id
        and (
            registry.event_context(call_id) is not None
            or registry.resolve_session_id(call_id) in registry.sessions
        )
        else "observed"
    )
    # ``endpoint_id``/``device_id`` identify the phone whose state is being
    # projected by _set_browser_phone_call_state().  A local browser call has
    # one canonical session plus two independently published phone legs; the
    # session metadata therefore must not replace the callee leg with the
    # caller identity.  Registry-owned source/destination/participant fields
    # still win and remain the authoritative call topology.
    for owner_key in ("endpoint_id", "device_id"):
        if event.get(owner_key) not in (None, ""):
            registry_fields.pop(owner_key, None)
    event.update(registry_fields)
    if event["event_type"] == "account_offered":
        # A launched member of a fork owns this offer even while the Call's
        # destination still names the group or a previously connected party.
        account = payload["dest_account_username"]
        event.update(endpoint_id=account, account_username=account, dest_endpoint_id=account,
                     dest_account_username=account, target_endpoint_id=account,
                     target_account_username=account, direction="incoming")
    from .trunk_events import add_trunk_names

    add_trunk_names(hass, event)
    call_origin = canonical_call_origin(
        event.get("ingress") or event.get("origin"),
        event.get("route_kind"),
    )
    event["actor"] = str(
        event.get("actor")
        or (
            occurrence_origin
            if occurrence_origin not in CALL_ORIGINS
            else event["scope"]
        )
    )
    event["ingress"] = call_origin
    event["origin"] = call_origin
    terminal_summary = is_logbook_call_summary(event)
    context = call_occurrence.ha_context(registry, call_id, event.get("generation"))
    if context is None and terminal_summary:
        # Cleanup may already have retired the session. Keep all event types
        # emitted for this terminal occurrence on one native Activity context.
        context = Context()
    projected = fire_with_call_context(hass, CALL_EVENT, event, context)
    fire_projected_event(hass, SIP_CALL_STATE_EVENT, projected, context)
    if scope == "session":
        # Media and phone publication are separate commits. Wake the exact
        # endpoint worker after the authoritative phone state is available;
        # RTP counters do not publish lifecycle or manufacture generations.
        from ..runtime.entry import runtime_data
        runtime = runtime_data(hass)
        audio = (runtime.media.sessions_for("audio").get((
            session.call_id if session is not None else call_id,
            str(event.get("endpoint_id") or ""))) if runtime is not None else None)
        if audio is not None:
            audio.update_event.set()
    if event.get("route_request") or event["state"] == "route_requested":
        fire_projected_event(hass, SIP_ROUTE_REQUEST_EVENT, projected, context)
    incoming = event.get("direction") == "incoming" and (
        event.get("route_request")
        or event["state"]
        in (
            "route_requested",
            CallState.CONNECTING.value,
            CallState.RINGING.value,
        )
    )
    if publisher is not None:
        incoming = publisher.should_publish_incoming(projected, incoming=incoming)
    if incoming:
        fire_projected_event(hass, SIP_INCOMING_CALL_EVENT, projected, context)
    if terminal_summary and registry.claim_terminal_summary(call_id):
        call_progress(_LOGGER, event.get("generation", 0), "%s", call_end_message(event))
        from ..runtime.entity_identity import shared_entity_ids

        # Recorder filters raw identity before its Logbook describer runs.
        # Associate this one terminal summary with the real PBX Call entity;
        # adding the entity only inside the describer is too late for Activity.
        summary = dict(projected)
        if entity_id := shared_entity_ids(hass)["call_event"]:
            summary["entity_id"] = entity_id
        fire_projected_event(hass, SIP_CALL_ENDED_EVENT, summary, context)
    return event
