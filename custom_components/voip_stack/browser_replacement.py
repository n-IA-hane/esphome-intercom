"""RFC 3891 participant admission for an already answered browser destination."""

import asyncio

from .call_projection import publish_phone_projection
from .core.sdp import build_answer_directional, browser_video_send_supported, constrained_video_direction
from .core.video_rtp import RtpSenderState
from .const import CONF_VIDEO_CAMERA_SEND
from .media_ports import allocate_sip_rtp_port, reserve_sip_video_media
from .media_reservation import release_media_reservation
from .sip_listener import SipInviteResult
from .session_cleanup import async_wait_for_cleanup


async def prepare_browser_replacement(hass, runtime, invite, local_ip, old, grant):
    calls = runtime.sip
    endpoint_id = str(old.metadata.get("dest_endpoint_id") or old.metadata.get("endpoint_id") or "")
    endpoint = runtime.endpoints.get(endpoint_id)
    media = calls.resource_for(old.call_id, "softphone_media")
    if (endpoint is None or not endpoint.supports_ha_client or media is None
            or media.get("endpoint_id") != endpoint_id):
        return None
    if grant.pending_call_id:
        return SipInviteResult(491, "Request Pending")
    if old.state not in {"in_call", "held"} or endpoint_id not in old.endpoint_claims:
        grant.release()
        return SipInviteResult(488, "Not Acceptable Here")
    try:
        browser_leg = old.browser_participant(endpoint_id)
    except RuntimeError:
        grant.release()
        return SipInviteResult(488, "Not Acceptable Here")
    if browser_leg is None:
        grant.release()
        return SipInviteResult(488, "Not Acceptable Here")
    from .call_replaces import ReplacementParticipants
    participants = None
    connection = None
    committed = False
    descriptor = None
    audio = None
    rollback_task = None

    async def cleanup():
        try:
            if connection is not None:
                try:
                    await connection.rollback()
                finally:
                    calls.release_resource(grant.original.call_id, connection.staging_key,
                        value=connection.descriptor)
        finally:
            try:
                release_media_reservation(descriptor)
            finally:
                if participants is not None:
                    await participants.rollback()
                else:
                    grant.pending_call_id = ""
                    grant.release()

    async def rollback():
        nonlocal rollback_task
        if committed:
            return
        if rollback_task is None:
            rollback_task = asyncio.create_task(cleanup(), name=f"voip-browser-replacement-rollback-{invite.call_id}")
        await async_wait_for_cleanup(rollback_task)

    try:
        participants = ReplacementParticipants(hass, runtime, invite, grant, browser_leg)
        participants.stage()
        goal = participants.goal
        video_port, video_direction = 0, "inactive"
        descriptor = {"invite": invite, "endpoint_id": endpoint_id,
            "media_client_id": str(media.get("media_client_id") or ""),
            "camera_send_authorized": bool(media.get("camera_send_authorized"))
                and bool(runtime.transport_config.get(CONF_VIDEO_CAMERA_SEND, False)),
            "media_handoff": {"previous_call_id": old.call_id, "endpoint_id": endpoint_id}}
        if invite.video_format is not None and endpoint.supports("video"):
            reservation, rtp_socket, rtcp_socket = reserve_sip_video_media(hass)
            local_port, video_port = reservation.ports
            descriptor.update(rtp_reservation=reservation, video_rtp_socket=rtp_socket,
                              video_rtcp_socket=rtcp_socket)
            video_direction = constrained_video_direction(invite.video_format.direction,
                allow_send=descriptor["camera_send_authorized"]
                    and browser_video_send_supported(invite.send_video_format or invite.video_format)
                    and not invite.remote_video_connection_held)
            descriptor["video_rtp_source"] = RtpSenderState.create(
                clock_rate=int(invite.video_format.clock_rate),
                now=asyncio.get_running_loop().time())
        else:
            local_port = allocate_sip_rtp_port(hass)
        descriptor.update(local_rtp_port=local_port, local_video_rtp_port=video_port,
                          video_direction=video_direction)
        answer = build_answer_directional(local_ip, local_ip, local_port, invite.send_format,
            invite.recv_format, recv_formats=invite.recv_formats, send_formats=invite.send_formats, audio_rtcp=invite.audio_rtcp_min_interval > 0, remote_sdp=invite.remote_sdp, dtmf_direction=getattr(invite, "dtmf_direction", None),
            video_port=video_port,
            video_format=invite.answer_video_format if video_port else None,
            video_direction=video_direction)
        from .sip_server_state import answered_media_contract
        accepted = answered_media_contract(invite, answer)
        descriptor["invite"] = accepted
        from .sip_bridge import acquire_leg_audio
        audio = acquire_leg_audio(hass, accepted, local_port,
            call_id=goal.call_id, leg_id=invite.call_id,
            reservation=descriptor.get("rtp_reservation"))
        descriptor["audio_leg"], descriptor["audio_rtp_source"] = audio, audio.sender
        if video_port:
            from .media_ports import acquire_media_stream, attach_leg_media
            from .sip_bridge import invite_video_rtp_peer
            from .video_media_leg import video_leg
            stream = acquire_media_stream(hass, video_port,
                reservation=descriptor.get("rtp_reservation"),
                rtp_socket=descriptor["video_rtp_socket"], rtcp_socket=descriptor["video_rtcp_socket"])
            attach_leg_media(hass, goal.call_id, invite.call_id, "video", stream)
            descriptor.update(video_stream=stream, video_leg_id=invite.call_id)
            video_leg(stream, invite_video_rtp_peer(accepted))
        await audio.start(reporting=False)
        from .browser_media_connection import reserve_browser_connection
        from .media_connections import acquire_incoming_endpoint
        source = await acquire_incoming_endpoint(hass, goal.call_id, accepted,
            source_leg_id=participants.source.leg_id)
        connection = await reserve_browser_connection(hass, goal, source,
            endpoint_id=endpoint_id, media_client_id=descriptor["media_client_id"],
            camera_send=descriptor["camera_send_authorized"], reuse_browser=True)
        connection.descriptor.update(descriptor)
        descriptor = connection.descriptor
        connection.stage_descriptor()
        await connection.prepare(allow_detached=True)
    except BaseException:
        await rollback()
        raise

    def validate():
        participants.validate()
        connection.validate()
        if (rollback_task is not None
                or calls.resource_for(old.call_id, "softphone_media") is not media
                or runtime.endpoints.require(endpoint_id).active_call_id != old.call_id
                or endpoint_id not in old.endpoint_claims):
            raise RuntimeError("browser replacement owner changed")

    async def commit():
        nonlocal committed
        validate()
        def publish(_connection):
            previous_endpoint = str(goal.metadata.get("endpoint_id")
                or goal.metadata.get("source_endpoint_id") or endpoint_id)
            participants.commit()
            if old is not goal and old.metadata.get("endpoint_id") == endpoint_id:
                old.metadata.pop("endpoint_id")
            controllers = old.metadata.get("controller_user_ids")
            controller = str((controllers.get(endpoint_id) if controllers is not None
                else old.metadata.get("controller_user_id")) or "")
            if controller:
                calls.scope_controllers_by_endpoint(goal.call_id, previous_endpoint)
                calls.bind_controller(goal.call_id, user_id=controller, endpoint_id=endpoint_id)
            calls.transition(goal.call_id, state="in_call", owner="ha_softphone",
                endpoint_id=endpoint_id, media_client_id=descriptor["media_client_id"],
                session_device_id=endpoint.device_id)
        connection.commit(publish=publish, ownership_sessions=(old,),
            preserve_handoff=participants.preserve_handoff)
        committed = True
        audio.enable_reports()
        participants.retire_signaling()
        await async_wait_for_cleanup(asyncio.create_task(participants.retire_connections(),
            name="voip-browser-replacement-retire-connections"))
        await async_wait_for_cleanup(asyncio.create_task(connection.finalize(),
            name="voip-browser-replacement-finalize"))
        from .core.media.bridge import plan_browser_audio
        browser_audio = plan_browser_audio(invite.send_format, invite.recv_format)
        publish_phone_projection(hass, goal, endpoint_id, peer_name=invite.caller, direction="incoming",
            event_type="transferred", last_sip_event="REPLACES",
            audio_direction=invite.local_audio_direction,
            audio_connection_held=invite.remote_audio_connection_held,
            selected_tx_format=browser_audio.microphone.wire_token(),
            selected_rx_format=browser_audio.speaker.wire_token(),
            selected_tx_rtp_format=invite.send_format.wire_token(),
            selected_rx_rtp_format=invite.recv_format.wire_token(),
            video_requested=invite.video_format is not None,
            video_negotiated=bool(video_port),
            video_active=bool(video_port and video_direction != "inactive"),
            video_format=invite.video_format.wire_token() if video_port else "",
            video_send_format=invite.send_video_format.wire_token() if video_port and invite.send_video_format else "",
            video_receive_format=invite.recv_video_format.wire_token() if video_port and invite.recv_video_format else "",
            video_direction=video_direction)

    return SipInviteResult(200, "OK", answer_sdp=answer, commit=commit, rollback=rollback, validate=validate,
                           media_contract=invite)
