"""Prepare an ordinary browser B-leg without retiring application media."""

import asyncio
from dataclasses import replace

from .browser_playback import BROWSER_MEDIA_START_TIMEOUT, BrowserPlayback
from .call_projection import publish_phone_projection
from .core.media.negotiator import browser_media_contract
from .endpoint_session import CleanupStage
from .local_call_media import ApplicationCallSource
from .local_media_bridge import LocalMediaBridge
from .media_ports import RtpPortReservation
from .media_reservation import release_media_reservation
from .runtime_data import require_runtime_data
from .session_cleanup import async_wait_for_cleanup
from .sip_listener import SipInvite


async def forward_application_to_browser(runtime, registry, session, invite, endpoint, application, *,
                                         timeout=None, accepted_decision=None, owned_source=None):
    """Commit only after this selected browser answers and confirms playback."""
    call_id, token = session.call_id, session.token
    preparation_owner = session.owner
    metadata_keys = ("endpoint_id", "dest_endpoint_id", "target_endpoint_id", "session_device_id", "media_client_id", "ring_endpoint_ids")
    previous_metadata = {key: session.metadata.get(key) for key in metadata_keys}
    media, prepared, reservation = application.media if application is not None else None, None, None
    playback = BrowserPlayback()
    playback_key = f"browser_playback:{call_id}"
    previous_playback = registry.resource_for(call_id, "browser_playback")
    playback_replaced = False
    media_key = f"softphone_media_endpoint:{endpoint.endpoint_id}:{call_id}"
    descriptor = None
    gateway_video = None
    committed = False
    owner_key = f"{endpoint.endpoint_id}|{call_id}"
    future = asyncio.get_running_loop().create_future()
    if owned_source is not None:
        owned_source.validate()
    elif media is None or media.closed.is_set():
        raise RuntimeError("The source application media has ended")
    registry.claim_endpoint(call_id, endpoint.endpoint_id, role="group_candidate")
    session.update_metadata(ring_endpoint_ids=(endpoint.endpoint_id,))
    route = {"future": future, "invite": invite,
        "ring_group_endpoint_ids": (endpoint.endpoint_id,), "declined_endpoint_ids": set()}
    registry.set_pending_route(call_id, route)
    if accepted_decision is None:
        runtime.publish_pending_ringing(invite, route_kind="transfer", endpoint_id=endpoint.endpoint_id,
            endpoint_device_id=endpoint.device_id, callee=endpoint.name, last_sip_event="ROUTE_FORWARD")
    else:
        future.set_result(accepted_decision)
    try:
        async with asyncio.timeout(timeout):
            decision = await future
        if registry.artifact_for(call_id, "pending_route") is not route:
            raise RuntimeError("The browser route changed before its answer")
        registry.take_pending_route(call_id)
        if decision.get("action") != "answer_ha" or decision.get("endpoint_id") != endpoint.endpoint_id:
            raise RuntimeError("The browser did not answer")
        session.ensure_live(token)
        if owned_source is not None:
            owned_source.validate()
            await owned_source.prepare_video_hold()
        elif registry.resource_for(call_id, "relay") is not media:
            raise RuntimeError("The source media owner changed")
        reservation = RtpPortReservation.allocate(runtime.hass)
        audio = browser_media_contract()
        fmt = audio.send
        browser_audio = dict(send_format=audio.send, recv_format=audio.recv,
            send_formats=audio.send_formats, recv_formats=audio.recv_formats,
            remote_rtp_host=runtime.local_ip, remote_rtp_port=reservation.ports[0],
            local_audio_direction="sendrecv", remote_audio_connection_held=False)
        if isinstance(invite, ApplicationCallSource):
            events = audio.dtmf_direction
            receive_event, send_event = (events.recv, events.send) if events is not None else (None, None)
            browser_invite = replace(invite, **browser_audio, remote_sdp="", source_host=runtime.local_ip,
                dtmf_payload_type=receive_event.payload_type if receive_event is not None else None,
                dtmf_clock_rate=receive_event.sample_rate if receive_event is not None else 8000,
                dtmf_events=receive_event.events if receive_event is not None else frozenset(),
                recv_dtmf_formats=events.recv_formats if events is not None else (),
                send_dtmf_formats=events.send_formats if events is not None else (),
                send_dtmf_payload_type=send_event.payload_type if send_event is not None else None,
                send_dtmf_clock_rate=send_event.sample_rate if send_event is not None else 8000,
                send_dtmf_events=send_event.events if send_event is not None else frozenset(),
                video_format=None, send_video_format=None, recv_video_format=None, answer_video_format=None,
                remote_video_rtp_port=0, remote_video_rtcp_port=0, remote_video_payload_types=())
        elif isinstance(invite, SipInvite):
            browser_invite = replace(invite, **browser_audio, audio_payloads=audio.payloads,
                dtmf_direction=audio.dtmf_direction, remote_sdp=b"",
                local_send_capabilities=(fmt.audio_format,), local_recv_capabilities=(fmt.audio_format,),
                video_format=None, local_video_format=None)
        else:
            raise TypeError("Browser handoff requires an accepted SIP source media contract")
        if owned_source is not None:
            prepared = await LocalMediaBridge.prepare_owned_source(owned_source, browser_invite, reservation,
                preserve_destination_ports=True)
        else:
            prepared = await LocalMediaBridge.prepare(media, browser_invite, right_port=reservation.ports[1],
                defer_held_video=True)
        descriptor = {"invite": replace(browser_invite, remote_rtp_port=prepared.relay.right_port),
            "local_rtp_port": reservation.ports[0], "local_video_rtp_port": 0,
            "rtp_reservation": reservation, "endpoint_id": endpoint.endpoint_id,
            "media_client_id": str(decision.get("media_client_id") or "")}
        from .config import transport_config
        from .const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
        config = transport_config(runtime.hass)
        video = (owned_source.held_video.relay if owned_source is not None and owned_source.held_video is not None
                 else getattr(media, "video_relay", None))
        if video is not None:
            from .browser_gateway_video import BrowserGatewayVideo
            from .sip_bridge import invite_video_rtp_peer
            source_peer = (owned_source.held_video.source if owned_source is not None
                           else getattr(application, "video_source", None) or invite_video_rtp_peer(invite))
            video_allowed = bool(config.get(CONF_SIP_VIDEO, False) and endpoint.supports("video"))
            descriptor["video_policy_enabled"] = video_allowed
            gateway_video = BrowserGatewayVideo.reserve(runtime.hass, session, descriptor, video, source_peer,
                camera_send=bool(video_allowed and decision.get("accept_video", True) and config.get(CONF_VIDEO_CAMERA_SEND, False)
                    and decision.get("send_video", False)), receive_video=bool(video_allowed and decision.get("accept_video", True)),
                source_client=owned_source.client if owned_source is not None else getattr(application, "source_client", None),
                source_capability=owned_source)
        registry.own_resource(call_id, media_key, descriptor, lambda _reason: release_media_reservation(descriptor),
                              stage=CleanupStage.RESERVATION, generation=session.generation)
        if previous_playback is not None:
            session.release_resource(playback_key, value=previous_playback)
        playback_replaced = True
        registry.own_resource(call_id, playback_key, playback, playback.close, stage=CleanupStage.MEDIA,
                              generation=session.generation)
        session.update_metadata(endpoint_id=endpoint.endpoint_id, dest_endpoint_id=endpoint.endpoint_id,
            target_endpoint_id=endpoint.endpoint_id, session_device_id=endpoint.device_id,
            media_client_id=descriptor["media_client_id"])
        registry.observe_leg(call_id, f"browser:{endpoint.endpoint_id}", role="destination",
                             endpoint_id=endpoint.endpoint_id, state="in_call", generation=session.generation)
        publish_phone_projection(runtime.hass, session, endpoint.endpoint_id,
            direction="incoming", peer_name=session.caller, route_kind="answer_ha",
            audio_direction="sendrecv", last_sip_event="BROWSER_MEDIA_PREPARED")
        async with asyncio.timeout(timeout if timeout is not None else BROWSER_MEDIA_START_TIMEOUT):
            await playback.wait_ready(fail_on_detach=True)
        session.ensure_live(token)
        owner = require_runtime_data(runtime.hass).media.owners_for("audio").get(owner_key)
        if owner is None or owner.released.is_set():
            raise RuntimeError("The selected browser media connection ended")
        prepared.validate()
        async def close_browser(_reason):
            owner.revoke()
            await owner.released.wait()
        if gateway_video is not None and descriptor["local_video_rtp_port"]:
            prepared.video_update = await gateway_video.prepare(descriptor["camera_send_authorized"])
            await prepared.video_update.commit()
            prepared.validate()
        await prepared.acquire_source()
        relay = prepared.commit()
        committed = True
        registry.own_resource(call_id, f"browser_transfer_owner:{endpoint.endpoint_id}:{call_id}", owner,
                              close_browser, stage=CleanupStage.OBSERVER, generation=session.generation)
        # The same bound source transport is now the relay's left leg.
        if media is not None:
            registry.release_resource(call_id, f"relay:{call_id}", value=media)
        registry.attach_relay(call_id, relay)
        # Staging is only the playback preparation window. Keep the exact
        # descriptor already borrowed by AudioWS as the one canonical owner.
        registry.release_resource(call_id, media_key, value=descriptor, generation=session.generation)
        registry.attach_media(call_id, descriptor)
        if gateway_video is not None:
            gateway_video.relay = relay
        if owned_source is not None:
            owned_source.release_to_session(relay)
        if owned_source is not None and owned_source.client is not None:
            from .bridge_media_updates import BridgeMediaUpdateBinder

            BridgeMediaUpdateBinder(runtime.hass).attach_audio_side(owned_source.client, relay,
                source_call_id=call_id, side="left")
        await relay.start()
        session.ensure_live(token)
        session.update_metadata(endpoint_id=endpoint.endpoint_id, dest_endpoint_id=endpoint.endpoint_id,
            target_endpoint_id=endpoint.endpoint_id, session_device_id=endpoint.device_id,
            media_client_id=descriptor["media_client_id"])
        if registry.transition(call_id, owner="ha_softphone", state="in_call", callee=endpoint.name,
                route_kind="ha_softphone", expected_generation=token.generation) is None:
            raise RuntimeError("The browser source changed before completion")
        registry.take_pending_invite(call_id)
        if gateway_video is not None:
            gateway_video.source_capability = None
            if gateway_video.source_client is not None:
                gateway_video.source_client.video_receive_allowed = bool(descriptor["video_receive_allowed"]
                    and gateway_video.source_client.video_offer_formats)
            gateway_video.publish()
        if application is not None:
            await application.release_media_for_forward()
            await application.close("forwarded")
            registry.release_resource(call_id, application.resource_name, value=application)
    except BaseException:
        committed = committed or bool(owned_source is not None and owned_source.adopted)
        if not committed:
            async def rollback():
                if registry.artifact_for(call_id, "pending_route") is route:
                    registry.take_pending_route(call_id)
                staged = registry.resource_for(call_id, f"softphone_media_endpoint:{endpoint.endpoint_id}")
                owns_preparation = (session.live and session.owner == preparation_owner
                    and registry.get_session(call_id, generation=token.generation) is session
                    and (staged is descriptor or staged is None))
                owner = require_runtime_data(runtime.hass).media.owners_for("audio").get(owner_key)
                if (owner is not None and staged is descriptor and descriptor is not None
                        and owner.client_id == descriptor["media_client_id"]):
                    owner.revoke()
                    await owner.released.wait()
                if prepared is not None:
                    await prepared.rollback()
                if owned_source is not None:
                    await owned_source.rollback_video()
                if reservation is not None:
                    release_media_reservation(descriptor) if descriptor is not None else reservation.release()
                if session.live:
                    session.release_resource(media_key, value=descriptor)
                    session.release_resource(playback_key, value=playback)
                    if descriptor is not None and staged is descriptor:
                        registry.release_endpoint_claim(call_id, endpoint.endpoint_id)
                if owns_preparation:
                    if playback_replaced and previous_playback is not None:
                        session.add_resource(playback_key, previous_playback, previous_playback.close, stage=CleanupStage.MEDIA)
                    for key, value in previous_metadata.items():
                        if value is None:
                            session.metadata.pop(key, None)
                        else:
                            session.metadata[key] = value
                    registry.release_endpoint_claim(call_id, endpoint.endpoint_id)
                    registry.observe_leg(call_id, f"browser:{endpoint.endpoint_id}", role="destination",
                        endpoint_id=endpoint.endpoint_id, state="cancelled", generation=session.generation)
                    publish_phone_projection(runtime.hass, session, endpoint.endpoint_id,
                        direction="incoming", peer_name=session.caller, reason="transfer_failed", event_type="state_changed")
            await async_wait_for_cleanup(asyncio.create_task(rollback(), name="voip-browser-transfer-rollback"))
        else:
            await registry.terminate_call_wait(call_id, reason="media_handoff_failed")
        raise
