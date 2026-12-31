# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant projections and delivery bookkeeping for PBX sessions."""

from __future__ import annotations



from dataclasses import dataclass, field
import logging
from types import MappingProxyType
from typing import Any, Literal, Mapping

from homeassistant.core import Context, HomeAssistant

from ..runtime.counterpart_display import counterpart_display
from ...pbx.call.session import CallToken, CallSession
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from ...drivers.sip.termination import observed_termination
from ...pbx.call.phases import LegKind, LegPhase, SessionPhase
from ..runtime.entry import require_runtime_data, runtime_data
from ...pbx.call.causes import TerminalReason
from ...pbx.call.snapshots import CallStateSnapshot


@dataclass(frozen=True, slots=True)
class CallProjectionEvent:
    """One immutable request to project an accepted session mutation."""

    token: CallToken
    scope: Literal["phone", "sip_bridge"]
    endpoint_id: str = ""
    leg_id: str = ""
    intent: TerminationIntent | None = None
    details: Mapping[str, Any] = field(default_factory=dict)
    snapshot: CallStateSnapshot | None = None


_RESERVED_FIELDS = {"state", "sip_state", "call_id", "caller", "callee", "endpoint_id"}
_LOGGER = logging.getLogger(__name__)


def _state_change_only(previous, current):
    """Keep the hold occurrence, but do not answer an established call again."""
    return previous == current or previous == "held" and current == "in_call"


def _browser_snapshot_leg(snapshot, endpoint_id):
    candidates = [leg for leg in snapshot.legs
                  if leg.kind is LegKind.BROWSER and leg.endpoint_id == endpoint_id]
    active = [leg for leg in candidates if leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]
    selected = active or candidates
    return selected[0] if len(selected) == 1 else None


class CallStatePublisher:
    """The sole adapter from committed session facts to HA call views.

    The registry batches each operation before publishing its committed
    inventory. Deliver it at that boundary: a fast 180 followed by 200 in the
    same event-loop turn must retain both ordered observations. No feature
    chooses a view, pushes state, or acknowledges a delivery on its own.
    """

    def __init__(self, hass, registry, *, before_delivery=None):
        self.before_delivery = before_delivery
        self.hass = hass
        self.registry = registry
        self.delivered = {}
        self.activities = {}
        self._incoming = {}
        self._active_snapshot = None
        self.unsubscribe = registry.subscribe_committed(self.changed)

    def changed(self, record):
        from .call_occurrence import committed_observation
        snapshot = record.snapshot
        token = (snapshot.call_id, snapshot.generation)
        if snapshot.phase == SessionPhase.TERMINATED.value:
            self.delivered.pop(token, None)
            self.activities.pop(token, None)
            self._incoming.pop(token, None)
            return
        with committed_observation(self.registry, snapshot):
            self._active_snapshot = snapshot
            try:
                if self.before_delivery is not None:
                    self.before_delivery(record)
                self.flush(token, snapshot=snapshot, activities=record.activities)
            finally:
                self._active_snapshot = None

    def should_publish_incoming(self, event, *, incoming: bool) -> bool:
        """Only suppress repeated projections of an unchanged incoming state."""
        token = (event.get("call_id"), event.get("generation"))
        key = (event["scope"], event.get("endpoint_id"))
        if not incoming or event["event_type"] != "state_changed" or token not in self.delivered:
            # An admitted offer or a transition starts a new observation for
            # this view, even on a return route to the same account.
            if views := self._incoming.get(token):
                views.pop(key, None)
            return incoming
        # A committed leg change can advance both counters without changing
        # anything visible to this phone or the aggregate SIP bridge.
        views = self._incoming.setdefault(token, {})
        previous = views.get(key)
        if previous is not None and previous.keys() == event.keys() and all(
            previous[name] == value for name, value in event.items() if name not in {"sequence", "revision"}
        ):
            return False
        views[key] = event
        return True

    def acknowledge(self, session, scope, endpoint_id="", *, snapshot=None):
        # Terminal events still publish after committed cleanup. They must not
        # retain this retired owner, even when acknowledging an older snapshot.
        if session.phase is SessionPhase.TERMINATED:
            return
        active = self._active_snapshot
        snapshot = snapshot or (active if active is not None and
            (active.call_id, active.generation) == (session.call_id, session.generation)
            else session.committed_state)
        if snapshot is not None:
            token = (session.call_id, session.generation)
            self.delivered.setdefault(token, {})[(scope, endpoint_id)] = snapshot

    def flush(self, token, *, snapshot, activities):
        from ...pbx.call.activity import CallActivityKind
        from .call_presentation import activity_details

        session = self.registry.get_session(token[0], generation=token[1])
        if session is None:
            self.delivered.pop(token, None)
            self.activities.pop(token, None)
            self._incoming.pop(token, None)
            return
        presentation = dict(snapshot.presentation_facts)
        projections = dict(snapshot.projection_facts)
        if snapshot.phase is SessionPhase.NEW or presentation.get("observation_only"):
            return
        runtime = require_runtime_data(self.hass)
        deliveries = self.delivered.setdefault(token, {})
        previous_activity = self.activities.get(token, 0)
        consumed = set()
        activities = tuple(item for item in activities
                           if item.sequence > previous_activity)
        endpoint_ids = set(snapshot.participants)
        endpoint_ids.update(leg.endpoint_id for leg in snapshot.legs if leg.endpoint_id)
        endpoint_ids.update(endpoint for scope, endpoint in deliveries if scope == "phone")
        projected_phone = False
        for endpoint_id in sorted(endpoint_ids):
            endpoint = runtime.endpoints.get(endpoint_id)
            if endpoint is None or not endpoint.supports_ha_client:
                continue
            leg = _browser_snapshot_leg(snapshot, endpoint_id)
            if (("phone", endpoint_id) not in deliveries and leg is None
                    and (not endpoint.kind.is_legacy_browser
                         or dict(snapshot.endpoint_roles).get(endpoint_id) == "group_candidate")):
                # Reserving a Dial candidate does not admit a participation.
                # In a transfer the retained Call is already established; its
                # state must not answer the target before its ringing leg exists.
                continue
            previous = deliveries.get(("phone", endpoint_id))
            if previous == snapshot:
                continue
            if endpoint.active_call_id and self.registry.resolve_session_id(endpoint.active_call_id) != session.call_id:
                continue
            details = dict(projections.get(endpoint_id, ()))
            participant_activities = [item for item in activities if item.endpoint_id == endpoint_id]
            if participant_activities:
                details.update(activity_details(participant_activities[-1]))
                # Native HA actions can run eagerly inside event delivery and
                # commit another state before this projection returns. Reserve
                # each occurrence before calling those external observers.
                consumed.update(item.sequence for item in participant_activities)
            if endpoint_id not in snapshot.participants:
                if ((previous is not None and endpoint_id in previous.participants)
                        or participant_activities):
                    publish_phone_departure(self.hass, session, endpoint_id,
                        snapshot=snapshot, **details)
                deliveries[("phone", endpoint_id)] = snapshot
                continue
            # A terminal leg can belong to a live fork or a continuing call.
            # Its own outcome releases the view; it never terminates the session.
            if previous is not None and not participant_activities:
                old_leg = next((item for item in previous.legs
                                if leg is not None and item.leg_id == leg.leg_id), None)
                previous_state = old_leg.state if old_leg is not None else previous.state
                current_state = leg.state if leg is not None else snapshot.state
                if _state_change_only(previous_state, current_state):
                    details["event_type"] = "state_changed"
            projected_phone = publish_phone_projection(self.hass, session, endpoint_id,
                leg_id=leg.leg_id if leg is not None else "", snapshot=snapshot,
                **details) or projected_phone
        aggregate = dict(projections.get("", ()))
        occurrences = [item for item in activities
                       if item.kind not in {CallActivityKind.PARTICIPANT_RELEASED, CallActivityKind.ATTEMPT_FAILED}]
        if occurrences:
            for activity in occurrences:
                if activity.sequence in consumed:
                    continue
                consumed.add(activity.sequence)
                publish_bridge_projection(self.hass, session, snapshot=snapshot,
                    **(aggregate | activity_details(activity)))
        elif (not projected_phone or dict(snapshot.topology).get("bridge_dest_call_id")
                or any(leg.kind in {LegKind.SIP, LegKind.ESPHOME, LegKind.TRUNK}
                       and (leg.role in {"caller", "trunk"}
                            or dict(snapshot.endpoint_roles).get(leg.endpoint_id) in {"source", "caller"})
                       and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
                       for leg in snapshot.legs)):
            # A native caller still needs the aggregate observation when a
            # browser wins. That topology has no second SIP dialog/link.
            previous = deliveries.get(("sip_bridge", ""))
            if previous != snapshot:
                if previous is not None and _state_change_only(previous.state, snapshot.state):
                    aggregate["event_type"] = "state_changed"
                publish_bridge_projection(self.hass, session, snapshot=snapshot, **aggregate)
        # A reentrant projection may already have delivered newer occurrences.
        # Consumption is monotonic; the outer operation cannot rewind it.
        self.activities[token] = max((item.sequence for item in activities), default=previous_activity)

    async def close(self):
        self.unsubscribe()
        self.delivered.clear()
        self.activities.clear()
        self._incoming.clear()


def publish_call_projection(
    hass: HomeAssistant,
    session: CallSession,
    event: CallProjectionEvent,
) -> bool:
    """Project one current generation without owning or changing its state."""

    runtime_data = require_runtime_data(hass)
    runtime = runtime_data.sip
    if runtime is None:
        return False
    current = runtime.get_session(
        event.token.call_id,
        generation=event.token.generation,
    )
    snapshot = event.snapshot
    live_projection = current is session and event.intent is None and (
        session.live or snapshot is not None)
    terminal_projection = bool(
        event.intent is not None
        and event.intent is session.termination_intent
        and session.phase is SessionPhase.TERMINATED
        and current is None
        and runtime.get_session(event.token.call_id) is None
        and runtime.is_terminated(
            event.token.call_id,
            generation=event.token.generation,
        )
    )
    if not live_projection and not terminal_projection:
        return False
    if event.scope == "phone":
        # A completed source can outlive the phone's handoff to another call.
        # Its terminal event must not clear that current owner's media view.
        endpoint = runtime_data.endpoints.get(event.endpoint_id)
        active_call_id = str(getattr(endpoint, "active_call_id", "") or "")
        if (
            active_call_id
            and runtime.resolve_session_id(active_call_id) != session.call_id
        ):
            return False
    state = event.intent.state if event.intent is not None else (
        snapshot.state if snapshot is not None else session.state)
    leg_id = event.leg_id
    legs = {leg.leg_id: leg for leg in snapshot.legs} if snapshot is not None else session.legs
    if not leg_id and event.scope == "phone" and f"browser:{event.endpoint_id}" in legs:
        leg_id = f"browser:{event.endpoint_id}"
    if leg_id:
        leg = legs.get(leg_id)
        if leg is None:
            return False
        state = event.intent.state if event.intent is not None else leg.state
    details = {
        key: value
        for key, value in event.details.items()
        if key not in _RESERVED_FIELDS
    }
    if event.intent is not None:
        # A feature's staged display detail cannot replace the terminal fact
        # already committed by the session owner.
        details.update(reason=event.intent.reason, terminal_reason=event.intent.reason,
                       terminal_detail=event.intent.detail)
        protocol = observed_termination(session)
        if protocol is not None:
            if protocol.status:
                details["sip_status_code"] = protocol.status
            if protocol.phrase:
                details["last_sip_reason"] = protocol.phrase
    publisher = runtime_data.services.get("state_publisher")
    if publisher is not None:
        publisher.acknowledge(session, event.scope, event.endpoint_id, snapshot=snapshot)
    metadata = dict(snapshot.presentation_facts) if snapshot is not None else session.metadata
    if metadata.get("dialed_target"):
        details.setdefault("dialed_target", metadata["dialed_target"])
    if metadata.get("connected_uri"):
        details.setdefault("connected_uri", metadata["connected_uri"])
    for key in ("connected_display_name", "caller_name"):
        if key in metadata:
            details.setdefault(key, metadata[key])
    if event.scope == "phone":
        from .browser_phone_runtime import _set_browser_phone_call_state

        endpoint = runtime_data.endpoints.get(event.endpoint_id)
        caller = snapshot.caller if snapshot is not None else session.caller
        # An invited member becomes the mixer's source on answer. The room
        # still called the phone, even after the inviter has disconnected.
        route_kind = snapshot.route_kind if snapshot is not None else session.route_kind
        if route_kind == "conference" and (room := metadata.get("conference_room")):
            caller = room
            details.update(direction="incoming", peer_name=room, caller_name=room)
            if state in {"in_call", "held"}:
                details.update(connected_party=room, answered_by=room)
        _set_browser_phone_call_state(
            hass,
            state,
            endpoint_id=event.endpoint_id,
            session_device_id=str(
                getattr(endpoint, "device_id", "")
                or metadata.get("session_device_id")
                or ""
            ),
            caller=caller,
            callee=snapshot.callee if snapshot is not None else session.callee,
            call_id=session.call_id,
            **details,
        )
    else:
        from .browser_phone_runtime import _set_sip_bridge_call_state

        _set_sip_bridge_call_state(
            hass,
            state,
            call_id=session.call_id,
            dest_call_id=str(dict(snapshot.topology).get("bridge_dest_call_id", "")
                if snapshot is not None else session.relations.bridge_dest_call_id or ""),
            caller=snapshot.caller if snapshot is not None else session.caller,
            callee=snapshot.callee if snapshot is not None else session.callee,
            **details,
        )
    return True


def publish_bridge_projection(
    hass: HomeAssistant,
    session: CallSession,
    *,
    intent: TerminationIntent | None = None,
    snapshot: CallStateSnapshot | None = None,
    **details: Any,
) -> bool:
    published = publish_call_projection(
        hass,
        session,
        CallProjectionEvent(
            session.token,
            "sip_bridge",
            intent=intent,
            details=MappingProxyType(dict(details)),
            snapshot=snapshot,
        ),
    )
    if published and session.live and session.phase is SessionPhase.ESTABLISHED:
        from ..diagnostics.media_route import bind_media_route_diagnostics

        bind_media_route_diagnostics(hass, require_runtime_data(hass).sip, session)
        from ..diagnostics.pbx_media_diagnostics import publish_media_processing

        publish_media_processing(hass, require_runtime_data(hass), session)
    return published


def publish_phone_departure(hass, session, endpoint_id, *, snapshot=None, **details):
    """Project a confirmed release without recreating a retired participant."""
    runtime = require_runtime_data(hass)
    if (runtime.sip.get_session(session.call_id, generation=session.generation) is not session
            or snapshot is None and not session.live
            or endpoint_id in (snapshot.participants if snapshot is not None else session.endpoint_claims)):
        return False
    endpoint = runtime.endpoints.get(endpoint_id)
    if endpoint is not None and endpoint.active_call_id not in {"", session.call_id}:
        return False
    from .call_presentation import browser_leg
    from ...pbx.call.observations import CallState
    from ...drivers.sip.outcomes import sip_public_state
    leg = (_browser_snapshot_leg(snapshot, endpoint_id) if snapshot is not None
           else browser_leg(session, endpoint_id))
    state = sip_public_state(leg.state) if leg is not None else CallState.CANCELLED
    if state not in {CallState.IDLE, CallState.BUSY, CallState.DECLINED,
                     CallState.CANCELLED, CallState.MEDIA_INCOMPATIBLE,
                     CallState.TRANSPORT_UNREACHABLE, CallState.AUTH_REQUIRED_UNSUPPORTED}:
        # A topology release can precede protocol retirement. It cannot keep
        # a released view ringing or connected, but a committed participant
        # outcome (busy/declined/etc.) must retain its own public state.
        state = CallState.CANCELLED
    from .browser_phone_runtime import _set_browser_phone_call_state
    _set_browser_phone_call_state(hass, state, endpoint_id=endpoint_id,
        call_id=session.call_id,
        caller=snapshot.caller if snapshot is not None else session.caller,
        callee=snapshot.callee if snapshot is not None else session.callee,
        **{"reason": "forwarded", "event_type": "state_changed", **details})
    return True


def publish_phone_projection(
    hass: HomeAssistant,
    session: CallSession,
    endpoint_id: str,
    *,
    leg_id: str = "",
    intent: TerminationIntent | None = None,
    snapshot: CallStateSnapshot | None = None,
    **details: Any,
) -> bool:
    return publish_call_projection(
        hass,
        session,
        CallProjectionEvent(
            session.token,
            "phone",
            endpoint_id,
            leg_id,
            intent,
            MappingProxyType(dict(details)),
            snapshot,
        ),
    )



def project_session_termination(
    hass: HomeAssistant,
    session: CallSession,
    intent: TerminationIntent,
) -> None:
    """Project one terminal session without taking lifecycle ownership."""
    from .call_occurrence import committed_observation

    with committed_observation(session.state_runtime, session.committed_state,
            context=session.controllers.context or Context()):
        _project_terminal_participants(hass, session, intent)


def _project_terminal_participants(hass, session, intent):

    metadata = session.metadata
    runtime = runtime_data(hass)
    directory = getattr(runtime, "directory", None)
    phone_endpoint_ids = {
        *(session.termination_participants or ()),
        str(session.participants.endpoint_id or "").strip(),
        *(
            str(value or "").strip()
            for value in (session.participants.ring_endpoint_ids or ())
        ),
        *(
            leg.endpoint_id
            for leg in session.legs.values()
            if leg.endpoint_id and leg.kind is LegKind.BROWSER
        ),
    }
    phone_endpoint_ids.discard("")
    remote = intent.initiator is TerminationInitiator.REMOTE_PEER
    protocol = observed_termination(session)
    event = (protocol.event.value if protocol is not None
             else "CANCEL" if intent.reason is TerminalReason.CANCELLED else "BYE")
    common = {
        "call_id": session.call_id,
        "reason": intent.reason,
        "origin": "remote" if remote else "self",
        "last_sip_event": event,
    }
    for key in ("connected_party", "connected_uri", "connected_display_name", "caller_name", "target_device_id", "sip_uri"):
        if value := str(metadata.get(key) or ""):
            common[key] = value
    if protocol is not None and protocol.status:
        common["sip_status_code"] = protocol.status
    phone_projected = False
    for endpoint_id in phone_endpoint_ids:
        if (session.termination_participants is not None
                and endpoint_id not in session.termination_participants):
            # Releasing an offer/participation already committed its own
            # result. Teardown of the continuing source cannot overwrite it.
            continue
        source = endpoint_id == session.participants.source_endpoint_id
        actor = intent.actor_endpoint_id
        details = {"direction": "outgoing" if source else "incoming"}
        if actor:
            details["origin"] = "self" if endpoint_id == actor else "remote"
        peer_name = counterpart_display(
            details.pop("peer_name", "")
            or (
                (metadata.get("connected_party") or session.callee)
                if endpoint_id == session.participants.source_endpoint_id
                else session.caller
                if endpoint_id == session.participants.dest_endpoint_id
                else session.caller
                if str(details.get("direction") or metadata.get("direction") or "")
                == "incoming"
                else session.caller
                if remote
                else session.callee
            ),
            fallback=session.callee if endpoint_id == session.participants.source_endpoint_id else session.caller,
            directory=directory,
            updated=bool(metadata.get("connected_uri") and endpoint_id == session.participants.source_endpoint_id),
            display_name=metadata.get("connected_display_name" if endpoint_id == session.participants.source_endpoint_id else "caller_name", ""),
        )
        direction = str(
            details.pop("direction", "") or metadata.get("direction") or ""
        )
        phone_projected = publish_phone_projection(
            hass,
            session,
            endpoint_id,
            intent=intent,
            peer_name=peer_name,
            direction=direction or ("incoming" if remote else ""),
            **(common | details),
        ) or phone_projected
    # A phone already handed to another call cannot carry this old terminal.
    # Keep that occurrence on the existing call event path without its cache.
    if session.relations.bridge_dest_call_id or not phone_projected:
        publish_bridge_projection(
            hass,
            session,
            intent=intent,
            peer_name=counterpart_display(metadata.get("connected_party"), fallback=session.callee,
                                          directory=directory, updated=bool(metadata.get("connected_uri")),
                                          display_name=metadata.get("connected_display_name", "")),
            target=session.callee,
            terminal_reason=intent.reason,
            route_kind=session.route_kind,
            **common,
        )
