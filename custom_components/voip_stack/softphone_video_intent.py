"""Apply browser camera intent to the currently owned call generation."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.core import HomeAssistant

from .config import transport_config
from .const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from .core import sdp
from .core.sip_transaction import reinvite_retry_delay
from .core.sdp import DEFAULT_VIDEO_FORMATS, browser_video_send_supported
from .endpoint_lifecycle import call_registry
from .sip_bridge import acquire_leg_video
from .media_session_updates import commit_audio_session_update, commit_video_session_update as commit_video_session_update, committed_video_format_state
from .runtime_data import require_runtime_data
from .sip_leg_control import inbound_sip_dialog
from .call_events import fire_call_event as _fire_call_event
from .browser_phone_data import _ha_softphone_store
from .browser_media_descriptor import browser_media_descriptor


_LOGGER = logging.getLogger(__name__)
_ACTIVE_STATES = frozenset({"in_call"})


def _video_formats(current: object | None = None, *, camera_send: bool = False) -> tuple:
    configured = tuple(
        item for item in (getattr(current, "video_formats", ()) or ())
        if not camera_send or browser_video_send_supported(item)
    )
    if configured:
        return configured
    return tuple(
        item for item in DEFAULT_VIDEO_FORMATS if browser_video_send_supported(item)
    )


def _publish_intent_result(
    hass: HomeAssistant,
    endpoint_id: str,
    *,
    enabled: bool,
    accepted: bool,
    direction: str,
    reason: str = "",
    negotiated: object | None = None,
) -> None:
    store = _ha_softphone_store(hass, endpoint_id)
    if negotiated is not None:
        store.update(committed_video_format_state(negotiated))
    store.update(
        {
            "video_active": bool(accepted and direction != "inactive"),
            "video_requested": bool(enabled),
            "video_negotiated": bool(accepted),
            "video_status": (
                "degraded" if reason and accepted else "rejected" if reason
                else "active" if accepted and direction != "inactive" else "inactive"
            ),
            "video_failure_reason": reason,
            "video_direction": direction,
            "last_sip_event": "LOCAL_VIDEO_INTENT",
            "media_renegotiations": int(store.get("media_renegotiations") or 0)
            + int(accepted),
        }
    )
    _fire_call_event(hass, dict(store, endpoint_id=endpoint_id), "session")


async def _prepare_client_reinvite(client, *, port: int, formats: tuple, direction: str,
                                   direction_only: bool, media_sockets=None):
    if not client.video_receive_allowed:
        direction = "sendonly" if direction in {"sendonly", "sendrecv"} else "inactive"
    options = {"media_sockets": media_sockets} if media_sockets and getattr(client, "media_endpoints", None) else {}
    candidate = await client.async_prepare_video_reinvite(
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        video_direction_only=direction_only,
        **options,
    )
    if candidate is not None or int(getattr(client, "last_sip_status_code", 0)) != 491:
        return candidate
    await asyncio.sleep(reinvite_retry_delay(owns_call_id=True))
    return await client.async_prepare_video_reinvite(
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        video_direction_only=direction_only,
        **options,
    )


async def _prepare_endpoint_reinvite(
    manager,
    call_id: str,
    *,
    port: int,
    formats: tuple,
    direction: str,
    direction_only: bool,
):
    prepared = await manager.async_prepare_video_reinvite(
        call_id,
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        video_direction_only=direction_only,
    )
    status, _reason = manager.video_reinvite_result(call_id)
    if prepared is not None or status != 491:
        return prepared
    await asyncio.sleep(reinvite_retry_delay(owns_call_id=False))
    return await manager.async_prepare_video_reinvite(
        call_id,
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        video_direction_only=direction_only,
    )


async def _compensate_intent(hass, call_id, prepared, *, owns):
    """Restore the actual accepted AV answer, without touching a successor."""
    from .bridge_media_updates import compensate_source_media
    from .endpoint_session import TerminationIntent
    from .session_cleanup import async_wait_for_cleanup

    restored = await async_wait_for_cleanup(asyncio.create_task(
        compensate_source_media(hass, call_id, prepared, owner_guard=owns),
        name="voip-camera-intent-compensation"))
    if (restored is None and owns()
            and (prepared.is_current(prepared.previous) or prepared.is_current(prepared.candidate))):
        registry = call_registry(hass)
        session = registry.get_session(registry.resolve_session_id(call_id))
        if session is not None:
            registry.request_termination(call_id, TerminationIntent("video_intent_restore_failed"),
                generation=session.generation)


async def async_apply_send_video_intent(
    hass: HomeAssistant,
    endpoint_id: str,
    enabled: bool,
) -> bool:
    """Apply camera intent without creating a parallel call lifecycle."""

    store = _ha_softphone_store(hass, endpoint_id)
    call_id = str(store.get("call_id") or "").strip()
    registry = call_registry(hass)
    session = registry.get_session(call_id) if call_id else None
    if (session is None or not session.live or endpoint_id not in session.endpoint_claims
            or str(store.get("state") or "") not in _ACTIVE_STATES):
        return False
    from .media_camera_authorization import request_camera_send
    authorization = request_camera_send(hass, session, endpoint_id, enabled)
    generation = session.generation
    async with session.video_intent_lock:
        current = _ha_softphone_store(hass, endpoint_id)
        if (
            registry.get_session(call_id) is not session
            or not registry.is_generation_current(call_id, generation)
            or str(current.get("call_id") or "") != call_id
            or str(current.get("state") or "") not in _ACTIVE_STATES
        ):
            return False
        owned_source = registry.resource_for(call_id, "owned_sip_source")
        if (owned_source is not None and getattr(owned_source, "endpoint_id", None) == endpoint_id
                and (owned_source.adopted or owned_source.successor is not None)):
            return False
        return await _async_apply_send_video_intent(hass, endpoint_id, enabled, authorization.admitted())


async def _async_apply_retained_source_video_intent(hass, endpoint_id, enabled, session, client, media, authorization):
    """Publish the complete accepted contract on the existing SIP media leg."""
    from .local_call_media import ApplicationCallSource, LocalAudioContract
    from .session_cleanup import async_wait_for_cleanup
    from .sip_endpoint import PreparedEndpointVideoReinvite

    registry = call_registry(hass)
    call_id, generation, owner = session.call_id, session.generation, session.owner
    client_leg = registry.client_leg_for(client, call_id=call_id)
    if client_leg is None:
        return False
    previous = client.dialog
    formats = _video_formats(client, camera_send=enabled)
    prepared = audio_update = video_update = None
    committed = False
    stream = None
    port = int(previous.local_video_rtp_port or 0)

    def owns():
        store = _ha_softphone_store(hass, endpoint_id)
        return (registry.get_session(call_id) is session and session.live
            and registry.is_generation_current(call_id, generation) and session.owner == owner
            and browser_media_descriptor(registry, call_id, endpoint_id) is media
            and (not isinstance(media, dict) or media.get("endpoint_id") == endpoint_id)
            and (registry.sip_client_for(call_id) is client or registry.source_sip_client_for(call_id) is client)
            and registry.client_leg_for(client, call_id=call_id) is client_leg
            and str(store.get("call_id") or "") == call_id
            and str(store.get("state") or "") in _ACTIVE_STATES)

    async def prepare():
        nonlocal prepared
        candidate = await _prepare_client_reinvite(client, port=port, formats=formats,
            direction="sendrecv" if enabled else "recvonly",
            direction_only=(not enabled or previous.video_format is None
                or browser_video_send_supported(previous.send_video_format)),
            media_sockets={"video": stream.rtp_socket, "video_rtcp": stream.rtcp_socket}
                if stream is not None and "video" not in client.media_endpoints else None)
        if candidate is not None:
            identity = client.prepared_reinvite_identity(candidate)
            if identity is not None:
                prepared = PreparedEndpointVideoReinvite(client, None, identity.previous, candidate)

    try:
        if not enabled and previous.video_format is None:
            if isinstance(media, dict):
                media["camera_send_authorized"] = False
            _publish_intent_result(hass, endpoint_id, enabled=False, accepted=False,
                direction="inactive", negotiated=previous)
            return True
        if port or enabled:
            stream = acquire_leg_video(hass, call_id, client_leg.leg_id)
            port = stream.local_port
        await async_wait_for_cleanup(asyncio.create_task(prepare(), name="voip-browser-video-intent"))
        if not owns():
            return False
        if prepared is None:
            _publish_intent_result(hass, endpoint_id, enabled=enabled,
                accepted=previous.video_format is not None, direction=previous.local_video_direction,
                reason=f"sip_{int(getattr(client, 'last_sip_status_code', 0)) or 488}")
            return False
        candidate = prepared.candidate
        leg = registry.get_leg_media(call_id, client_leg.leg_id)
        if leg is None or leg.audio is None:
            raise RuntimeError("The accepted SIP dialog has no audio media owner")
        audio_update = leg.audio.prepare_media_update(LocalAudioContract.from_dialog(candidate))
        browser_media = require_runtime_data(hass).media
        video_session = browser_media.sessions_for("video").get((call_id, endpoint_id))
        if video_session is not None and not video_session.removed:
            from .video_receive_generation import prepare_video_session_update
            video_update = await prepare_video_session_update(video_session, candidate,
                local_direction=candidate.local_video_direction)
        source = media.get("invite") if isinstance(media, dict) else None
        updated_source = (ApplicationCallSource.from_peer_dialog(candidate, call_id=call_id,
            caller=source.caller, target=source.target, trunk_id=source.trunk_id, allow_video=True,
            max_forwards=source.max_forwards, outbound_trunk_id=source.outbound_trunk_id)
            if isinstance(source, ApplicationCallSource) else None)
        async def publish():
            nonlocal committed
            audio_update.validate()
            if video_update is not None:
                video_update.validate()
            if not owns() or not prepared.commit():
                return False
            audio_update.commit(notify=False)
            authorized = authorization.apply(notify_worker=video_update is None)
            accepted_video = candidate.video_format is not None
            browser_media = require_runtime_data(hass).media
            audio_session = browser_media.sessions_for("audio").get((call_id, endpoint_id))
            if audio_session is not None:
                commit_audio_session_update(audio_session, candidate,
                    dtmf_payload_type=candidate.dtmf_payload_type, dtmf_events=candidate.dtmf_events)
            if isinstance(media, dict):
                if updated_source is not None:
                    media["invite"] = updated_source
                media.update(video_direction=candidate.local_video_direction,
                    camera_send_authorized=authorized, local_video_rtp_port=port if accepted_video else 0)
                if stream is not None:
                    media.update(video_stream=stream, video_leg_id=client_leg.leg_id,
                        video_rtp_socket=stream.rtp_socket, video_rtcp_socket=stream.rtcp_socket)
            if video_update is not None:
                video_update.commit()
            elif stream is not None:
                from .sip_bridge import dialog_video_rtp_peer
                from .video_media_leg import video_leg
                video_leg(stream).accept(dialog_video_rtp_peer(candidate) if accepted_video else None)
            audio_update.finish()
            committed = True
            if bool(_ha_softphone_store(hass, endpoint_id).get("send_video", False)) == bool(enabled):
                _publish_intent_result(hass, endpoint_id, enabled=enabled, accepted=accepted_video,
                    direction=candidate.local_video_direction,
                    reason="" if accepted_video or not enabled else "video_rejected", negotiated=candidate)
            return accepted_video or not enabled
        return await audio_update.guarded(publish)()
    finally:
        if not committed:
            authorization.apply(compensating=True, notify_worker=video_update is None)
        if video_update is not None:
            if committed:
                await video_update.finalize()
            else:
                await video_update.rollback()
        if audio_update is not None:
            audio_update.discard()
        if prepared is not None and not committed:
            if ((client._closing or client._closed)
                    and (prepared.is_current(prepared.previous) or prepared.is_current(prepared.candidate))):
                # The exact accepted exchange still needs terminal cleanup;
                # a closing owner must never negotiate a compensating offer.
                client.abort_prepared_reinvite(prepared.previous, prepared.candidate)
            elif owns():
                await _compensate_intent(hass, call_id, prepared, owns=owns)


async def _async_apply_send_video_intent(
    hass: HomeAssistant,
    endpoint_id: str,
    enabled: bool,
    authorization,
) -> bool:
    """Prepare and publish one camera choice while its call owner is locked."""

    store = _ha_softphone_store(hass, endpoint_id)
    call_id = str(store.get("call_id") or "").strip()
    if not call_id or str(store.get("state") or "") not in _ACTIVE_STATES:
        return False
    cfg = transport_config(hass)
    directory = require_runtime_data(hass).endpoints
    endpoint = directory.get(endpoint_id)
    if enabled and not (
        bool(cfg.get(CONF_SIP_VIDEO, False))
        and bool(cfg.get(CONF_VIDEO_CAMERA_SEND, False))
        and endpoint is not None and endpoint.supports("video")
    ):
        _publish_intent_result(
            hass,
            endpoint_id,
            enabled=enabled,
            accepted=False,
            direction="inactive",
            reason="video_disabled",
        )
        return False

    registry = call_registry(hass)
    session = registry.get_session(call_id)
    if session is None:
        return False
    generation = session.generation

    media = browser_media_descriptor(registry, call_id, endpoint_id)
    gateway = media.get("gateway_video") if isinstance(media, dict) else None
    if gateway is not None:
        return await gateway.apply_camera(enabled, authorization=authorization)

    from .local_softphone_runtime import PendingLocalSource, local_softphone_bridge

    local_source = registry.resource_for(call_id, "browser_source")
    if isinstance(local_source, PendingLocalSource) and local_source.call.caller_endpoint_id == endpoint_id:
        from .local_video_source import apply_local_video_intent
        accepted = await apply_local_video_intent(local_source, enabled, authorization=authorization)
        _publish_intent_result(hass, endpoint_id, enabled=enabled, accepted=accepted,
            direction=str(local_source.media.get("video_direction") or "inactive"),
            negotiated=local_source.media.get("invite"))
        return accepted


    bridge = local_softphone_bridge(hass)
    if bridge is not None and bridge.get_call(call_id) is not None:
        snapshot = bridge.set_video_send(call_id, endpoint_id, authorization.apply())
        direction = snapshot.video_direction_for(endpoint_id)
        _publish_intent_result(
            hass,
            endpoint_id,
            enabled=enabled,
            accepted=snapshot.video_enabled,
            direction=direction,
        )
        return True


    client = registry.sip_client_for(call_id)
    if client is not None and client.dialog is not None:
        return await _async_apply_retained_source_video_intent(
            hass, endpoint_id, enabled, session, client, media, authorization)

    media = browser_media_descriptor(registry, call_id, endpoint_id)
    manager, wire_id, _uri = inbound_sip_dialog(require_runtime_data(hass), call_id)
    if not isinstance(media, dict) or manager is None or media.get("invite") is None:
        return False
    previous = media["invite"]
    session_owner = session.owner

    def owns():
        current = _ha_softphone_store(hass, endpoint_id)
        return (registry.get_session(call_id) is session and session.live
            and registry.is_generation_current(call_id, generation)
            and session.owner == session_owner
            and browser_media_descriptor(registry, call_id, endpoint_id) is media
            and str(current.get("call_id") or "") == call_id
            and str(current.get("state") or "") in _ACTIVE_STATES)

    formats = _video_formats()
    stream = None
    prepared = audio_update = video_update = None
    committed = False
    port = int(media.get("local_video_rtp_port") or 0)
    if port or enabled:
        try:
            stream = acquire_leg_video(hass, call_id, wire_id)
            port = stream.local_port
        except (OSError, RuntimeError):
            _LOGGER.exception("Could not reserve inbound video media call_id=%s", call_id)
            return False
    direction = "sendrecv" if enabled else "recvonly"

    async def prepare():
        nonlocal prepared
        prepared = await _prepare_endpoint_reinvite(
            manager, wire_id, port=port, formats=formats, direction=direction,
            direction_only=(not enabled or previous.video_format is None
                or browser_video_send_supported(previous.send_video_format)))

    try:
        from .session_cleanup import async_wait_for_cleanup
        await async_wait_for_cleanup(asyncio.create_task(prepare(), name="voip-inbound-camera-intent"))
        current_store = _ha_softphone_store(hass, endpoint_id)
        if not owns():
            return False
        if prepared is None:
            status, _reason = manager.video_reinvite_result(wire_id)
            _publish_intent_result(
                hass,
                endpoint_id,
                enabled=enabled,
                accepted=previous.video_format is not None,
                direction=str(media.get("video_direction") or "inactive"),
                reason=f"sip_{status or 488}",
            )
            return False
        owner = registry.get_leg_media(call_id, wire_id)
        if owner is None or owner.audio is None:
            raise RuntimeError("The accepted SIP caller has no audio media owner")
        audio_update = owner.audio.prepare_media_update(prepared.candidate)
        browser_media = require_runtime_data(hass).media
        video_session = browser_media.sessions_for("video").get((call_id, endpoint_id))
        remote_video = sdp.parse_video_sdp(prepared.candidate.remote_sdp)
        negotiated_direction = (sdp.local_direction_for_offer(str(remote_video["direction"]))
            if remote_video is not None else "inactive")
        if video_session is not None and not video_session.removed:
            from .video_receive_generation import prepare_video_session_update
            video_update = await prepare_video_session_update(video_session, prepared.candidate,
                local_direction=negotiated_direction)
        async def publish():
            nonlocal committed
            if not owns():
                return False
            audio_update.validate()
            if video_update is not None:
                video_update.validate()
            if not prepared.commit():
                return False
            audio_update.commit(notify=False)
            media["invite"] = prepared.candidate
            authorized = authorization.apply(notify_worker=video_update is None)
            media["camera_send_authorized"] = authorized
            browser_media = require_runtime_data(hass).media
            audio_session = browser_media.sessions_for("audio").get((call_id, endpoint_id))
            # Preserve an unchanged audio pipeline on a video-only renegotiation.
            # An accepted audio delta must wake its existing media owner as well as
            # replacing the signaling DTO, even when the peer rejects video.
            if audio_session is not None and any(
                getattr(prepared.candidate, name, None) != getattr(previous, name, None)
                for name in ("send_format", "recv_format", "recv_formats", "send_formats",
                             "dtmf_direction", "audio_payloads", "remote_rtp_host", "remote_rtp_port",
                             "remote_audio_rtcp_host", "remote_audio_rtcp_port", "audio_rtcp_allowed",
                             "local_audio_direction", "remote_audio_connection_held")
            ):
                events = prepared.candidate.recv_dtmf_format
                commit_audio_session_update(audio_session, prepared.candidate,
                    dtmf_payload_type=events.payload_type if events is not None else None,
                    dtmf_events=events.events if events is not None else frozenset())
            accepted_video = prepared.candidate.video_format is not None
            media["video_direction"] = negotiated_direction
            if video_update is not None:
                video_update.commit()
            elif stream is not None:
                from .sip_bridge import invite_video_rtp_peer
                from .video_media_leg import video_leg
                video_leg(stream).accept(invite_video_rtp_peer(prepared.candidate) if accepted_video else None)
            media["local_video_rtp_port"] = port if accepted_video else 0
            if stream is not None:
                media.update(video_stream=stream, video_leg_id=wire_id,
                    video_rtp_socket=stream.rtp_socket, video_rtcp_socket=stream.rtcp_socket)
            audio_update.finish()
            committed = True
            if bool(current_store.get("send_video", False)) == bool(enabled):
                _publish_intent_result(
                    hass,
                    endpoint_id,
                    enabled=enabled,
                    accepted=accepted_video,
                    direction=negotiated_direction,
                    reason="" if accepted_video or not enabled else "video_rejected",
                    negotiated=prepared.candidate,
                )
            return accepted_video or not enabled
        return await audio_update.guarded(publish)()
    finally:
        if not committed:
            authorization.apply(compensating=True, notify_worker=video_update is None)
        if video_update is not None:
            if committed:
                await video_update.finalize()
            else:
                await video_update.rollback()
        if audio_update is not None:
            audio_update.discard()
        if prepared is not None and not committed and owns():
            await _compensate_intent(hass, wire_id, prepared, owns=owns)
