"""Transactional inbound answering for Home Assistant browser phones."""

from __future__ import annotations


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

    from .browser_answer_media import prepare_browser_answer_media
    endpoint_video_enabled = accept_video and (
        browser_endpoint is None or browser_endpoint.supports("video")
    )
    camera_send_enabled = bool(endpoint_video_enabled and camera_send_requested)
    prepared = await prepare_browser_answer_media(
        hass, authoritative_session, invite,
        local_ip=await async_advertise_host(hass), endpoint_id=endpoint_id,
        media_client_id=str(call.data.get("media_client_id") or ""),
        accept_video=endpoint_video_enabled, camera_send=camera_send_enabled,
    )
    softphone_media = prepared.media
    answer_sdp = prepared.answer_sdp
    response_already_sent = prepared.response_already_sent
    desired_video_direction = prepared.desired_video_direction
    local_video_rtp_port = int(softphone_media["local_video_rtp_port"])
    video_direction = str(softphone_media["video_direction"])
    video_failure_reason = str(softphone_media["video_failure_reason"])
    resolved_callee = str(authoritative_session.callee or local_name)
    transaction = AnswerTransaction(
        authoritative_session,
        lambda status, reason, sdp: send_final_response(
            hass, call_id, status, reason, answer_sdp=sdp,
            expected_generation=authoritative_session.generation,
            media_contract=softphone_media["invite"],
        ),
    )

    def _publish_answer() -> bool:
        if registry.artifact_for(call_id, "pending_invite") is not invite:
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
        source_id = prepared.source.owner_leg_id
        if source_id not in claimed.legs:
            if source_id in claimed.retired_signaling_ids:
                raise RuntimeError("The answered SIP participant has already retired")
            # The incoming media can be prepared before its CallLeg exists.
            # Promote that exact SIP participant with the accepted answer;
            # the selected browser remains a separate participant.
            source_leg = registry.add_leg(claimed.call_id, source_id,
                role="caller", state=CallState.IN_CALL.value, sip_call_id=source_id)
            source_leg.endpoint_id = str(claimed.metadata.get("source_endpoint_id") or "")
        from .inbound_answer import confirm_existing_caller_leg
        confirm_existing_caller_leg(registry, claimed, source_id)
        registry.take_pending_invite(call_id)
        return True

    try:
        answer_result = await transaction.commit(
            answer_sdp, claim=lambda: prepared.commit(publish=_publish_answer),
            response_already_sent=response_already_sent,
        )
    except BaseException:
        await prepared.rollback()
        raise
    if not answer_result.committed:
        await prepared.rollback()
        failure_reason = answer_result.reason or TerminalReason.PROTOCOL_ERROR.value
        await EndpointTerminationHandler(hass).terminate(
            call_id,
            TerminationIntent.bye(failure_reason) if response_already_sent
            else TerminationIntent(failure_reason),
        )
        raise _service_error(
            f"SIP answer transaction failed for call_id {call_id}: "
            f"{answer_result.reason or 'unknown error'}",
            "sip_answer_failed", call_id=call_id,
        )
    await prepared.retire_previous()
    invite = softphone_media["invite"]
    source_client = registry.source_sip_client_for(call_id)
    if source_client is not None:
        source_client.video_receive_allowed = bool(endpoint_video_enabled and source_client.video_offer_formats)
    if (
        response_already_sent
        and invite.video_format is not None
        and local_video_rtp_port
        and desired_video_direction != video_direction
    ):
        endpoint = sip_endpoint_manager(hass)
        video_formats = tuple(dict.fromkeys(value for value in (
            invite.answer_video_format, invite.send_video_format, invite.recv_video_format,
        ) if value is not None))
        if source_client is not None:
            from .sip_local_media import apply_endpoint_local_offer
            from .bridge_media_updates import prepare_source_video_update

            async def prepare_activation():
                prepared = await prepare_source_video_update(hass, call_id,
                    source_client=source_client, local_video_rtp_port=local_video_rtp_port,
                    video_formats=video_formats, video_direction=desired_video_direction)
                return prepared.candidate if prepared is not None else None

            activated = await apply_endpoint_local_offer(source_client, prepare_activation)
            current_source = source_client.dialog
        else:
            activated = bool(endpoint is not None and await endpoint.async_activate_video_reinvite(
                call_id, local_video_rtp_port=local_video_rtp_port,
                video_formats=video_formats, video_direction=desired_video_direction))
            current_source = endpoint.invite_for_call(call_id) if endpoint is not None else None
        if (current_source is None or not authoritative_session.live
                or registry.get_session(call_id) is not authoritative_session):
            raise _service_error("The SIP dialog ended while activating the answered media",
                "sip_answer_failed", call_id=call_id)
        # The callback has applied either the accepted answer or its complete
        # compensation. Projection must describe that result, not the intent.
        invite = softphone_media["invite"]
        local_video_rtp_port = int(softphone_media.get("local_video_rtp_port") or 0)
        video_direction = str(softphone_media.get("video_direction") or "inactive")
        if not activated:
            video_failure_reason = "video_renegotiation_failed"
            softphone_media["video_failure_reason"] = video_failure_reason
            _LOGGER.warning(
                "SIP preanswered browser video activation failed call_id=%s "
                "direction=%s",
                call_id,
                desired_video_direction,
            )
    _LOGGER.info("SIP answered call_id=%s", call_id)
    publish_phone_projection(
        hass,
        authoritative_session,
        endpoint_id,
            peer_name=invite.caller, connected_party=invite.caller,
            answered_by=invite.caller, direction="incoming",
            dialed_target=invite.target, sip_status_code=200,
            last_sip_event="SIP_RESPONSE",
            **prepared.media_projection,
    )
