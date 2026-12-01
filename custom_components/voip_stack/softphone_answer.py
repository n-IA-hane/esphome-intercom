"""Transactional inbound answering for Home Assistant browser phones."""

from __future__ import annotations

from .core.media.bridge import plan_browser_audio

import asyncio
import logging

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from .call_projection import publish_phone_projection
from .call_scope import application_owns_browser_answer, endpoint_call_ids, pending_routes
from .config import transport_config
from .const import CONF_VIDEO_CAMERA_SEND
from .fsm import CallState, TerminalReason
from .endpoint_session import TerminationIntent
from .endpoint_termination import EndpointTerminationHandler
from .inbound_answer import AnswerTransaction
from .media_ports import (
    allocate_sip_rtp_port,
    release_media_reservation,
    reserve_sip_video_media,
)
from .peer_snapshot import async_advertise_host
from .runtime_data import (
    call_runtime_artifacts,
    conference_component,
    sip_endpoint_manager,
    sip_endpoint_runtime,
)
from .route_decisions import set_pending_route_decision
from .service_errors import service_error as _service_error
from .sip_runtime import send_final_response
from .softphone_commands import BrowserCallCommand, bind_service_call_controller
from .core.video_rtp import RtpSenderState


_LOGGER = logging.getLogger(__name__)


async def async_answer_browser_call(
    hass: HomeAssistant,
    call: ServiceCall,
    command: BrowserCallCommand,
) -> None:
    """Answer one inbound browser call using a single transactional owner."""

    endpoint_id = command.endpoint_id
    browser_endpoint = command.endpoint
    local_name = command.endpoint_name
    endpoint_device_id = command.device_id
    call_id = command.call_id
    registry = command.registry
    paging = registry.resource_for(call_id, "browser_paging") if call_id else None
    if paging is not None:
        if paging.endpoint_id != endpoint_id:
            raise ServiceValidationError("This paging call belongs to another phone")
        paging.accept(call)
        return
    if call_id and registry.resolve_session_id(call_id) in registry.sessions:
        session = registry.sessions[registry.resolve_session_id(call_id)]
        if application_owns_browser_answer(session):
            raise ServiceValidationError("The call is already handled by an application")
        bind_service_call_controller(
            registry,
            call_id,
            call,
            endpoint_id=endpoint_id,
        )
    accept_video = bool(call.data.get("accept_video", True))
    camera_send_requested = bool(
        accept_video and transport_config(hass).get(CONF_VIDEO_CAMERA_SEND, False)
    ) and bool(call.data.get("send_video", False))

    # A browser ring-group member resolves its own pending candidate before
    # the generic forwarding guard. The fork controller then commits the only
    # winner and cancels every sibling B-leg.
    if call_id and call_id in pending_routes(hass):
        set_pending_route_decision(
            hass,
            {
                "call_id": call_id,
                "action": "answer_ha",
                "endpoint_id": endpoint_id,
                "media_client_id": str(call.data.get("media_client_id") or ""),
                "send_video": camera_send_requested,
                **({"accept_video": accept_video} if "accept_video" in call.data else {}),
            },
        )
        return

    from .local_softphone_bridge import LocalBridgeError
    from .local_softphone_runtime import local_softphone_bridge

    local_bridge = local_softphone_bridge(hass)
    if local_bridge is not None and local_bridge.get_call(call_id) is not None:
        local_artifacts = call_runtime_artifacts(hass).artifacts_for(call_id)
        if local_artifacts is not None and local_artifacts.forward_claim:
            raise _service_error(
                f"call_id {call_id} is being forwarded", "call_forwarding", call_id=call_id,
            )
        try:
            local_bridge.answer(
                call_id,
                endpoint_id,
                str(call.data.get("media_client_id") or ""),
                enable_video_send=camera_send_requested,
                accept_video=accept_video,
            )
        except LocalBridgeError as err:
            raise _service_error(
                str(err),
                "local_phone_operation_failed",
            ) from err
        return

    artifacts = call_runtime_artifacts(hass)
    call_artifacts = artifacts.artifacts_for(call_id)
    forward_task = artifacts.task_for(call_id, "forward")
    forward_claimed = bool(call_artifacts and call_artifacts.forward_claim)
    group_answer_commit = bool(call_artifacts and call_artifacts.answer_commit)
    if not group_answer_commit and (
        forward_claimed or (forward_task is not None and not forward_task.done())
    ):
        raise _service_error(
            f"call_id {call_id} is being forwarded",
            "call_forwarding",
            call_id=call_id,
        )

    if call_id.startswith("conference:"):
        manager = conference_component(hass)
        resolved = manager.resolve_ha_call(call_id) if manager is not None else None
        if resolved is None or resolved[1] != endpoint_id:
            raise _service_error(
                f"conference call {call_id} does not belong to phone {endpoint_id}",
                "conference_phone_mismatch",
                call_id=call_id,
                phone=endpoint_id,
            )
        room_name = resolved[0]
        joined = manager.join_ha_softphone(
            room_name,
            endpoint_id=endpoint_id,
            call_id=call_id,
        )
        if joined is None:
            _LOGGER.warning(
                "sip_answer: conference room not found or full for %s",
                call_id,
            )
            return
        _joined_call_id, queue = joined
        conference_media = {
            "conference_room": room_name,
            "conference_queue": queue,
            "endpoint_id": endpoint_id,
            "media_client_id": str(call.data.get("media_client_id") or ""),
        }
        session = registry.upsert(
            call_id,
            state=CallState.IN_CALL.value,
            owner="ha_softphone",
            caller=room_name,
            callee=local_name,
            route_kind="conference",
            endpoint_id=endpoint_id,
            session_device_id=endpoint_device_id,
        )
        registry.attach_media(call_id, conference_media)
        bind_service_call_controller(registry, call_id, call)
        publish_phone_projection(
            hass,
            session,
            endpoint_id, peer_name=room_name, direction="incoming",
                sip_status_code=200, last_sip_event="SIP_RESPONSE",
                selected_tx_format="16000:s16le:1:20",
                selected_rx_format="16000:s16le:1:20",
                selected_tx_rtp_format="pt=96:L16/16000/1/20ms",
                selected_rx_rtp_format="pt=96:L16/16000/1/20ms",
        )
        return

    pending = dict(registry.artifact_items("pending_invite"))
    endpoint_pending = endpoint_call_ids(registry, pending, endpoint_id)
    if not call_id and len(endpoint_pending) == 1:
        call_id = endpoint_pending[0]
        bind_service_call_controller(registry, call_id, call)
    invite = pending.get(call_id) if call_id else None
    if invite is None:
        current_call_id = call_id or "(current)"
        raise _service_error(
            f"SIP call {current_call_id} was already answered or is no longer ringing",
            "call_not_ringing",
            call_id=current_call_id,
        )

    session = registry.sessions.get(registry.resolve_session_id(call_id))
    pbx_runtime = sip_endpoint_runtime(hass)
    authoritative_session = (
        pbx_runtime.get_session(
            registry.resolve_session_id(call_id),
            generation=session.generation if session is not None else None,
        )
        if pbx_runtime is not None
        else None
    )
    if authoritative_session is None:
        raise _service_error(
            f"PBX session for call_id {call_id} is no longer available",
            "pbx_session_unavailable",
            call_id=call_id,
        )

    from .parking import ParkingCall
    from .local_call_media import LocalCallMedia, ApplicationCallSource
    parking = registry.resource_for(call_id, "parking")
    parked_media = (parking.media if isinstance(parking, ParkingCall)
        and isinstance(parking.media, LocalCallMedia)
        and registry.resource_for(call_id, "relay") is parking.media else None)
    retained = (registry.resource_for(call_id, "preanswered") or {}).get("retained_source_media")
    if retained is not None:
        async def complete_retained(reason):
            registry.request_termination(call_id, TerminationIntent(reason),
                generation=retained.token.generation)
        media = await retained.adopt_for_application(hass, registry, complete_retained)
        # As for parking pickup, the browser takes over the same port and clock
        # after the local receiver's existing cleanup barrier has drained.
        await media.stop()
        registry.release_resource(call_id, f"relay:{call_id}", value=media,
            generation=retained.token.generation)
    preanswered = (registry.resource_for(call_id, "preanswered") if parked_media is not None
                   else registry.take_media(call_id, provisional=True))
    from .core.sdp import (
        browser_video_send_supported,
        build_answer_directional,
        constrained_video_direction,
    )

    local_rtp_port = int((preanswered or {}).get("local_rtp_port") or 0)
    local_video_rtp_port = int((preanswered or {}).get("local_video_rtp_port") or 0)
    video_rtp_socket = (preanswered or {}).get("video_rtp_socket")
    video_rtcp_socket = (preanswered or {}).get("video_rtcp_socket")
    video_rtp_source = (preanswered or {}).get("video_rtp_source")
    media_reservation = (preanswered or {}).get("rtp_reservation")
    video_media_reservation = (preanswered or {}).get("video_rtp_reservation")
    video_failure_reason = str((preanswered or {}).get("video_failure_reason") or "")
    endpoint_video_enabled = accept_video and (
        browser_endpoint is None or browser_endpoint.supports("video")
    )
    camera_send_enabled = (
        endpoint_video_enabled
        and bool(transport_config(hass).get(CONF_VIDEO_CAMERA_SEND, False))
        and bool(call.data.get("send_video", False))
    )
    remote_video_direction = invite.video_format.direction if invite.video_format is not None else "inactive"
    if parked_media is not None and parking.video_source is not None:
        remote_video_direction = parking.video_source.video_format.direction
    desired_video_direction = (
        constrained_video_direction(
            remote_video_direction,
            allow_send=(
                camera_send_enabled
                and browser_video_send_supported(invite.video_format)
                and not invite.remote_video_connection_held
            ),
        )
        if invite.video_format is not None and endpoint_video_enabled
        else "inactive"
    )
    video_direction = desired_video_direction
    if preanswered is not None and preanswered.get("final_response_sent", True):
        # This is the already negotiated local direction, not a new remote
        # offer. A different browser answer policy requires an in-dialog
        # offer after the media owner has been committed.
        video_direction = str(
            preanswered.get("video_direction") or "inactive"
        )

    answer_sdp = ""
    response_already_sent = bool(
        preanswered is not None and preanswered.get("final_response_sent", True)
    )
    prepared_video = None
    parked_answer_owner = authoritative_session.owner
    parked_answer_token = authoritative_session.token
    if parked_media is not None and parked_media.video_relay is not None:
        from .bridge_media_updates import prepare_source_video_update
        video_media_reservation, video_rtp_socket, video_rtcp_socket = reserve_sip_video_media(hass)
        local_video_rtp_port = video_media_reservation.ports[1]
        try:
            prepared_video = await prepare_source_video_update(hass, call_id, source_client=parking.source_client,
                local_video_rtp_port=local_video_rtp_port,
                video_formats=tuple(dict.fromkeys((invite.recv_video_format, invite.send_video_format))),
                video_direction=desired_video_direction)
            if prepared_video is None:
                raise _service_error("The retained caller rejected browser video pickup", "video_renegotiation_failed")
        except BaseException:
            video_rtp_socket.close()
            video_rtcp_socket.close()
            video_media_reservation.release()
            raise
        video_direction = desired_video_direction
    if local_rtp_port:
        if not bool((preanswered or {}).get("final_response_sent", True)):
            local_ip = await async_advertise_host(hass)
            answer_sdp = build_answer_directional(
                local_ip,
                local_ip,
                local_rtp_port,
                invite.send_format,
                invite.recv_format,
                recv_formats=invite.recv_formats, send_formats=invite.send_formats,
                audio_rtcp=invite.audio_rtcp_min_interval > 0, remote_sdp=invite.remote_sdp, dtmf_direction=getattr(invite, "dtmf_direction", None),
                video_port=local_video_rtp_port,
                video_format=(
                    invite.answer_video_format
                    if local_video_rtp_port and endpoint_video_enabled
                    else None
                ),
                video_direction=video_direction,
            )
        _LOGGER.info("SIP answered early-media trunk call_id=%s", call_id)
    else:
        local_ip = await async_advertise_host(hass)
        if invite.video_format is not None and endpoint_video_enabled:
            try:
                (
                    media_reservation,
                    video_rtp_socket,
                    video_rtcp_socket,
                ) = reserve_sip_video_media(hass)
                local_rtp_port, local_video_rtp_port = media_reservation.ports
            except (OSError, RuntimeError) as err:
                _LOGGER.warning(
                    "SIP video socket unavailable, answering audio-only: %s",
                    err,
                )
                media_reservation = None
                video_failure_reason = "local_video_resources_unavailable"
                local_rtp_port = allocate_sip_rtp_port(hass)
                local_video_rtp_port = 0
        else:
            local_rtp_port = allocate_sip_rtp_port(hass)
        if local_video_rtp_port and invite.video_format is not None:
            video_rtp_source = RtpSenderState.create(
                clock_rate=int(invite.video_format.clock_rate),
                now=asyncio.get_running_loop().time(),
            )
        answer_sdp = build_answer_directional(
            local_ip,
            local_ip,
            local_rtp_port,
            invite.send_format,
            invite.recv_format,
            recv_formats=invite.recv_formats, send_formats=invite.send_formats,
            audio_rtcp=invite.audio_rtcp_min_interval > 0, remote_sdp=invite.remote_sdp, dtmf_direction=getattr(invite, "dtmf_direction", None),
            video_port=local_video_rtp_port,
            video_format=(
                invite.answer_video_format if endpoint_video_enabled else None
            ),
            video_direction=video_direction,
        )

    resolved_callee = str((session.callee if session is not None else "") or local_name)
    softphone_media = {
        "audio_rtp_source": ((preanswered or {}).get("audio_rtp_source")
            or (parked_media.rtp_source if parked_media is not None else None)),
        "invite": invite,
        "local_rtp_port": local_rtp_port,
        "local_video_rtp_port": local_video_rtp_port,
        "video_direction": video_direction,
        # Per-call consent remains valid if a later standard re-INVITE adds
        # video to an initially audio-only dialog.
        "camera_send_authorized": bool(camera_send_enabled),
        "video_rtp_socket": video_rtp_socket,
        "video_rtcp_socket": video_rtcp_socket,
        "video_rtp_source": video_rtp_source,
        # Until the answer commits, parking still owns its audio lease.
        "rtp_reservation": media_reservation if parked_media is None else None,
        "video_rtp_reservation": video_media_reservation,
        "endpoint_id": endpoint_id,
        "media_client_id": str(call.data.get("media_client_id") or ""),
        "video_failure_reason": video_failure_reason,
    }

    answer_media_committed = False

    def owns_parked_answer():
        return (registry.get_session(call_id, generation=parked_answer_token.generation) is authoritative_session
            and authoritative_session.owns(parked_answer_token) and authoritative_session.live
            and authoritative_session.owner == parked_answer_owner
            and registry.resource_for(call_id, "parking") is parking
            and registry.resource_for(call_id, "relay") is parked_media
            and not getattr(prepared_video, "superseded", False))

    async def _release_answer_media(_reason: str) -> None:
        try:
            if prepared_video is not None and not answer_media_committed and owns_parked_answer():
                # Compensate accepted offers before releasing their new ports,
                # including a later RTCP failure or cancellation before commit.
                restored = False
                try:
                    restored = await prepared_video.restore(
                        local_video_rtp_port=parked_media.video_relay.left_port,
                        video_formats=tuple(dict.fromkeys((invite.recv_video_format, invite.send_video_format))))
                finally:
                    if not restored and owns_parked_answer():
                        registry.request_termination(call_id, TerminationIntent.bye("parking_video_restore_failed"),
                            generation=parked_answer_token.generation)
        finally:
            release_media_reservation(softphone_media)

    transaction = AnswerTransaction(
        authoritative_session,
        lambda status, reason, sdp: (
            True
            if response_already_sent
            else send_final_response(
                hass,
                call_id,
                status,
                reason,
                answer_sdp=sdp,
                expected_generation=authoritative_session.generation,
                media_contract=invite,
            )
        ),
    )
    transaction.add_resource(
        f"softphone_media:{call_id}",
        softphone_media,
        _release_answer_media,
    )

    rtcp_owner = None
    borrowed_rtcp = False
    rtcp_owned = [True]
    if invite.audio_rtcp_min_interval > 0:
        from .audio_rtcp import AudioRtcpSession
        from .core import rtp
        from .endpoint_session import CleanupStage

        resource_name = f"audio_rtcp:{local_rtp_port}"
        existing_rtcp = next((resource.value for resource in authoritative_session.resources
            if resource.name == resource_name), None)
        rtcp_owner = existing_rtcp or (parked_media.rtcp if parked_media is not None else None)
        borrowed_rtcp = rtcp_owner is not None and existing_rtcp is None
        rtcp_owned[0] = not borrowed_rtcp
        source = softphone_media["audio_rtp_source"]
        if source is None:
            source = rtp.AudioRtpSenderState.create(ssrc=rtcp_owner.local_ssrc if rtcp_owner else 0)
            softphone_media["audio_rtp_source"] = source
        source.use_clock_rate(invite.send_format.rtp_clock_rate)
        if rtcp_owner is None and invite.audio_rtcp_allowed:
            rtcp_owner = AudioRtcpSession(local_port=local_rtp_port + 1,
                remote_host=invite.remote_audio_rtcp_host or invite.remote_rtp_host,
                remote_port=invite.remote_audio_rtcp_port or invite.remote_rtp_port + 1,
                local_ssrc=source.ssrc, clock_rate=invite.send_format.rtp_clock_rate,
                minimum_interval=invite.audio_rtcp_min_interval)
            try:
                rtcp_socket = media_reservation.take_audio_socket(local_rtp_port + 1) if media_reservation else None
                await rtcp_owner.start(sock=rtcp_socket, start_reports=False)
            except BaseException:
                try:
                    await rtcp_owner.close()
                finally:
                    await transaction.rollback("audio_rtcp_start_failed")
                raise
        if existing_rtcp is None and rtcp_owner is not None:
            async def release_rtcp(_reason):
                if rtcp_owned[0]:
                    await rtcp_owner.close()
            transaction.add_resource(resource_name, rtcp_owner, release_rtcp, stage=CleanupStage.MEDIA)

    def _claim_answer() -> bool:
        if pending.get(call_id) is not invite:
            return False
        if prepared_video is not None and not prepared_video.commit():
            return False
        claimed = registry.transition(
            call_id,
            state=CallState.IN_CALL.value,
            owner="ha_softphone",
            caller=invite.caller,
            callee=resolved_callee,
            route_kind="ha_softphone",
            endpoint_id=endpoint_id,
            dest_endpoint_id=endpoint_id,
            session_device_id=endpoint_device_id,
            media_client_id=str(call.data.get("media_client_id") or ""),
            expected_generation=authoritative_session.generation,
        )
        if claimed is None:
            return False
        from .inbound_answer import confirm_existing_caller_leg
        confirm_existing_caller_leg(registry, claimed, invite.call_id)
        registry.take_pending_invite(call_id)
        return True

    answer_result = await transaction.commit(
        answer_sdp, claim=_claim_answer, response_already_sent=response_already_sent
    )
    if not answer_result.committed:
        failure_reason = answer_result.reason or TerminalReason.PROTOCOL_ERROR.value
        if parked_media is not None:
            # Before commit, the slot retains its audio receiver and lease.
            # The pickup owner restores its route after this transaction rolls back.
            raise _service_error("The parked browser pickup changed before commit", "sip_answer_failed", call_id=call_id)
        await EndpointTerminationHandler(hass).terminate(
            call_id,
            (
                TerminationIntent.bye(failure_reason)
                if response_already_sent
                else TerminationIntent(failure_reason)
            ),
        )
        raise _service_error(
            f"SIP answer transaction failed for call_id {call_id}: "
            f"{answer_result.reason or 'unknown error'}",
            "sip_answer_failed",
            call_id=call_id,
        )

    answer_media_committed = True
    try:
        if rtcp_owner is not None:
            if borrowed_rtcp:
                parked_media.rtcp = None
                rtcp_owned[0] = True
            rtcp_owner.remote_host = invite.remote_audio_rtcp_host or invite.remote_rtp_host
            rtcp_owner.remote_port = invite.remote_audio_rtcp_port or invite.remote_rtp_port + 1
            rtcp_owner.minimum_interval = invite.audio_rtcp_min_interval
            rtcp_owner.update_sender(softphone_media["audio_rtp_source"].ssrc, invite.send_format.rtp_clock_rate)
            rtcp_owner.close_with_media = False
            rtcp_owner.set_reporting_allowed(invite.audio_rtcp_allowed)

        if parked_media is not None:
            registry.take_media(call_id, provisional=True)
            softphone_media["rtp_reservation"] = media_reservation
            if prepared_video is not None:
                invite = (ApplicationCallSource.from_peer_dialog(prepared_video.candidate, call_id=call_id,
                    caller=invite.caller, target=invite.target, trunk_id=invite.trunk_id, allow_video=True,
                    max_forwards=invite.max_forwards, outbound_trunk_id=invite.outbound_trunk_id)
                    if parking.source_client is not None else prepared_video.candidate)
                softphone_media["invite"] = invite
            await parking.release_media_for_forward()

        if parked_media is not None and (not authoritative_session.owns(parked_answer_token)
                or registry.get_session(call_id, generation=parked_answer_token.generation) is not authoritative_session
                or registry.resource_for(call_id, "softphone_media") is not softphone_media):
            raise _service_error("The parked browser pickup changed during media handoff", "sip_answer_failed", call_id=call_id)

        from .sip_client import SipCallClient
        source_client = next((leg.dialog for leg in authoritative_session.legs.values()
                              if leg.role == "caller" and isinstance(leg.dialog, SipCallClient)), None)
        if source_client is not None:
            # The new browser's explicit answer policy supersedes the prior card's
            # receive intent, within this leg's already admitted codec policy.
            source_client.video_receive_allowed = bool(endpoint_video_enabled and source_client.video_offer_formats)
            from .browser_dialog_updates import attach_browser_dialog_updates
            attach_browser_dialog_updates(hass, source_client, endpoint_id, endpoint_device_id,
                                          source_call_id=call_id)

        registry.attach_media(call_id, softphone_media)
    except BaseException:
        # A committed owner must finish or terminate, never return a partially
        # retired receiver to the slot or terminate a replacement media owner.
        if (parked_media is not None and authoritative_session.owns(parked_answer_token)
                and registry.get_session(call_id, generation=parked_answer_token.generation) is authoritative_session
                and registry.resource_for(call_id, "softphone_media") is softphone_media):
            registry.request_termination(call_id, TerminationIntent.bye("parking_answer_cutover_failed"),
                generation=parked_answer_token.generation)
        raise
    if (
        response_already_sent
        and prepared_video is None
        and invite.video_format is not None
        and local_video_rtp_port
        and desired_video_direction != video_direction
    ):
        endpoint = sip_endpoint_manager(hass)
        activated = bool(
            endpoint is not None
            and await endpoint.async_activate_video_reinvite(
                call_id,
                local_video_rtp_port=local_video_rtp_port,
                video_formats=tuple(
                    dict.fromkeys(
                        video_format
                        for video_format in (
                            invite.answer_video_format,
                            invite.send_video_format,
                            invite.recv_video_format,
                        )
                        if video_format is not None
                    )
                ),
                video_direction=desired_video_direction,
            )
        )
        if activated:
            video_direction = desired_video_direction
            softphone_media["video_direction"] = video_direction
            registry.update_media(call_id, video_direction=video_direction)
        else:
            video_failure_reason = "video_renegotiation_failed"
            softphone_media["video_failure_reason"] = video_failure_reason
            _LOGGER.warning(
                "SIP preanswered browser video activation failed call_id=%s "
                "direction=%s",
                call_id,
                desired_video_direction,
            )
    _LOGGER.info("SIP answered call_id=%s", call_id)
    video_active = bool(
        invite.video_format is not None
        and local_video_rtp_port
        and video_direction != "inactive"
    )
    publish_phone_projection(
        hass,
        authoritative_session,
        endpoint_id,
            peer_name=invite.caller, connected_party=invite.caller,
            answered_by=invite.caller, direction="incoming",
            dialed_target=invite.target, sip_status_code=200,
            last_sip_event="SIP_RESPONSE",
            selected_tx_format=plan_browser_audio(invite.send_format, invite.recv_format).microphone.wire_token(),
            selected_rx_format=plan_browser_audio(invite.send_format, invite.recv_format).speaker.wire_token(),
            selected_tx_rtp_format=invite.send_format.wire_token(),
            selected_rx_rtp_format=invite.recv_format.wire_token(),
            audio_direction=invite.local_audio_direction,
            audio_connection_held=invite.remote_audio_connection_held,
            video_active=video_active, video_requested=invite.video_format is not None,
            video_negotiated=bool(invite.video_format and local_video_rtp_port),
            video_status="degraded" if video_failure_reason else "active" if video_active
            else "rejected" if invite.video_format else "inactive",
            video_failure_reason=video_failure_reason,
            video_format=invite.video_format.wire_token() if invite.video_format else "",
            video_send_format=invite.send_video_format.wire_token()
            if invite.send_video_format else "",
            video_receive_format=invite.recv_video_format.wire_token()
            if invite.recv_video_format else "",
            video_direction=video_direction
            if invite.video_format and local_video_rtp_port else "inactive",
    )
