# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Human-readable call decisions in Home Assistant's standard integration log."""

from __future__ import annotations

import logging

from ...core.trace import call_progress, format_call_message, trace_call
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
    if account := activity.activity_account or activity.endpoint_id:
        accounts.add(account)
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
    identity = activity.activity_account or activity.endpoint_id
    account = endpoint_name(identity) if identity else destination
    caller = dict(snapshot.event_facts).get("caller_number") or snapshot.caller
    if kind is CallActivityKind.ACCOUNT_OFFERED:
        return "Offered: %s -> %s", (caller, account)
    if kind is CallActivityKind.FORWARDING:
        if caller == destination:
            return None
        return "Forwarding: %s -> %s", (caller, destination)
    if kind is CallActivityKind.TRANSFERRED:
        return "Transferred: %s -> %s", (caller, account)
    if kind is CallActivityKind.PICKED_UP:
        parked = next((fact.slot for fact in reversed(snapshot.activities)
                       if fact.kind is CallActivityKind.PARKED and fact.slot), None)
        if parked:
            return "Picked up: %s -> Slot %s", (account, parked)
        return ("Picked up: %s", (account,)) if caller == account else ("Picked up: %s -> %s", (caller, account))
    if kind is CallActivityKind.PARKED:
        return "Parked: %s -> Slot %s", (caller, activity.slot)
    if kind is CallActivityKind.AUTOMATION_REQUESTED:
        return 'Automation: %s -> "%s"', (caller, destination)
    if kind is CallActivityKind.ROUTE_REQUESTED:
        return "Routing: %s -> %s", (caller, activity.dialed_target or destination)
    if kind is CallActivityKind.VOICEMAIL_RECORDING:
        return "Recording voicemail: %s -> %s", (caller, account)
    if kind is CallActivityKind.VOICEMAIL_MENU_READY:
        return "Voicemail menu: %s -> %s", (caller, account)
    if kind is CallActivityKind.PARTICIPANT_RELEASED:
        return "Left: %s | %s", (account, str(activity.cause or "Disconnected").replace("_", " "))
    return None


class CallStateTrace:
    """Log accepted transitions and operations from the same committed journal.

    Only the last observed phase of each live generation is retained. The
    Recorder owns history; the existing terminal occurrence owns call endings.
    """

    def __init__(self, registry, *, publish=None, endpoint_name=None, trunk_name=None, menu_choice=None):
        self.registry = registry
        self.publish = publish
        self.endpoint_name = endpoint_name or str
        self.trunk_name = trunk_name or str
        self.menu_choice = menu_choice
        self.states = {}
        self.unsubscribe = registry.subscribe_committed(self.changed)

    def emit(self, record, message, args, accounts=()):
        call_progress(_LOGGER, record.generation, message, *args)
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
        facts = dict(snapshot.event_facts)
        details = dict(dict(snapshot.projection_facts).get("", ()))
        inbound = facts.get("inbound_trunk_id")
        # A saved outgoing line can be present even on a purely local call.
        # The selected route, not the preference, tells us a trunk is in use.
        outbound = facts.get("outbound_trunk_id") if snapshot.route_kind == "trunk" else None
        caller = (facts.get("caller_number") if inbound else None) or snapshot.caller or "Caller"
        destination = snapshot.callee or facts.get("called_number")
        previous, answered, last_line, last_pair, last_ringing = self.states.get(token, ("", False, "", None, ()))
        line = (inbound, outbound)
        if not previous:
            trace_call(_LOGGER, record.call_id, "[%s] Call started", f"{record.generation:03d}")
        joined = tuple(leg for leg in snapshot.legs if leg.phase is LegPhase.ANSWERED)
        target = facts.get("dest_endpoint_id")
        peer = (self.endpoint_name(target) if target else
                details.get("connected_party") or details.get("answered_by") or destination)
        ringing = tuple(dict.fromkeys(self.endpoint_name(leg.endpoint_id) for leg in snapshot.legs
                        if leg.phase is LegPhase.RINGING and leg.endpoint_id and leg.role == "callee"))
        pair = None
        if (state == "in_call" and snapshot.answer_committed and len(joined) == 2 and caller != peer
                and not snapshot.application_active):
            pair = (caller, peer)
        self.states[token] = (state, answered or state in {"in_call", "held"}, line, pair, ringing)
        route = snapshot.route_kind
        service = {"automation": "IVR", "conference": "Conference", "queue": "Queue",
                   "ring_group": "Ring group", "paging": "Paging", "voicemail": "Voicemail"}.get(route)
        if service in {"Ring group", "Conference"} and not inbound and not previous:
            self.emit(record, '%s: %s -> "%s"', (service, caller, destination))
        if inbound and (not previous or inbound != last_line[0]):
            number = facts.get("called_number")
            target = f'{service} "{destination}"' if service else destination
            line_name = self.trunk_name(inbound)
            label = f'"{line_name}" ({number})' if number and number != destination else f'"{line_name}"'
            self.emit(record, "Incoming: %s -> Trunk %s -> %s", (caller, label, target))
        if outbound and (not previous or outbound != last_line[1]):
            self.emit(record, 'Outgoing: %s -> Trunk "%s" -> %s',
                      (caller, self.trunk_name(outbound), destination))
        if ringing and ringing != last_ringing:
            self.emit(record, "Ringing: %s -> %s", (caller, ", ".join(ringing)))
        transferred = next((item for item in record.activities if item.kind is CallActivityKind.TRANSFERRED), None)
        if pair and pair != last_pair:
            if transferred:
                self.emit(record, "Transferred: %s <-> %s", pair, activity_accounts(snapshot, transferred))
            else:
                self.emit(record, "%s: %s <-> %s", ("Resumed" if previous == "held" else "Connected", *pair))
        elif state != previous:
            if state == "calling" and not inbound and not outbound:
                self.emit(record, "Calling: %s -> %s", (caller, destination))
            elif (state in {"ringing", "remote_ringing"} and previous not in {"ringing", "remote_ringing"}
                  and not service and not ringing and (snapshot.legs or not snapshot.route_kind)):
                self.emit(record, "Ringing: %s -> %s", (caller, destination))
            elif state == "held":
                self.emit(record, "On hold: %s -> %s", (caller, peer))
            elif state == "in_call" and previous == "held":
                self.emit(record, "Resumed: %s -> %s", (caller, peer))
            elif state == "in_call" and not answered and not service:
                self.emit(record, "Answered: %s -> %s", (caller, peer))

        for activity in record.activities:
            if activity is transferred and pair and pair != last_pair:
                continue
            if inbound and service == "IVR" and activity.kind is CallActivityKind.AUTOMATION_REQUESTED:
                continue
            if activity.kind is CallActivityKind.FORWARDING and self.menu_choice is not None:
                digits = self.menu_choice(record, activity.destination)
                if digits is not None:
                    shown, selected = digits
                    if shown:
                        call_progress(_LOGGER, record.generation, 'DTMF: %s pressed "%s" -> %s',
                                      caller, shown, selected)
                    else:
                        call_progress(_LOGGER, record.generation, "DTMF: %s -> %s", caller, selected)
                    if self.publish is not None:
                        self.publish(record, format_call_message("DTMF: %s -> %s", caller,
                            selected), activity_accounts(snapshot, activity))
                    continue
            if (description := operation_message(snapshot, activity, self.endpoint_name)) is not None:
                message, args = description
                accounts = activity_accounts(snapshot, activity)
                if (activity.kind is CallActivityKind.ACCOUNT_OFFERED
                        or (activity.kind is CallActivityKind.PARTICIPANT_RELEASED and activity.cause in {"cancelled", "forwarded"})):
                    # An offer has not rung yet. Preserve it for account Activity
                    # without repeating every INVITE on the user's call timeline.
                    if self.publish is not None:
                        self.publish(record, format_call_message(message, *args), accounts)
                    trace_call(_LOGGER, record.call_id, message, *args)
                else:
                    self.emit(record, message, args, accounts)

    def close(self):
        self.unsubscribe()
        self.states.clear()
