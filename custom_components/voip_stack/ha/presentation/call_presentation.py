# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read the authoritative participants and media owners for HA presentation.

No feature chooses a public state or rebuilds a negotiated format here. The
projector reads the accepted contract and the descriptor actually attached to
the participant, including descriptors published before browser READY.
"""

from __future__ import annotations

from ...drivers.ws.frame_ports import document_video_port


from dataclasses import dataclass

from ...drivers.sip import calls as sip_calls


from ...drivers.ws.browser_media_descriptor import browser_media_descriptor
from ...pbx.call.activity import CallActivityKind
from ...core.audio_format import AudioFormat
from ...core.media.bridge import plan_browser_audio
from ...drivers.sip.dialog_observations import (
    SipClientObservation, connected_display_name, observed_call_contract, shown_connected_identity,
)
from ..runtime.counterpart_display import counterpart_display
from ...pbx.call.phases import LegKind, LegPhase, SessionPhase
from ...pbx.call.media import AcceptedLegMedia, MediaDirection
from ...pbx.call.session import CallLeg, CallSession


@dataclass(frozen=True, slots=True)
class AcceptedMediaView:
    """An endpoint perspective over immutable facts of one exact Leg."""

    accepted: AcceptedLegMedia
    local_side: bool
    document_media: AcceptedLegMedia | None = None

    @property
    def audio_direction(self) -> MediaDirection:
        """Read the selected side without interpreting a live SIP dialog."""
        flow = self.accepted.audio
        return flow.local if self.local_side else flow.remote

    @property
    def held(self) -> bool:
        """Render the endpoint's accepted hold, separately from Call phase."""
        return not self.audio_direction.receives or self.accepted.audio.remote_connection_held

    @property
    def receives_video(self) -> bool:
        """Read accepted receiving intent for the same participant perspective."""
        flow = (self.document_media.video if self.document_media is not None
            else self.accepted.video)
        if flow is None or flow.remote_connection_held:
            return False
        return (flow.local if self.local_side and self.document_media is None
            else flow.remote).receives

    @property
    def video_direction(self) -> MediaDirection:
        """Read the same endpoint's committed optional media direction."""
        flow = (self.document_media.video if self.document_media is not None
            else self.accepted.video)
        if flow is None:
            return MediaDirection.INACTIVE
        return flow.local if self.local_side and self.document_media is None else flow.remote


def accepted_media_view(
    session: CallSession,
    participant: CallLeg | None,
    *,
    wire_id: str = "",
    local_side: bool = False,
) -> AcceptedMediaView | None:
    """Resolve existing committed media within this Call's actual membership.

    A SIP account sees its remote direction. A document connected to one SIP
    peer sees that peer's local audio direction. Its video keeps the committed
    document frame direction, including camera consent without a SIP reoffer.
    Native-only and multi-output calls retain their own frame contract. Ambiguous peers are never chosen
    by lookup order or by a historical Call-ID alias.
    """
    selected = participant
    if participant is None or participant.kind is LegKind.BROWSER:
        peers = tuple(leg for leg in session.legs.values()
            if leg.kind is not LegKind.BROWSER
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            and leg.accepted_media is not None)
        exact = tuple(leg for leg in peers if wire_id and leg.sip_call_id == wire_id)
        offered = (session.legs.get(participant.offer_peer_leg_id)
            if participant is not None and participant.offer_peer_leg_id else None)
        if len(exact) == 1:
            selected = exact[0]
        elif offered is not None and any(offered is leg for leg in peers):
            selected = offered
        elif len(peers) == 1:
            selected = peers[0]
        if selected is not participant:
            local_side = True
        elif participant is not None:
            local_side = False
    facts = selected.accepted_media if selected is not None else None
    document_media = (participant.accepted_media
        if participant is not None and participant.kind is LegKind.BROWSER else None)
    return AcceptedMediaView(facts, local_side, document_media) if facts is not None else None


def browser_leg(session, endpoint_id, *, document_id="", leg_id=""):
    candidates = [leg for leg in session.legs.values()
                  if leg.kind is LegKind.BROWSER and leg.endpoint_id == endpoint_id
                  and (not document_id or leg.media_client_id == document_id)
                  and (not leg_id or leg.leg_id == leg_id)]
    active = [leg for leg in candidates if leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]
    selected = active or candidates
    return selected[0] if len(selected) == 1 else None


def _wire(fmt):
    return fmt.wire_token() if fmt is not None else ""


def _source_endpoint(session, endpoint_id):
    return bool(endpoint_id and (endpoint_id == session.participants.source_endpoint_id
        or session.endpoint_claims.get(endpoint_id) in {"source", "caller"}))


def offered_peer(session, endpoint_id):
    """Read the peer already selected by an outstanding participation offer."""
    peers = {leg.offer_peer_leg_id for leg in session.legs.values()
        if leg.endpoint_id == endpoint_id and leg.offer_peer_leg_id
        and leg.phase in {LegPhase.NEW, LegPhase.INVITING, LegPhase.RINGING}}
    if len(peers) != 1:
        return None
    peer = session.legs.get(next(iter(peers)))
    return peer if peer is not None and peer.phase not in {LegPhase.CLOSING, LegPhase.CLOSED} else None


def incoming_offer_fields(session, endpoint_id):
    """Expose hints only while this recipient has a live incoming offer."""
    if session is None or not session.live:
        return {}
    dial = session.artifacts.dial_attempt
    if dial is None or not dial.accepting or offered_peer(session, endpoint_id) is None:
        return {}
    offer = dial.incoming_presentation
    if offer is None:
        return {}
    return {"incoming_display_name": offer.display_name, "caller_number": offer.caller_number,
            "ringtone_source": offer.ringtone_source}


def _contract(runtime, session, descriptor):
    """Read the accepted signaling contract, including its video directions."""
    invite = descriptor.get("invite")
    if invite is not None:
        return invite
    return observed_call_contract(runtime.sip, session, runtime.services.get("udp_listener"))


def media_details(runtime, session, endpoint_id="", *, document_id="", leg_id=""):
    registry = runtime.sip
    if endpoint_id and not document_id and not leg_id:
        outputs = [leg for leg in session.legs.values()
            if leg.kind is LegKind.BROWSER and leg.endpoint_id == endpoint_id
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}]
        if len(outputs) > 1:
            # An account view can expose only media facts shared by its live
            # outputs. It never picks one document's grant or negotiated format.
            snapshots = [media_details(runtime, session, endpoint_id,
                document_id=leg.media_client_id, leg_id=leg.leg_id) for leg in outputs]
            return {key: value for key, value in snapshots[0].items()
                    if all(other.get(key) == value and key in other for other in snapshots[1:])}
    descriptor = browser_media_descriptor(registry, session.call_id, endpoint_id,
        document_id=document_id) or {}
    participant = browser_leg(session, endpoint_id, document_id=document_id, leg_id=leg_id) if endpoint_id else None
    observation = participant.media_observation if participant is not None else None
    contract = _contract(runtime, session, descriptor)
    state = participant.state if participant is not None else session.state
    pending_offer = bool(endpoint_id and state == "ringing"
        and not _source_endpoint(session, endpoint_id)
        and session.artifacts.pending_invite is not None)
    if pending_offer:
        contract = session.artifacts.pending_invite
    audio = descriptor.get("audio_leg")
    frames = descriptor.get("frame_audio")
    audio_contract = audio.contract if audio is not None and not audio.closed else contract
    client = sip_calls.sip_client_for(registry, session.call_id)
    details = {}
    if audio_contract is not None and getattr(audio_contract, "send_format", None) is not None:
        tx, rx = audio_contract.send_format, audio_contract.recv_format
        if frames is not None:
            details.update(selected_tx_format=frames.input_format.wire_token(),
                           selected_rx_format=frames.output_format.wire_token())
        elif isinstance(tx, AudioFormat) and isinstance(rx, AudioFormat):
            # A native document source has PCM formats, not RTP payloads. An
            # account without its own descriptor has no negotiated media to
            # project; in particular a retired participant cannot inherit the
            # surviving document's format during a membership change.
            if not endpoint_id:
                details.update(selected_tx_format=tx.wire_token(),
                               selected_rx_format=rx.wire_token())
        elif endpoint_id:
            audio = plan_browser_audio(tx, rx)
            details.update(selected_tx_format=audio.microphone.wire_token(),
                           selected_rx_format=audio.speaker.wire_token())
        else:
            details.update(selected_tx_format=tx.audio_format.wire_token(),
                           selected_rx_format=rx.audio_format.wire_token())
        endpoint = runtime.endpoints.get(endpoint_id) if endpoint_id else None
        video = (getattr(contract, "video_format", None)
            if not pending_offer or endpoint is None or endpoint.supports("video") else None)
        direction = str(descriptor.get("video_direction",
            getattr(contract, "local_video_direction", "inactive")))
        negotiated = bool(not pending_offer and video and (not descriptor or descriptor.get("local_video_rtp_port")
                                    or descriptor.get("video_stream")))
        requested = bool(video) if pending_offer else bool(
            session.metadata.get("video_requested") or descriptor.get("video_requested")
            or video is not None or client is not None and client.video_formats)
        failure = str(descriptor.get("video_failure_reason")
                      or session.metadata.get("video_failure_reason") or "")
        active = negotiated and direction != "inactive"
        if requested and not negotiated and state == "in_call" and not failure and (frames is None or audio is not None):
            failure = "remote_video_rejected"
        if not isinstance(tx, AudioFormat) and (frames is None or audio is not None):
            details.update(selected_tx_rtp_format=tx.wire_token(), selected_rx_rtp_format=rx.wire_token())
        details.update(
            audio_mode="full_duplex",
            video_offered=bool(pending_offer and video),
            video_requested=requested, video_negotiated=negotiated, video_active=active,
            video_status=("offered" if pending_offer and video else
                          "degraded" if failure and failure != "remote_video_rejected" else
                          "active" if active else "inactive" if negotiated
                          else "rejected" if requested and state == "in_call"
                          else "requested" if requested else "inactive"),
            video_failure_reason=failure,
            video_format=_wire(video),
            video_send_format=_wire(getattr(contract, "send_video_format", None)) if video is not None else "",
            video_receive_format=_wire(getattr(contract, "recv_video_format", None)) if video is not None else "",
            video_direction=direction if negotiated else "inactive",
        )
        from ...drivers.sip.sip_rtp_bridge import SipRtpRelay

        relay = registry.resource_for(session.call_id, "relay")
        if isinstance(relay, SipRtpRelay):
            from ...drivers.sip.bridge_video_state import committed_bridge_video_state

            video_relay = relay.video_relay
            target = sip_calls.sip_client_for(registry, registry.bridge_link_for(session.call_id))
            destination = target.dialog if target is not None else None
            applied = committed_bridge_video_state(video_relay,
                source_video=getattr(getattr(video_relay, "left", None), "video_format", video),
                destination_video=getattr(getattr(video_relay, "right", None), "video_format",
                                          getattr(destination, "video_format", None)),
                failure_reason=relay.video_failure_reason)
            details.update(applied.projection)
    if client is not None:
        signaling = SipClientObservation.capture(client)
        details.update(sip_status_code=signaling.status, sip_transport=signaling.transport)
        if signaling.remote_uri is not None:
            leg = sip_calls.client_leg_for(registry, client, call_id=session.call_id)
            details["sip_uri"] = shown_connected_identity(leg, client, "", signaling.remote_uri)[1]
        elif session.early_media_active:
            details["early_media"] = True
    status = int(details.get("sip_status_code") or 0)
    if state in {"ringing", "remote_ringing"} and not 100 <= status < 200:
        # A later datagram can already be accepted by the wire driver while
        # this earlier operation is committing its provisional observation.
        status = 180
    elif state == "in_call":
        status = 200
    details["sip_status_code"] = status
    details["last_sip_event"] = "SIP_RESPONSE" if details["sip_status_code"] else "INVITE"
    # Frame descriptors are local contracts, never invented RTP legs.
    if frames is not None:
        transport = descriptor.get("media_transport", "websocket")
        details.update(media_transport=transport,
            selected_tx_format=frames.input_format.wire_token(),
            selected_rx_format=frames.output_format.wire_token(),
            selected_tx_rtp_format=f"local/{transport}", selected_rx_rtp_format=f"local/{transport}")
    frame_video = descriptor.get("frame_video")
    relation = descriptor.get("native_video")
    if frame_video is not None:
        current_video = bool(relation is not None and relation.current
            and participant is not None and document_video_port(participant) is frame_video
            and not frame_video.closed and not frame_video.quiesced)
        direction = frame_video.direction if current_video else "inactive"
        negotiated = bool(current_video and descriptor.get("video_negotiated"))
        failure = str(descriptor.get("video_failure_reason") or "")
        details.update(video_requested=bool(descriptor.get("video_requested")),
            video_negotiated=negotiated, video_active=negotiated and direction != "inactive",
            video_direction=direction, video_format=frame_video.input_format.wire_token() if negotiated else "",
            video_send_format=frame_video.input_format.wire_token() if negotiated else "",
            video_receive_format=frame_video.output_format.wire_token() if negotiated else "",
            video_status="degraded" if failure else "active" if direction != "inactive" else "inactive",
            video_failure_reason=failure)
    elif descriptor.get("native_video_pending"):
        details.update(video_status="requested", video_failure_reason="",
            video_active=False, video_negotiated=False, video_direction="inactive")
    accepted = accepted_media_view(session, participant,
        wire_id=str(getattr(contract, "call_id", "")), local_side=participant is None)
    if accepted is not None:
        details.update(audio_direction=accepted.audio_direction.value,
            audio_connection_held=accepted.accepted.audio.remote_connection_held)
        if details.get("video_negotiated"):
            details["video_direction"] = accepted.video_direction.value
    if observation is not None:
        details.update(_media_observation_details(observation, details, state))
    return details


def _media_observation_details(observation, accepted, state):
    negotiated = bool(accepted.get("video_negotiated"))
    failure = observation.failure_detail
    details = {"video_failure_reason": failure, "media_renegotiations": observation.revision}
    if observation.video_requested is not None:
        details["video_requested"] = observation.video_requested
    details["video_status"] = ("degraded" if failure and negotiated else "rejected" if failure
        else "active" if accepted.get("video_active") else "inactive")
    if state == "in_call":
        details["last_sip_event"] = observation.method
    return details


def projection_details(runtime, session, endpoint_id=""):
    metadata = session.metadata
    source = _source_endpoint(session, endpoint_id)
    browser_origin = any(leg.kind is LegKind.BROWSER
        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
        and leg.endpoint_id in session.endpoint_claims
        and _source_endpoint(session, leg.endpoint_id) for leg in session.legs.values())
    callback_offer = source and any(leg.endpoint_id == endpoint_id and leg.role == "callback"
        and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED} for leg in session.legs.values())
    direction = ("incoming" if callback_offer or not source else "outgoing") if endpoint_id else str(
        metadata.get("direction") or ("outgoing" if browser_origin else "incoming"))
    destination_view = source or not endpoint_id
    peer_id = ((session.participants.dest_endpoint_id or session.participants.target_endpoint_id)
               if destination_view else session.participants.source_endpoint_id)
    pending_peer = offered_peer(session, endpoint_id) if endpoint_id else None
    if pending_peer is not None:
        peer_id = pending_peer.endpoint_id
    details = {key: metadata[key] for key in (
        "dialed_target", "connected_party", "connected_uri", "connected_display_name",
        "caller_name", "target_device_id", "source_endpoint_id", "dest_endpoint_id",
        "source_device_id", "route_source", "queue_id", "parking_slot", "announcement_id",
    ) if key in metadata}
    if peer_id:
        # Membership is the current identity after Dial or a transfer. A
        # device cached by an earlier route must not follow its replacement.
        peer = runtime.endpoints.get(str(peer_id))
        details["target_device_id"] = str(getattr(peer, "device_id", "") or "")
    participant = browser_leg(session, endpoint_id) if endpoint_id else None
    answered = (participant.phase is LegPhase.ANSWERED if participant is not None else any(
        leg.kind is LegKind.BROWSER and leg.endpoint_id == endpoint_id and leg.phase is LegPhase.ANSWERED
        for leg in session.legs.values()) if endpoint_id else session.phase is SessionPhase.ESTABLISHED)
    if destination_view and answered:
        destination_id = session.relations.bridge_dest_call_id
        client = None
        if destination_id:
            destination_leg = session.legs.get(destination_id)
            if destination_leg is not None:
                observed = sip_calls.sip_client_for(runtime.sip, destination_id)
                if (observed is not None and sip_calls.client_leg_for(
                        runtime.sip, observed, call_id=session.call_id) is destination_leg):
                    client = observed
        else:
            client = sip_calls.sip_client_for(runtime.sip, session.call_id)
        if client is not None:
            for key, value in (
                ("connected_party", getattr(client, "connected_party", "")),
                ("connected_uri", getattr(client, "connected_uri", "")),
                ("connected_display_name", connected_display_name(client)),
            ):
                if value and not details.get(key):
                    details[key] = value
        # A local group winner has no SIP client. Its admitted, answered leg
        # supplies the connected identity independently of the dialed group.
        peer = runtime.endpoints.get(str(peer_id or ""))
        if peer is not None and peer_id in session.endpoint_claims and any(
                leg.endpoint_id == peer_id and leg.phase is LegPhase.ANSWERED
                and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
                for leg in session.legs.values()):
            details.setdefault("connected_party", peer.name)
        if details.get("connected_party"):
            details["answered_by"] = details["connected_party"]
    elif endpoint_id and answered:
        descriptor = browser_media_descriptor(runtime.sip, session.call_id, endpoint_id) or {}
        contract = _contract(runtime, session, descriptor)
        caller = str(getattr(contract, "caller", "") or session.caller)
        if caller:
            details.setdefault("connected_party", caller)
            details["answered_by"] = caller
    details.update(direction=direction, route_kind=session.route_kind,
        peer_name=counterpart_display(details.get("connected_party") or session.callee if destination_view else session.caller,
            fallback=session.callee if destination_view else session.caller,
            endpoint=runtime.endpoints.get(str(peer_id or "")), directory=runtime.directory,
            updated=bool(destination_view and details.get("connected_uri")),
            display_name=details.get("connected_display_name" if destination_view else "caller_name", "")))
    if pending_peer is not None:
        peer = runtime.endpoints.get(peer_id)
        # A trunk caller has a real participating leg but no local account.
        # Keep its accepted From identity; an empty endpoint is not the callee.
        source_peer = (pending_peer.role in {"caller", "source", "trunk"}
                       or _source_endpoint(session, peer_id))
        peer_name = (peer.name if peer is not None else
                     (session.caller or details.get("caller_name")) if source_peer else session.callee)
        details.update(peer_name=peer_name, caller_name=peer_name,
            source_endpoint_id=peer_id)
    if destination_view and answered and details.get("peer_name"):
        # The accepted party and its resolved display belong to the same
        # observation. A logbook consumer must not fall back to the dialed
        # digits while the card already displays the known connected name.
        details["connected_party"] = details["answered_by"] = details["peer_name"]
    details.update(media_details(runtime, session, endpoint_id))
    if metadata.get("conference_room"):
        details.update(scope="conference", room=metadata["conference_room"],
                       peer_name=metadata["conference_room"], target=session.callee)
    if metadata.get("announcement_id"):
        details.update(answer_mode=metadata.get("answer_mode", "auto"),
                       audio_direction=metadata.get("audio_direction", "recvonly"))
    return details


def activity_details(activity):
    """Only this adapter maps domain occurrences onto the existing HA schema."""
    kind = activity.kind
    details = {"event_type": kind.value}
    if activity.destination:
        details["destination"] = activity.destination
    if activity.source:
        details["route_source"] = activity.source
    if kind is CallActivityKind.ACCOUNT_OFFERED:
        details.update(direction="incoming", account_username=activity.endpoint_id,
                       dest_account_username=activity.endpoint_id)
        if activity.destination:
            details.update(offered_group=activity.destination, offered_group_extension=activity.called_extension)
    elif kind is CallActivityKind.TRANSFERRED:
        details["last_sip_event"] = activity.source or "REFER"
    elif kind is CallActivityKind.FORWARDING:
        details["last_sip_event"] = "ROUTE_FORWARD"
    elif kind is CallActivityKind.PARKED:
        details["parking_slot"] = activity.slot
    elif kind is CallActivityKind.AUTOMATION_REQUESTED:
        details["called_extension"] = activity.called_extension
        if activity.queue_id and activity.queue_exit_reason:
            details.update(queue_id=activity.queue_id, queue_exit_reason=activity.queue_exit_reason)
        # This occurrence addresses the receiving application. The caller's
        # separate phone projection may legitimately be outgoing.
        details["direction"] = "incoming"
    elif kind is CallActivityKind.ROUTE_REQUESTED:
        details.update(route_request=True, phase="route_decision", expires_at=activity.deadline,
            decision_deadline=activity.deadline, decision_timeout_ms=activity.timeout_ms,
            caller_route=activity.caller_route, target_route=activity.target_route,
            dialed_target=activity.dialed_target, called_extension=activity.called_extension,
            target=activity.target, default_destination=activity.default_destination,
            fallback_destination=activity.fallback_destination, source_host=activity.source_host,
            source_account_username=activity.source_account_username,
            dest_account_username=activity.dest_account_username,
            source_extension=activity.source_extension, dest_extension=activity.dest_extension)
    elif kind is CallActivityKind.PARTICIPANT_RELEASED:
        details.update(event_type="state_changed", reason=activity.cause,
                       terminal_reason=activity.cause)
        intent = activity.termination_intent
        if intent is not None and intent.actor_endpoint_id:
            details["origin"] = "self" if activity.endpoint_id == intent.actor_endpoint_id else "remote"
        from ...pbx.call.causes import TerminalReason
        if activity.cause is TerminalReason.FORWARDED:
            details["last_sip_event"] = "ROUTE_FORWARD"
        if activity.destination:
            details["dialed_target"] = activity.destination
    return details
