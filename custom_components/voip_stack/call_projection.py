"""Home Assistant projections and delivery bookkeeping for PBX sessions."""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
from types import MappingProxyType
from typing import Any, Literal, Mapping

from homeassistant.core import HomeAssistant

from .counterpart_display import counterpart_display
from .endpoint_session import (
    CallToken,
    CleanupStage,
    EndpointCallSession,
    LegKind,
    LegPhase,
    SipTerminationDisposition,
    TerminationInitiator,
    SessionPhase,
    TerminationIntent,
)
from .runtime_data import require_runtime_data, runtime_data
from .fsm import TerminalReason


@dataclass(frozen=True, slots=True)
class CallProjectionEvent:
    """One immutable request to project an accepted session mutation."""

    token: CallToken
    scope: Literal["phone", "sip_bridge"]
    endpoint_id: str = ""
    leg_id: str = ""
    intent: TerminationIntent | None = None
    details: Mapping[str, Any] = field(default_factory=dict)


_RESERVED_FIELDS = {"state", "sip_state", "call_id", "caller", "callee", "endpoint_id"}
_LOGGER = logging.getLogger(__name__)


def _state_change_only(previous, current):
    """Keep the hold occurrence, but do not answer an established call again."""
    return previous == current or previous == "held" and current == "in_call"


class CallStatePublisher:
    """The sole adapter from committed session facts to HA call views.

    The registry batches each operation before publishing its committed
    inventory. Deliver it at that boundary: a fast 180 followed by 200 in the
    same event-loop turn must retain both ordered observations. No feature
    chooses a view, pushes state, or acknowledges a delivery on its own.
    """

    def __init__(self, hass, registry):
        self.hass = hass
        self.registry = registry
        self.delivered = {}
        self.activities = {}
        self.unsubscribe = registry.subscribe_state(self.changed)

    def changed(self, snapshot):
        token = (snapshot.call_id, snapshot.generation)
        if snapshot.phase == SessionPhase.TERMINATED.value:
            self.delivered.pop(token, None)
            self.activities.pop(token, None)
            return
        self.flush(token)

    def acknowledge(self, session, scope, endpoint_id=""):
        if session.committed_state is not None and session.live:
            token = (session.call_id, session.generation)
            self.delivered.setdefault(token, {})[(scope, endpoint_id)] = session.committed_state

    def flush(self, token):
        from .call_activity import CallActivityKind
        from .call_presentation import activity_details, browser_leg, projection_details

        session = self.registry.get_session(token[0], generation=token[1])
        if session is None or not session.live or session.committed_state is None:
            self.delivered.pop(token, None)
            self.activities.pop(token, None)
            return
        snapshot = session.committed_state
        if session.phase is SessionPhase.NEW or session.metadata.get("event_only"):
            return
        runtime = require_runtime_data(self.hass)
        deliveries = self.delivered.setdefault(token, {})
        consumed = self.activities.setdefault(token, set())
        activities = tuple(item for item in snapshot.activities
                           if item.sequence not in consumed)
        endpoint_ids = set(snapshot.participants)
        endpoint_ids.update(leg.endpoint_id for leg in snapshot.legs if leg.endpoint_id)
        endpoint_ids.update(endpoint for scope, endpoint in deliveries if scope == "phone")
        projected_phone = False
        for endpoint_id in sorted(endpoint_ids):
            endpoint = runtime.endpoints.get(endpoint_id)
            if endpoint is None or not endpoint.supports_ha_client:
                continue
            leg = browser_leg(session, endpoint_id)
            if (("phone", endpoint_id) not in deliveries and not endpoint.kind.is_softphone
                    and leg is None):
                continue
            previous = deliveries.get(("phone", endpoint_id))
            if previous == snapshot:
                continue
            if endpoint.active_call_id and self.registry.resolve_session_id(endpoint.active_call_id) != session.call_id:
                continue
            details = projection_details(runtime, session, endpoint_id)
            participant_activities = [item for item in activities if item.endpoint_id == endpoint_id]
            if participant_activities:
                details.update(activity_details(participant_activities[-1]))
                # Native HA actions can run eagerly inside event delivery and
                # commit another state before this projection returns. Reserve
                # each occurrence before calling those external observers.
                consumed.update(item.sequence for item in participant_activities)
            if endpoint_id not in session.endpoint_claims:
                if ((previous is not None and endpoint_id in previous.participants)
                        or participant_activities):
                    publish_phone_departure(self.hass, session, endpoint_id, **details)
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
                leg_id=leg.leg_id if leg is not None else "", **details) or projected_phone
        aggregate = projection_details(runtime, session)
        occurrences = [item for item in activities
                       if item.kind is not CallActivityKind.PARTICIPANT_RELEASED]
        if occurrences:
            for activity in occurrences:
                if activity.sequence in consumed:
                    continue
                consumed.add(activity.sequence)
                publish_bridge_projection(self.hass, session, **(aggregate | activity_details(activity)))
        elif (not projected_phone or session.metadata.get("bridge_dest_call_id")
                or any(leg.kind in {LegKind.SIP, LegKind.ESPHOME, LegKind.TRUNK}
                       and (leg.role in {"caller", "trunk"}
                            or session.endpoint_claims.get(leg.endpoint_id) in {"source", "caller"})
                       and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
                       for leg in session.legs.values())):
            # A native caller still needs the aggregate observation when a
            # browser wins. That topology has no second SIP dialog/link.
            previous = deliveries.get(("sip_bridge", ""))
            if previous != snapshot:
                if previous is not None and _state_change_only(previous.state, snapshot.state):
                    aggregate["event_type"] = "state_changed"
                publish_bridge_projection(self.hass, session, **aggregate)
        # A reentrant projection may already have delivered newer occurrences.
        # Consumption is monotonic; the outer operation cannot rewind it.
        consumed.update(item.sequence for item in activities)

    async def close(self):
        self.unsubscribe()
        self.delivered.clear()
        self.activities.clear()


def bind_state_publisher(hass, registry):
    if registry.component("state_publisher") is None:
        publisher = CallStatePublisher(hass, registry)
        registry.adopt_component("state_publisher", publisher, closer=publisher.close)


def _bind_media_route_diagnostics(hass, registry, session) -> None:
    """Keep the existing projection attached to its current relay owner."""
    from .sip_rtp_bridge import SipRtpRelay

    token = session.token

    def bind(resource):
        relay = resource.value
        if not resource.name.startswith("relay:") or not isinstance(relay, SipRtpRelay):
            return
        relay.bind_video_processing_observer()
        name = f"media_route_projection:{id(resource):x}"
        if any(item.name == name for item in session.resources):
            return

        def current():
            return (not relay._stop_requested and session.owns(token) and session.state == "in_call"
                    and registry.get_session(token.call_id, generation=token.generation) is session
                    and any(item is resource and item.value is relay for item in session.resources))

        def changed(route):
            if relay.on_media_route_changed is not changed or not current():
                return
            publish_media_route(hass, session.call_id, route)

        def processing_changed():
            if relay.on_media_processing_changed is not processing_changed or not current():
                return
            from .pbx_media_diagnostics import publish_media_processing

            data = runtime_data(hass)
            if data is not None:
                publish_media_processing(hass, data, session)
            session.state_changed()

        def close(_reason):
            if relay.on_media_route_changed is changed:
                relay.on_media_route_changed = None
            if relay.on_media_processing_changed is processing_changed:
                relay.on_media_processing_changed = None

        session.add_resource(name, changed, close, stage=CleanupStage.OBSERVER)
        relay.on_media_route_changed = changed
        relay.on_media_processing_changed = processing_changed

    for resource in tuple(session.resources):
        bind(resource)


def publish_media_route(hass: HomeAssistant, call_id: str, route: str) -> None:
    """Keep the committed bridge decision in PBX diagnostics only."""
    if route not in {"direct", "ha_transcoding"}:
        raise ValueError("invalid committed media route")
    data = runtime_data(hass)
    if data is None or data.sip is None:
        return
    session = data.sip.get_session(call_id)
    if session is None or not session.live or session.state != "in_call":
        return
    _bind_media_route_diagnostics(hass, data.sip, session)
    # Local media endpoints such as Assist share relay lifecycle ownership,
    # but do not expose a relay's media-route decision.
    if any(
        resource.name.startswith("relay:")
        and getattr(resource.value, "media_route", None) == "ha_transcoding"
        for resource in session.resources
    ):
        route = "ha_transcoding"
    session.update_metadata(committed_media_route=route)
    from .pbx_media_diagnostics import publish_media_processing

    publish_media_processing(hass, data, session)



def publish_call_projection(
    hass: HomeAssistant,
    session: EndpointCallSession,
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
    live_projection = current is session and session.live and event.intent is None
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
    state = event.intent.public_state if event.intent is not None else session.state
    leg_id = event.leg_id
    if not leg_id and event.scope == "phone" and f"browser:{event.endpoint_id}" in session.legs:
        leg_id = f"browser:{event.endpoint_id}"
    if leg_id:
        leg = session.legs.get(leg_id)
        if leg is None:
            return False
        state = event.intent.public_state if event.intent is not None else leg.state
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
        if event.intent.response_status:
            details["sip_status_code"] = event.intent.response_status
        if event.intent.response_reason:
            details["last_sip_reason"] = event.intent.response_reason
    publisher = runtime.component("state_publisher")
    if publisher is not None:
        publisher.acknowledge(session, event.scope, event.endpoint_id)
    metadata = session.metadata
    if metadata.get("dialed_target"):
        details.setdefault("dialed_target", metadata["dialed_target"])
    if metadata.get("connected_uri"):
        details.setdefault("connected_uri", metadata["connected_uri"])
    for key in ("connected_display_name", "caller_name"):
        if key in metadata:
            details.setdefault(key, metadata[key])
    if event.scope == "phone":
        from .browser_phone_runtime import _set_ha_softphone_call_state

        endpoint = runtime_data.endpoints.get(event.endpoint_id)
        _set_ha_softphone_call_state(
            hass,
            state,
            endpoint_id=event.endpoint_id,
            session_device_id=str(
                getattr(endpoint, "device_id", "")
                or metadata.get("session_device_id")
                or ""
            ),
            caller=session.caller,
            callee=session.callee,
            call_id=session.call_id,
            **details,
        )
    else:
        from .browser_phone_runtime import _set_sip_bridge_call_state

        _set_sip_bridge_call_state(
            hass,
            state,
            call_id=session.call_id,
            dest_call_id=str(metadata.get("bridge_dest_call_id") or ""),
            caller=session.caller,
            callee=session.callee,
            **details,
        )
    return True


def publish_bridge_projection(
    hass: HomeAssistant,
    session: EndpointCallSession,
    *,
    intent: TerminationIntent | None = None,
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
        ),
    )
    if published and session.live and session.state == "in_call":
        _bind_media_route_diagnostics(hass, require_runtime_data(hass).sip, session)
        from .pbx_media_diagnostics import publish_media_processing

        publish_media_processing(hass, require_runtime_data(hass), session)
    return published


def publish_phone_departure(hass, session, endpoint_id, **details):
    """Project a confirmed release without recreating a retired participant."""
    runtime = require_runtime_data(hass)
    if (runtime.sip.get_session(session.call_id, generation=session.generation) is not session
            or not session.live or endpoint_id in session.endpoint_claims):
        return False
    endpoint = runtime.endpoints.get(endpoint_id)
    if endpoint is not None and endpoint.active_call_id not in {"", session.call_id}:
        return False
    from .call_presentation import browser_leg
    from .fsm import CallState, sip_public_state
    leg = browser_leg(session, endpoint_id)
    state = sip_public_state(leg.state) if leg is not None else CallState.CANCELLED
    if state not in {CallState.IDLE, CallState.BUSY, CallState.DECLINED,
                     CallState.CANCELLED, CallState.MEDIA_INCOMPATIBLE,
                     CallState.TRANSPORT_UNREACHABLE, CallState.AUTH_REQUIRED_UNSUPPORTED}:
        # A topology release can precede protocol retirement. It cannot keep
        # a released view ringing or connected, but a committed participant
        # outcome (busy/declined/etc.) must retain its own public state.
        state = CallState.CANCELLED
    from .browser_phone_runtime import _set_ha_softphone_call_state
    _set_ha_softphone_call_state(hass, state, endpoint_id=endpoint_id,
        call_id=session.call_id, caller=session.caller, callee=session.callee,
        **{"reason": "forwarded", "event_type": "state_changed", **details})
    return True


def publish_phone_projection(
    hass: HomeAssistant,
    session: EndpointCallSession,
    endpoint_id: str,
    *,
    leg_id: str = "",
    intent: TerminationIntent | None = None,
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
        ),
    )



def project_session_termination(
    hass: HomeAssistant,
    session: EndpointCallSession,
    intent: TerminationIntent,
) -> None:
    """Project one terminal session without taking lifecycle ownership."""

    metadata = session.metadata
    runtime = runtime_data(hass)
    directory = getattr(runtime, "directory", None)
    phone_endpoint_ids = {
        str(metadata.get("endpoint_id") or "").strip(),
        *(
            str(value or "").strip()
            for value in (metadata.get("ring_endpoint_ids") or ())
        ),
        *(
            leg.endpoint_id
            for leg in session.legs.values()
            if leg.endpoint_id and leg.kind is LegKind.BROWSER
        ),
    }
    phone_endpoint_ids.discard("")
    remote = intent.initiator is TerminationInitiator.REMOTE_PEER
    event = (
        "SIP_RESPONSE"
        if intent.sip_disposition is SipTerminationDisposition.FINAL_RESPONSE
        else "CANCEL"
        if intent.reason == TerminalReason.CANCELLED.value
        else "BYE"
    )
    common = {
        "call_id": session.call_id,
        "reason": intent.reason,
        "origin": "remote" if remote else "self",
        "last_sip_event": event,
    }
    for key in ("connected_party", "connected_uri", "connected_display_name", "caller_name", "target_device_id", "sip_uri"):
        if value := str(metadata.get(key) or ""):
            common[key] = value
    if intent.response_status:
        common["sip_status_code"] = intent.response_status
    phone_projected = False
    for endpoint_id in phone_endpoint_ids:
        if (session.termination_participants is not None
                and endpoint_id not in session.termination_participants):
            # Releasing an offer/participation already committed its own
            # result. Teardown of the continuing source cannot overwrite it.
            continue
        source = endpoint_id == metadata.get("source_endpoint_id")
        actor = metadata.get("termination_endpoint_id")
        details = {"direction": "outgoing" if source else "incoming"}
        if actor:
            details["origin"] = "self" if endpoint_id == actor else "remote"
        peer_name = counterpart_display(
            details.pop("peer_name", "")
            or (
                (metadata.get("connected_party") or session.callee)
                if endpoint_id == metadata.get("source_endpoint_id")
                else session.caller
                if endpoint_id == metadata.get("dest_endpoint_id")
                else session.caller
                if str(details.get("direction") or metadata.get("direction") or "")
                == "incoming"
                else session.caller
                if remote
                else session.callee
            ),
            fallback=session.callee if endpoint_id == metadata.get("source_endpoint_id") else session.caller,
            directory=directory,
            updated=bool(metadata.get("connected_uri") and endpoint_id == metadata.get("source_endpoint_id")),
            display_name=metadata.get("connected_display_name" if endpoint_id == metadata.get("source_endpoint_id") else "caller_name", ""),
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
    if metadata.get("bridge_dest_call_id") or (
        not phone_projected and session.route_kind
    ):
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
