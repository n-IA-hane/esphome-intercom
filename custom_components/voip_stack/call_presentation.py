"""Read the authoritative participants and media owners for HA presentation.

No feature chooses a public state or rebuilds a negotiated format here. The
projector reads the accepted contract and the descriptor actually attached to
the participant, including descriptors published before browser READY.
"""

from .browser_media_descriptor import browser_media_descriptor
from .call_activity import CallActivityKind
from .core.media.bridge import plan_browser_audio
from .counterpart_display import connected_display_name, counterpart_display
from .endpoint_session import LegKind, LegPhase


def browser_leg(session, endpoint_id):
    candidates = [leg for leg in session.legs.values()
                  if leg.kind is LegKind.BROWSER and leg.endpoint_id == endpoint_id]
    return next((leg for leg in candidates
                 if leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}),
                candidates[-1] if candidates else None)


def _wire(fmt):
    return fmt.wire_token() if fmt is not None else ""


def _source_endpoint(session, endpoint_id):
    return bool(endpoint_id and (endpoint_id == session.metadata.get("source_endpoint_id")
        or session.endpoint_claims.get(endpoint_id) in {"source", "caller"}))


def _contract(registry, session, descriptor):
    """Read the accepted signaling contract, including its video directions."""
    invite = descriptor.get("invite")
    if invite is not None:
        return invite
    client = registry.sip_client_for(session.call_id)
    if client is not None:
        if client.dialog is not None:
            return client.dialog
        tag = session.metadata.get("browser_early_media_tag")
        if tag:
            return client.early_dialogs.get(tag)
    source = registry.source_sip_client_for(session.call_id)
    if source is not None and source.dialog is not None:
        return source.dialog
    manager = registry.component("udp_listener")
    if manager is not None:
        invite = manager.invite_for_call(session.call_id)
        if invite is not None:
            return invite
    return session.artifacts.pending_invite or session.artifacts.caller_invite


def _local_connection_details(runtime, session, endpoint_id):
    connection = runtime.sip.resource_for(session.call_id, "browser_connection")
    if (connection is None or connection.closed.is_set()
            or endpoint_id not in {connection.caller_endpoint_id, connection.callee_endpoint_id}):
        return None
    from .local_softphone_runtime import LOCAL_AUDIO_FORMAT, LOCAL_VIDEO_FORMAT

    snapshot = connection.snapshot()
    source = endpoint_id == snapshot.caller_endpoint_id
    peer_id = snapshot.callee_endpoint_id if source else snapshot.caller_endpoint_id
    endpoint = runtime.endpoints.get(endpoint_id)
    peer = runtime.endpoints.get(peer_id)
    state = snapshot.state_for(endpoint_id).value
    video_direction = snapshot.video_direction_for(endpoint_id) if state == "in_call" else "inactive"
    return {
        "peer_name": getattr(peer, "name", "") or (session.callee if source else session.caller),
        "local_name": getattr(endpoint, "name", "") or endpoint_id,
        "direction": "outgoing" if source else "incoming",
        "role": "caller" if source else "callee",
        "media_transport": "websocket",
        "source_endpoint_id": snapshot.caller_endpoint_id,
        "dest_endpoint_id": snapshot.callee_endpoint_id,
        "target_device_id": getattr(peer, "device_id", ""),
        "selected_tx_format": LOCAL_AUDIO_FORMAT.wire_token() if state == "in_call" else "",
        "selected_rx_format": LOCAL_AUDIO_FORMAT.wire_token() if state == "in_call" else "",
        "audio_mode": "full_duplex", "audio_direction": "sendrecv",
        "video_offered": snapshot.video_requested,
        "video_requested": snapshot.video_requested,
        "video_negotiated": snapshot.video_enabled,
        "video_active": state == "in_call" and video_direction != "inactive",
        "video_format": LOCAL_VIDEO_FORMAT if snapshot.video_enabled else "",
        "video_send_format": LOCAL_VIDEO_FORMAT if snapshot.video_enabled else "",
        "video_receive_format": LOCAL_VIDEO_FORMAT if snapshot.video_enabled else "",
        "video_direction": video_direction,
        "sip_status_code": 200 if state == "in_call" else 180 if state == "ringing" else 0,
        "last_sip_event": "LOCAL_ANSWER" if state == "in_call" else "LOCAL_INVITE",
    }


def media_details(runtime, session, endpoint_id=""):
    registry = runtime.sip
    descriptor = browser_media_descriptor(registry, session.call_id, endpoint_id) or {}
    participant = browser_leg(session, endpoint_id) if endpoint_id else None
    observation = participant.media_observation if participant is not None else None
    if endpoint_id:
        local = _local_connection_details(runtime, session, endpoint_id)
        if local is not None:
            if observation is not None:
                local.update(_media_observation_details(observation, local, participant.state))
            return local
    contract = _contract(registry, session, descriptor)
    state = participant.state if participant is not None else session.state
    pending_offer = bool(endpoint_id and state == "ringing"
        and not _source_endpoint(session, endpoint_id)
        and session.artifacts.pending_invite is not None)
    if pending_offer:
        contract = session.artifacts.pending_invite
    audio = descriptor.get("audio_leg")
    audio_contract = audio.contract if audio is not None and not audio.closed else contract
    client = registry.sip_client_for(session.call_id)
    details = {}
    if audio_contract is not None and getattr(audio_contract, "send_format", None) is not None:
        tx, rx = audio_contract.send_format, audio_contract.recv_format
        if endpoint_id:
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
        if requested and not negotiated and state == "in_call" and not failure:
            failure = "remote_video_rejected"
        details.update(
            selected_tx_rtp_format=tx.wire_token(), selected_rx_rtp_format=rx.wire_token(),
            audio_mode="full_duplex",
            audio_direction=getattr(audio_contract, "local_audio_direction", "sendrecv"),
            audio_connection_held=bool(getattr(audio_contract, "remote_audio_connection_held", False)),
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
        from .sip_rtp_bridge import SipRtpRelay

        relay = registry.resource_for(session.call_id, "relay")
        if isinstance(relay, SipRtpRelay):
            from .bridge_video_state import committed_bridge_video_state

            video_relay = relay.video_relay
            target = registry.sip_client_for(registry.bridge_link_for(session.call_id))
            destination = target.dialog if target is not None else None
            applied = committed_bridge_video_state(video_relay,
                source_video=getattr(getattr(video_relay, "left", None), "video_format", video),
                destination_video=getattr(getattr(video_relay, "right", None), "video_format",
                                          getattr(destination, "video_format", None)),
                failure_reason=relay.video_failure_reason)
            details.update(applied.projection)
    if client is not None:
        details.update(sip_status_code=getattr(client, "last_sip_status_code", 0),
                       sip_transport=str(getattr(client, "signaling_transport", "")).lower())
        if client.dialog is not None:
            details["sip_uri"] = str(getattr(client.dialog, "remote_uri", ""))
        if session.metadata.get("browser_early_media_tag") and client.dialog is None:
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
    frames = descriptor.get("frame_audio")
    if frames is not None:
        details.update(media_transport="websocket",
            selected_tx_format=frames.input_format.wire_token(),
            selected_rx_format=frames.output_format.wire_token(),
            selected_tx_rtp_format="local/websocket", selected_rx_rtp_format="local/websocket")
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
    direction = ("outgoing" if source else "incoming") if endpoint_id else str(
        metadata.get("direction") or ("outgoing" if browser_origin else "incoming"))
    destination_view = source or not endpoint_id
    peer_id = ((metadata.get("dest_endpoint_id") or metadata.get("target_endpoint_id"))
               if destination_view else metadata.get("source_endpoint_id"))
    details = {key: metadata[key] for key in (
        "dialed_target", "connected_party", "connected_uri", "connected_display_name",
        "caller_name", "target_device_id", "source_endpoint_id", "dest_endpoint_id",
        "source_device_id", "route_source", "queue_id", "parking_slot", "announcement_id",
    ) if key in metadata}
    participant = browser_leg(session, endpoint_id) if endpoint_id else None
    answered = (participant.state if participant is not None else session.state) == "in_call"
    if destination_view and answered:
        client = runtime.sip.sip_client_for(session.call_id)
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
                leg.endpoint_id == peer_id and leg.state == "in_call"
                and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
                for leg in session.legs.values()):
            details.setdefault("connected_party", peer.name)
        if details.get("connected_party"):
            details["answered_by"] = details["connected_party"]
    elif endpoint_id and answered:
        descriptor = browser_media_descriptor(runtime.sip, session.call_id, endpoint_id) or {}
        contract = _contract(runtime.sip, session, descriptor)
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
        details.update(answer_mode="auto", audio_direction="recvonly")
    return details


def activity_details(activity):
    """Only this adapter maps domain occurrences onto the existing HA schema."""
    kind = activity.kind
    details = {"event_type": kind.value}
    if activity.destination:
        details["destination"] = activity.destination
    if activity.source:
        details["route_source"] = activity.source
    if kind is CallActivityKind.TRANSFERRED:
        details["last_sip_event"] = activity.source or "REFER"
    elif kind is CallActivityKind.FORWARDING:
        details["last_sip_event"] = "ROUTE_FORWARD"
    elif kind is CallActivityKind.PARKED:
        details["parking_slot"] = activity.slot
    elif kind is CallActivityKind.AUTOMATION_REQUESTED:
        details["called_extension"] = activity.called_extension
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
        from .fsm import TerminalReason
        if activity.cause is TerminalReason.FORWARDED:
            details["last_sip_event"] = "ROUTE_FORWARD"
        if activity.destination:
            details["dialed_target"] = activity.destination
    return details
