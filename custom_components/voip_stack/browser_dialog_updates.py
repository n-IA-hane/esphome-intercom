"""Re-offers for a browser connected to an existing outgoing SIP dialog."""

from .endpoint_lifecycle import call_registry
from .media_signaling import MediaStrategy, media_strategy_is_current
from .media_offer_answer import validate_direct_video_reoffer
from .media_session_updates import (
    commit_audio_session_update,
    commit_video_session_update as commit_video_session_update,
    committed_video_format_state,
)
from .runtime_data import require_runtime_data
from .sip_client import PreparedDialogMediaUpdate, SipMediaUpdatePending
from .sip_bridge import acquire_leg_video
from .local_call_media import ApplicationCallSource
from .browser_phone_data import _ha_softphone_store
from .browser_media_descriptor import browser_media_descriptor
from .call_events import fire_call_event as _fire_call_event


def browser_media_strategy(hass, client, endpoint_id, source_device_id, *, source_call_id=""):
    registry = call_registry(hass)
    async def _prepare_softphone_media_update(previous, updated, method):
        """Stage one peer re-offer for the live HA browser media owner."""

        call_id = source_call_id or client.dialog_ids.call_id
        session = registry.sessions.get(registry.resolve_session_id(call_id))
        client_leg = registry.client_leg_for(client, call_id=call_id)
        if session is None or client_leg is None:
            return None
        remote_offer = bool(getattr(client, "remote_offer_pending", False))
        intent_owned = False
        if remote_offer:
            if session.video_intent_lock.locked():
                raise SipMediaUpdatePending
            await session.video_intent_lock.acquire()
            intent_owned = True
        video_stream = None
        installed = prepared_returned = False
        audio_update = None
        video_update = None
        def release_intent():
            nonlocal intent_owned
            if intent_owned:
                intent_owned = False
                session.video_intent_lock.release()
        def discard_video():
            # A declined offer retains the leg's reusable video lease.
            pass
        try:
            call_generation = session.generation
            owner, descriptor = session.owner, browser_media_descriptor(registry, call_id, endpoint_id)
            owned_source = registry.resource_for(call_id, "owned_sip_source")
            if (remote_offer and owned_source is not None and owned_source.endpoint_id == endpoint_id
                    and (owned_source.adopted or owned_source.successor is not None)):
                raise SipMediaUpdatePending
            audio_reservation = descriptor.get("rtp_reservation") if isinstance(descriptor, dict) else client.media_reservation
            def owns(*, accepted=False):
                return (session.live and registry.get_session(call_id) is session
                    and registry.is_generation_current(call_id, call_generation)
                    and session.owner == owner and (client.dialog is previous or accepted and client.dialog is updated)
                    and (registry.sip_client_for(call_id) is client or registry.source_sip_client_for(call_id) is client)
                    and registry.client_leg_for(client, call_id=call_id) is client_leg
                    and browser_media_descriptor(registry, call_id, endpoint_id) is descriptor
                    and (descriptor.get("rtp_reservation") is audio_reservation if isinstance(descriptor, dict)
                         else client.media_reservation is audio_reservation)
                    and (not isinstance(descriptor, dict) or descriptor.get("endpoint_id") == endpoint_id))
            if not owns():
                return None
            from .audio_media_leg import acquire_client_audio
            from .local_call_media import LocalAudioContract
            audio_leg = acquire_client_audio(hass, client, call_id=call_id, contract=previous)
            audio_update = audio_leg.prepare_media_update(LocalAudioContract.from_dialog(updated))
            browser_media = require_runtime_data(hass).media
            audio_session = browser_media.sessions_for("audio").get((call_id, endpoint_id))
            previous_video = previous.video_format
            updated_video = updated.video_format
            video_offer = validate_direct_video_reoffer(
                previous_video,
                previous.recv_video_format,
                updated_video,
                updated.recv_video_format,
            )
            if not video_offer.accepted:
                return None
            video_session = browser_media.sessions_for("video").get((call_id, endpoint_id))
            added_video = bool(remote_offer and updated_video is not None and not updated.local_video_rtp_port)
            answer_port, answer_endpoints = None, None
            source = descriptor.get("invite") if isinstance(descriptor, dict) else None
            if added_video:
                try:
                    video_stream = acquire_leg_video(hass, call_id, client_leg.leg_id)
                except (OSError, RuntimeError):
                    return None
                answer_port = video_stream.local_port
                video_sockets = {"video": video_stream.rtp_socket, "video_rtcp": video_stream.rtcp_socket}
                if client.media_endpoints:
                    cached = {kind: client.media_endpoints.get(kind) for kind in video_sockets}
                    if all(value is not None and value.local_port == video_sockets[kind].getsockname()[1]
                           for kind, value in cached.items()):
                        answer_endpoints = dict(client.media_endpoints)
                    else:
                        if client.discover_media_sockets is None:
                            return None
                        additional = await client.discover_media_sockets(video_sockets)
                        answer_endpoints = {**client.media_endpoints, **additional}
                if not owns():
                    return None
            if video_session is not None and not video_session.removed and not added_video:
                from .video_receive_generation import prepare_video_session_update
                video_update = await prepare_video_session_update(video_session, updated,
                    local_direction=updated.local_video_direction)
            updated_source = (ApplicationCallSource.from_peer_dialog(updated,
                call_id=call_id, caller=session.caller, target=session.callee, allow_video=True,
                trunk_id=str(session.metadata.get("inbound_trunk_id") or ""),
                max_forwards=source.max_forwards, outbound_trunk_id=source.outbound_trunk_id)
                if isinstance(source, ApplicationCallSource) else None)

            payload = None
            def validate():
                if not owns(accepted=True):
                    raise RuntimeError("The prepared browser dialog generation changed")
                audio_update.validate()
                if video_update is not None:
                    video_update.validate()

            async def _commit() -> None:
                nonlocal payload, installed
                if not registry.is_generation_current(call_id, call_generation):
                    raise RuntimeError(
                        "SIP softphone media update belongs to a terminated call"
                    )
                if not owns(accepted=True):
                    raise RuntimeError("The accepted browser dialog generation changed")
                audio_update.validate()
                if video_update is not None:
                    video_update.validate()
                audio_update.commit(notify=False)
                if updated_source is not None:
                    descriptor["invite"] = updated_source
                    descriptor["video_direction"] = updated.local_video_direction
                    if answer_port is not None:
                        descriptor["local_video_rtp_port"] = answer_port
                    if video_stream is not None:
                        descriptor.update(video_stream=video_stream, video_leg_id=client_leg.leg_id,
                            video_rtp_socket=video_stream.rtp_socket, video_rtcp_socket=video_stream.rtcp_socket)
                        installed = True
                if audio_session is not None:
                    commit_audio_session_update(
                        audio_session,
                        updated,
                        dtmf_payload_type=updated.dtmf_payload_type,
                        dtmf_events=updated.dtmf_events,
                    )
                if video_update is not None:
                    registry.clear_video_parameter_sets(call_id)
                    video_update.commit()
                else:
                    media_owner = registry.get_leg_media(call_id, client_leg.leg_id)
                    if media_owner is not None and media_owner.video is not None:
                        from .sip_bridge import dialog_video_rtp_peer
                        from .video_media_leg import video_leg
                        video_leg(media_owner.video).accept(dialog_video_rtp_peer(updated)
                            if updated_video is not None else None)
                audio_update.finish()
                store = _ha_softphone_store(hass, endpoint_id)
                if str(store.get("call_id") or "") == call_id:
                    store.update(
                        {
                            "audio_direction": updated.local_audio_direction,
                            "audio_connection_held": updated.remote_audio_connection_held,
                            "video_active": bool(
                                updated_video is not None
                                and updated.local_video_direction != "inactive"
                            ),
                            "video_requested": bool(updated_video is not None),
                            "video_negotiated": bool(updated_video is not None),
                            "video_status": (
                                "active"
                                if updated_video is not None
                                and updated.local_video_direction != "inactive"
                                else "inactive"
                            ),
                            "video_failure_reason": "",
                            **committed_video_format_state(updated),
                            "video_direction": updated.local_video_direction,
                            "video_connection_held": updated.remote_video_connection_held,
                            "last_sip_event": method,
                            "media_renegotiations": int(
                                store.get("media_renegotiations") or 0
                            )
                            + 1,
                        }
                    )
                    payload = dict(store, endpoint_id=endpoint_id, device_id=source_device_id,
                                   event_type="state_changed")
                if video_update is not None:
                    await video_update.finalize()

            def published(actual):
                try:
                    from .call_scope import call_belongs_to_endpoint
                    if (payload is not None and registry.is_generation_current(call_id, call_generation)
                            and media_strategy_is_current(client, _prepare_softphone_media_update) and client.dialog is actual
                            and call_belongs_to_endpoint(registry, call_id, endpoint_id)):
                        if remote_offer:
                            client.local_video_rtp_port = actual.local_video_rtp_port
                            client.video_format = actual.video_format
                            client.video_formats = tuple(dict.fromkeys(item for item in
                                (actual.send_video_format, actual.recv_video_format) if item is not None))
                        _fire_call_event(hass, payload, "session")
                finally:
                    release_intent()

            async def rollback():
                if video_update is not None:
                    await video_update.rollback()
                audio_update.discard()
                discard_video()
                release_intent()

            prepared_returned = True
            return PreparedDialogMediaUpdate(audio_update.guarded(_commit), rollback=rollback, on_committed=published,
                answer_video_rtp_port=answer_port, answer_media_endpoints=answer_endpoints, validate=validate)
        finally:
            if not prepared_returned:
                if video_update is not None:
                    await video_update.rollback()
                if audio_update is not None:
                    audio_update.discard()
                discard_video()
                release_intent()

    return MediaStrategy(prepare=_prepare_softphone_media_update, endpoint_id=endpoint_id, kind="browser")
