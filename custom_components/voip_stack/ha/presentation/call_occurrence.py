# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Versioned HA event fields derived from committed Call facts.

Presentation data is opaque to the Call owner. Account membership and absorbed
call correlation come from their typed owners, including after retirement.
"""

from __future__ import annotations

from typing import Any
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

from ..runtime.event_types import CALL_EVENT_SCHEMA_VERSION
from ...pbx.call.session import CallEventContext
from ...pbx.call.observations import TERMINAL_STATES
from ...pbx.call.phases import SessionPhase


_PRESENTATION_KEYS = (
    "device_id", "source_device_id", "dest_device_id", "target_device_id",
    "called_number", "called_number_raw", "called_number_source",
    "caller_number", "caller_name",
)
_INBOUND_PRESENTATION_KEYS = frozenset(_PRESENTATION_KEYS[4:])
_COMMITTED = ContextVar("voip_committed_observation", default=None)


def _task():
    try:
        return asyncio.current_task()
    except RuntimeError:
        return None


@contextmanager
def committed_observation(registry, snapshot, *, context=None):
    """Keep one record's event identity through synchronous HA projection.

The context grants no command authority. A task launched by an observer cannot
inherit it as its own event identity; its later work observes its own commit.
"""
    if context is None:
        context = ha_context(registry, snapshot.call_id, snapshot.generation)
    token = _COMMITTED.set((registry, snapshot, _task(), context))
    try:
        yield
    finally:
        _COMMITTED.reset(token)


def ha_context(registry, call_id, generation):
    """Keep provenance on the exact projected generation and synchronous task."""
    current = _COMMITTED.get()
    if current is not None and current[0] is registry and current[2] is _task():
        snapshot = current[1]
        if (snapshot.call_id, snapshot.generation) == (call_id, generation):
            return current[3]
    session = registry.get_session(registry.resolve_session_id(call_id), generation=generation)
    return registry.ha_context(call_id) if session is not None else None


def capture_event_facts(registry, session):
    fields = _event_fields(registry, session.call_id, session.state)
    fields["route_history"] = tuple(tuple(item.items()) for item in fields["route_history"])
    if "participant_endpoint_ids" in fields:
        fields["participant_endpoint_ids"] = tuple(fields["participant_endpoint_ids"])
    return tuple(fields.items())


def capture_terminal_presentation(session) -> dict[str, Any]:
    """Retain only public presentation, never a source of Call authority."""
    fields = {key: session.metadata[key] for key in _PRESENTATION_KEYS
            if key in session.metadata
            and (key in _INBOUND_PRESENTATION_KEYS or session.metadata[key] not in (None, ""))}
    if (intent := session.termination_intent) is not None and intent.reason:
        fields["terminal_reason"] = intent.reason.value
    return fields


def identity_fields(session=None, *, context=None) -> dict[str, Any]:
    if session is not None:
        participants = session.participants
        origin = session.routing_origin
        outbound = session.policy.outbound_trunk_id
        claimed = session.endpoint_claims
        fields = capture_terminal_presentation(session)
        absorbed_into = session.absorbed_into_call_id
        absorbed = session.absorbed_call_ids
    else:
        context = context or CallEventContext()
        participants = context.terminal_participants
        origin = context.terminal_origin
        outbound = context.terminal_outbound_trunk_id
        claimed = context.terminal_endpoint_ids
        fields = dict(context.terminal_presentation)
        absorbed_into = context.terminal_absorbed_into_call_id
        absorbed = context.terminal_absorbed_call_ids
    for name in ("endpoint_id", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id"):
        if value := getattr(participants, name):
            fields[name] = value
    fields.update(origin.as_metadata())
    if origin.ingress == "trunk" or origin.origin == "trunk":
        fields["inbound_trunk_id"] = origin.inbound_trunk_id
    if outbound:
        fields["outbound_trunk_id"] = outbound
    endpoint_ids = participants.endpoint_ids | frozenset(claimed)
    if endpoint_ids:
        fields["participant_endpoint_ids"] = sorted(endpoint_ids)
    if absorbed_into:
        fields["absorbed_into_call_id"] = absorbed_into
    if absorbed:
        fields["absorbed_call_ids"] = list(absorbed)
    return fields


def event_fields(registry, call_id: str, state: str) -> dict[str, Any]:
    """Read the public schema without admitting a mutation or a command."""
    current = _COMMITTED.get()
    if current is not None and current[0] is registry and current[2] is _task():
        snapshot = current[1]
        if snapshot.call_id == call_id and snapshot.event_facts:
            fields = dict(snapshot.event_facts)
            fields["route_history"] = [dict(item) for item in fields["route_history"]]
            if "participant_endpoint_ids" in fields:
                fields["participant_endpoint_ids"] = list(fields["participant_endpoint_ids"])
            return fields
    return _event_fields(registry, call_id, state)


def _event_fields(registry, call_id: str, state: str) -> dict[str, Any]:
    call_id = str(call_id or "").strip()
    state = str(state or "").strip()
    if not call_id:
        return {
            "schema_version": CALL_EVENT_SCHEMA_VERSION,
            "sequence": 0, "revision": 0, "generation": 0, "pbx_phase": "",
            "owner": "", "previous_state": "", "route_history": [],
        }
    call_id = registry.observation_session_id(call_id)
    session = registry.sessions.get(call_id)
    terminal = registry.terminated_call_ids.get(call_id)
    summary = terminal[1] if terminal is not None else None
    if session is None:
        context = summary if summary is not None else CallEventContext()
        revision = context.terminal_revision
        generation = terminal[0] if terminal is not None else 0
        phase = SessionPhase.TERMINATED.value
        owner = "terminal"
    else:
        context = session.event_context
        revision = session.revision
        generation = session.generation
        phase = session.phase.value
        owner = session.owner
    fields = {
        "schema_version": CALL_EVENT_SCHEMA_VERSION,
        "sequence": context.sequence,
        "revision": revision,
        "generation": generation,
        "pbx_phase": phase,
        "owner": owner,
        "previous_state": context.previous_state,
        "route_history": [dict(item) for item in context.route_history],
    }
    if state in TERMINAL_STATES and context.duration_seconds is not None:
        fields["duration_seconds"] = context.duration_seconds
    fields.update(identity_fields(session, context=context))
    return fields
