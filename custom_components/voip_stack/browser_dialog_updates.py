"""Re-offers for a browser connected to an existing outgoing SIP dialog."""

from .endpoint_lifecycle import call_registry
from .media_offer_answer import validate_direct_video_reoffer
from .media_session_updates import (
    commit_audio_session_update,
    commit_video_session_update,
    committed_video_format_state,
)
from .runtime_data import require_runtime_data
from .sip_client import PreparedDialogMediaUpdate, SipMediaUpdatePending
from .media_ports import reserve_sip_video_media
from .local_call_media import ApplicationCallSource
from .browser_phone_data import _ha_softphone_store
from .call_events import fire_call_event as _fire_call_event


def attach_browser_dialog_updates(hass, client, endpoint_id, source_device_id, *, source_call_id=""):
    registry = call_registry(hass)
    async def _prepare_softphone_media_update(previous, updated, method):
        """Stage one peer re-offer for the live HA browser media owner."""

        call_id = source_call_id or client.dialog_ids.call_id
        session = registry.sessions.get(registry.resolve_session_id(call_id))
        if session is None:
            return None
        remote_offer = bool(getattr(client, "remote_offer_pending", False))
        intent_owned = False
        if remote_offer:
            if session.video_intent_lock.locked():
                raise SipMediaUpdatePending
            await session.video_intent_lock.acquire()
            intent_owned = True
        reservation = rtp_socket = rtcp_socket = None
        installed = prepared_returned = False
        def release_intent():
            nonlocal intent_owned
            if intent_owned:
                intent_owned = False
                session.video_intent_lock.release()
        def discard_video():
            if reservation is not None and not installed:
                rtp_socket.close()
                rtcp_socket.close()
                reservation.release()
        try:
            call_generation = session.generation
            owner, descriptor = session.owner, registry.resource_for(call_id, "softphone_media")
            owned_source = registry.resource_for(call_id, "owned_sip_source")
            if (remote_offer and owned_source is not None and owned_source.endpoint_id == endpoint_id
                    and (owned_source.adopted or owned_source.successor is not None or owned_source.held_video is not None)):
                raise SipMediaUpdatePending
            audio_reservation = descriptor.get("rtp_reservation") if isinstance(descriptor, dict) else client.media_reservation
            def owns():
                return (session.live and registry.get_session(call_id) is session
                    and registry.is_generation_current(call_id, call_generation)
                    and session.owner == owner and client.dialog is previous
                    and (registry.sip_client_for(call_id) is client or registry.source_sip_client_for(call_id) is client)
                    and registry.resource_for(call_id, "softphone_media") is descriptor
                    and (descriptor.get("rtp_reservation") is audio_reservation if isinstance(descriptor, dict)
                         else client.media_reservation is audio_reservation)
                    and (not isinstance(descriptor, dict) or descriptor.get("endpoint_id") == endpoint_id))
            if not owns():
                return None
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
                if isinstance(source, ApplicationCallSource):
                    existing_socket = descriptor.get("video_rtp_socket")
                    if existing_socket is not None:
                        answer_port = existing_socket.getsockname()[1]
                        video_sockets = {"video": existing_socket, "video_rtcp": descriptor.get("video_rtcp_socket")}
                    else:
                        try:
                            reservation, rtp_socket, rtcp_socket = reserve_sip_video_media(hass, video_only=True)
                        except (OSError, RuntimeError):
                            return None
                        answer_port = int(reservation.ports[-1])
                        video_sockets = {"video": rtp_socket, "video_rtcp": rtcp_socket}
                elif descriptor is None and client.video_rtp_socket is not None:
                    answer_port = client.video_rtp_socket.getsockname()[1]
                    video_sockets = {"video": client.video_rtp_socket, "video_rtcp": client.video_rtcp_socket}
                else:
                    return None
                if client.media_endpoints:
                    if client.discover_media_sockets is None:
                        return None
                    additional = await client.discover_media_sockets(video_sockets)
                    answer_endpoints = {**client.media_endpoints, **additional}
                if not owns():
                    return None
            updated_source = (ApplicationCallSource.from_peer_dialog(updated,
                call_id=call_id, caller=session.caller, target=session.callee, allow_video=True,
                trunk_id=str(session.metadata.get("inbound_trunk_id") or ""),
                max_forwards=source.max_forwards, outbound_trunk_id=source.outbound_trunk_id)
                if isinstance(source, ApplicationCallSource) else None)

            payload = None
            async def _commit() -> None:
                nonlocal payload, installed
                if not registry.is_generation_current(call_id, call_generation):
                    raise RuntimeError(
                        "SIP softphone media update belongs to a terminated call"
                    )
                if updated_source is not None:
                    descriptor["invite"] = updated_source
                    descriptor["video_direction"] = updated.local_video_direction
                    if answer_port is not None:
                        descriptor["local_video_rtp_port"] = answer_port
                    if reservation is not None:
                        descriptor["video_rtp_reservation"] = reservation
                        descriptor["video_rtp_socket"] = rtp_socket
                        descriptor["video_rtcp_socket"] = rtcp_socket
                        installed = True
                if audio_session is not None:
                    commit_audio_session_update(
                        audio_session,
                        updated,
                        dtmf_payload_type=updated.dtmf_payload_type,
                        dtmf_events=updated.dtmf_events,
                    )
                if video_session is not None and not video_session.removed and updated_video is not None and not added_video:
                    registry.clear_video_parameter_sets(call_id)
                    commit_video_session_update(
                        video_session,
                        updated,
                        local_direction=updated.local_video_direction,
                    )
                elif video_session is not None and updated_video is None:
                    video_session.removed = True
                    video_session.media_generation += 1
                    video_session.update_event.set()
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

            def published(actual):
                try:
                    from .call_scope import call_belongs_to_endpoint
                    if (payload is not None and registry.is_generation_current(call_id, call_generation)
                            and client.on_media_update is _prepare_softphone_media_update and client.dialog is actual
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
                discard_video()
                release_intent()

            prepared_returned = True
            return PreparedDialogMediaUpdate(_commit, rollback=rollback, on_committed=published,
                answer_video_rtp_port=answer_port, answer_media_endpoints=answer_endpoints)
        finally:
            if not prepared_returned:
                discard_video()
                release_intent()

    client.on_media_update = _prepare_softphone_media_update
