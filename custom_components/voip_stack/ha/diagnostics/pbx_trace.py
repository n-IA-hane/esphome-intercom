"""Human-readable call decisions in Home Assistant's standard integration log."""

from __future__ import annotations

import logging

from ...core.trace import format_call_message, trace_call
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.phases import LegPhase, SessionPhase

_LOGGER = logging.getLogger(__name__)

# These are operation occurrences, not another lifecycle or a wire trace.
_EXPLICIT_ACCOUNT = {
    CallActivityKind.ACCOUNT_OFFERED,
    CallActivityKind.PARTICIPANT_RELEASED,
}


def activity_accounts(snapshot, activity):
    """Select admitted participants and the explicitly affected account.

    Reserved group candidates are not participants in an actual offer yet.
    An account released or offered by this operation must not receive another
    candidate's outcome merely because it shares a ring group.
    """
    if activity.kind in _EXPLICIT_ACCOUNT:
        return (activity.endpoint_id,) if activity.endpoint_id else ()
    accounts = participating_accounts(snapshot)
    if activity.endpoint_id:
        accounts.add(activity.endpoint_id)
    return tuple(sorted(accounts))


def participating_accounts(snapshot):
    """Select current parties without including unoffered ring-group candidates."""
    roles = dict(snapshot.endpoint_roles)
    accounts = {identity for identity in snapshot.participants
                if roles.get(identity) != "group_candidate"}
    accounts.update(leg.endpoint_id for leg in snapshot.legs
                    if leg.endpoint_id and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED})
    return accounts


def operation_message(snapshot, activity, endpoint_name):
    """Describe only accepted operation facts, not an inferred SIP result."""
    kind = activity.kind
    destination = activity.destination or activity.target or activity.called_extension or snapshot.callee
    account = endpoint_name(activity.endpoint_id) if activity.endpoint_id else destination
    if kind is CallActivityKind.ACCOUNT_OFFERED:
        if activity.destination and activity.destination != account:
            return "Call offered to %s via %s", (account, activity.destination)
        return "Call offered to %s", (account,)
    if kind is CallActivityKind.FORWARDING:
        return "Forwarding call to %s", (destination,)
    if kind is CallActivityKind.TRANSFERRED:
        return "Call transferred to %s", (destination,)
    if kind is CallActivityKind.PICKED_UP:
        return ("Call picked up by %s", (account,)) if activity.endpoint_id else ("Call picked up", ())
    if kind is CallActivityKind.PARKED:
        return "Call parked in slot %s", (activity.slot,)
    if kind is CallActivityKind.AUTOMATION_REQUESTED:
        return "Automation requested for %s", (destination,)
    if kind is CallActivityKind.ROUTE_REQUESTED:
        return "Route requested for %s", (activity.dialed_target or destination,)
    if kind is CallActivityKind.VOICEMAIL_RECORDING:
        return "Recording voicemail for %s", (account,)
    if kind is CallActivityKind.VOICEMAIL_MENU_READY:
        return "Voicemail menu ready for %s", (account,)
    if kind is CallActivityKind.PARTICIPANT_RELEASED:
        return "Participant %s released: %s", (account, str(activity.cause or "").replace("_", " "))
    return None


class CallStateTrace:
    """Log accepted transitions and operations from the same committed journal.

    Only the last observed phase of each live generation is retained. The
    Recorder owns history; the existing terminal occurrence owns call endings.
    """

    def __init__(self, registry, *, publish=None, endpoint_name=None, trunk_name=None):
        self.registry = registry
        self.publish = publish
        self.endpoint_name = endpoint_name or str
        self.trunk_name = trunk_name or str
        self.states = {}
        self.unsubscribe = registry.subscribe_committed(self.changed)

    def emit(self, record, message, args, accounts=()):
        trace_call(_LOGGER, record.call_id, message, *args, level=logging.INFO)
        if self.publish is not None:
            self.publish(record, format_call_message(message, *args), accounts)

    def changed(self, record):
        snapshot = record.snapshot
        token = (snapshot.call_id, snapshot.generation)
        if snapshot.phase is SessionPhase.TERMINATED:
            self.states.pop(token, None)
            return
        if snapshot.phase is SessionPhase.NEW or dict(snapshot.presentation_facts).get("observation_only"):
            return

        state = str(snapshot.state)
        if state in {"routing", "route_requested"}:
            state = "routing"
        elif state in {"established", "answered", "in_call"}:
            state = "in_call"
        if snapshot.phase is SessionPhase.HELD:
            state = "held"
        previous, answered = self.states.get(token, ("", False))
        self.states[token] = (state, answered or state in {"in_call", "held"})
        labels = {
            "routing": "routing",
            "calling": "calling",
            "ringing": "ringing",
            "remote_ringing": "remote ringing",
            "connecting": "connecting",
            "held": "on hold",
        }
        label = labels.get(state)
        if state == "in_call":
            label = "resumed" if previous == "held" else None if answered else "answered"
        if label and state != previous:
            facts = dict(snapshot.event_facts)
            caller = snapshot.caller
            callee = facts.get("called_number") or snapshot.callee
            inbound = facts.get("inbound_trunk_id")
            if inbound:
                self.emit(record, "Incoming call from %s to %s via %s: %s",
                          (caller, callee, self.trunk_name(inbound), label))
            else:
                self.emit(record, "Call from %s to %s: %s", (caller, callee, label))

        for activity in record.activities:
            if (description := operation_message(snapshot, activity, self.endpoint_name)) is not None:
                message, args = description
                # Context is essential when several calls are active in INFO.
                self.emit(record, "%s to %s: " + message,
                          (snapshot.caller, snapshot.callee, *args),
                          activity_accounts(snapshot, activity))

    def close(self):
        self.unsubscribe()
        self.states.clear()
