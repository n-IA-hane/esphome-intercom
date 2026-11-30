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
from .media_ports import RtpPortReservation, reserve_sip_video_media
from .media_session_updates import commit_audio_session_update, commit_video_session_update, committed_video_format_state
from .runtime_data import require_runtime_data, sip_endpoint_manager
from .call_events import fire_call_event as _fire_call_event
from .browser_phone_data import _ha_softphone_store


_LOGGER = logging.getLogger(__name__)
_ACTIVE_STATES = frozenset({"in_call"})


def _video_formats(current: object | None = None) -> tuple:
    configured = tuple(getattr(current, "video_formats", ()) or ())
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


async def _prepare_client_reinvite(client, *, port: int, formats: tuple, direction: str, media_sockets=None):
    if not client.video_receive_allowed:
        direction = "sendonly" if direction in {"sendonly", "sendrecv"} else "inactive"
    options = {"media_sockets": media_sockets} if media_sockets and getattr(client, "media_endpoints", None) else {}
    candidate = await client.async_prepare_video_reinvite(
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        **options,
    )
    if candidate is not None or int(getattr(client, "last_sip_status_code", 0)) != 491:
        return candidate
    await asyncio.sleep(reinvite_retry_delay(owns_call_id=True))
    return await client.async_prepare_video_reinvite(
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
        **options,
    )


async def _prepare_endpoint_reinvite(
    manager,
    call_id: str,
    *,
    port: int,
    formats: tuple,
    direction: str,
):
    prepared = await manager.async_prepare_video_reinvite(
        call_id,
        local_video_rtp_port=port,
        video_formats=formats,
        video_direction=direction,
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
    )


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
    if session is None or str(store.get("state") or "") not in _ACTIVE_STATES:
        return False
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
                and (owned_source.adopted or owned_source.successor is not None or owned_source.held_video is not None)):
            return False
        return await _async_apply_send_video_intent(hass, endpoint_id, enabled)


async def _async_apply_retained_source_video_intent(hass, endpoint_id, enabled, session, client, media):
    """Keep the browser descriptor as owner after its retained SIP pickup."""
    from .local_call_media import ApplicationCallSource
    from .session_cleanup import async_wait_for_cleanup
    from .sip_endpoint import PreparedEndpointVideoReinvite

    registry = call_registry(hass)
    call_id, generation, token, owner = session.call_id, session.generation, session.token, session.owner
    previous = client.dialog
    formats = _video_formats(client)
    reservation = rtp_socket = rtcp_socket = prepared = None
    committed = False
    audio_update = None
    port = int(media.get("local_video_rtp_port") or 0)

    def owns():
        store = _ha_softphone_store(hass, endpoint_id)
        return (registry.get_session(call_id) is session
            and registry.is_generation_current(call_id, generation)
            and session.token == token and session.owner == owner
            and registry.resource_for(call_id, "softphone_media") is media
            and media.get("endpoint_id") == endpoint_id
            and registry.sip_client_for(call_id) is client
            and str(store.get("call_id") or "") == call_id
            and str(store.get("state") or "") in _ACTIVE_STATES)

    async def prepare():
        nonlocal prepared
        candidate = await _prepare_client_reinvite(client, port=port, formats=formats,
            direction="sendrecv" if enabled else "recvonly",
            media_sockets={"video": rtp_socket, "video_rtcp": rtcp_socket} if rtp_socket else None)
        if candidate is not None:
            identity = client.prepared_reinvite_identity(candidate)
            if identity is not None:
                prepared = PreparedEndpointVideoReinvite(client, None, identity.previous, candidate)

    async def restore():
        try:
            rollback = getattr(audio_update, "rollback", None)
            if rollback is not None:
                await rollback()
        finally:
            if owns() and (client.dialog is prepared.previous or client.dialog is prepared.candidate):
                restored = await prepared.restore(local_video_rtp_port=int(media.get("local_video_rtp_port") or 0),
                    video_formats=formats)
                if not restored and owns() and (client.dialog is prepared.previous or client.dialog is prepared.candidate):
                    from .endpoint_session import TerminationIntent
                    registry.request_termination(call_id, TerminationIntent("video_intent_restore_failed"), generation=generation)

    try:
        if not enabled and previous.video_format is None:
            media["camera_send_authorized"] = False
            _publish_intent_result(hass, endpoint_id, enabled=False, accepted=False,
                direction="inactive", negotiated=previous)
            return True
        if enabled and previous.video_format is None:
            reservation, rtp_socket, rtcp_socket = reserve_sip_video_media(hass)
            port = int(reservation.ports[1])
        await async_wait_for_cleanup(asyncio.create_task(prepare(), name="voip-browser-video-intent"))
        if not owns():
            return False
        if prepared is None:
            _publish_intent_result(hass, endpoint_id, enabled=enabled,
                accepted=previous.video_format is not None,
                direction=previous.local_video_direction,
                reason=f"sip_{int(getattr(client, 'last_sip_status_code', 0)) or 488}")
            return False
        candidate = prepared.candidate
        source = media["invite"]
        updated_source = ApplicationCallSource.from_peer_dialog(candidate,
            call_id=call_id, caller=source.caller, target=source.target,
            trunk_id=source.trunk_id, allow_video=True,
            max_forwards=source.max_forwards, outbound_trunk_id=source.outbound_trunk_id)
        # Peer audio changes still pass through the existing browser owner.
        if client.on_media_update is not None and any(
            getattr(candidate, name, None) != getattr(prepared.previous, name, None)
            for name in ("send_format", "recv_format", "recv_formats", "send_formats",
                         "dtmf_direction", "audio_payloads", "remote_rtp_host", "remote_rtp_port",
                         "remote_audio_rtcp_host", "remote_audio_rtcp_port", "audio_rtcp_allowed",
                         "local_audio_direction", "remote_audio_connection_held")
        ):
            audio_update = await client.on_media_update(prepared.previous, candidate, "LOCAL_VIDEO_INTENT")
            if audio_update is None:
                return False
        if not owns() or not prepared.commit():
            return False
        if audio_update is not None:
            await audio_update.commit()
        accepted_video = candidate.video_format is not None
        media["invite"] = updated_source
        media["video_direction"] = candidate.local_video_direction
        media["camera_send_authorized"] = bool(enabled)
        if not accepted_video or reservation is not None:
            from .media_reservation import release_video_media_reservation
            release_video_media_reservation(media)
            media["local_video_rtp_port"] = 0
        if reservation is not None and accepted_video:
            media["local_video_rtp_port"] = port
            media["video_rtp_reservation"] = reservation
            media["video_rtp_socket"] = rtp_socket
            media["video_rtcp_socket"] = rtcp_socket
            reservation = rtp_socket = rtcp_socket = None
        video_session = require_runtime_data(hass).media.sessions_for("video").get((call_id, endpoint_id))
        if video_session is not None and not video_session.removed:
            if accepted_video:
                video_session.camera_send_enabled = bool(enabled)
                commit_video_session_update(video_session, candidate, local_direction=candidate.local_video_direction)
            else:
                video_session.removed = True
                video_session.media_generation += 1
                video_session.update_event.set()
        committed = True
        if bool(_ha_softphone_store(hass, endpoint_id).get("send_video", False)) == bool(enabled):
            _publish_intent_result(hass, endpoint_id, enabled=enabled, accepted=accepted_video,
                direction=candidate.local_video_direction,
                reason="" if accepted_video or not enabled else "video_rejected", negotiated=candidate)
        return accepted_video or not enabled
    finally:
        try:
            if prepared is not None and not committed:
                await async_wait_for_cleanup(asyncio.create_task(restore(), name="voip-browser-video-intent-restore"))
        finally:
            if rtp_socket is not None:
                rtp_socket.close()
            if rtcp_socket is not None:
                rtcp_socket.close()
            if reservation is not None:
                reservation.release()


async def _async_apply_send_video_intent(
    hass: HomeAssistant,
    endpoint_id: str,
    enabled: bool,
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

    media = registry.resource_for(call_id, "softphone_media")
    gateway = media.get("gateway_video") if isinstance(media, dict) else None
    if gateway is not None:
        return await gateway.apply_camera(enabled)

    from .local_softphone_runtime import PendingLocalSource, local_softphone_bridge

    bridge = local_softphone_bridge(hass)
    if bridge is not None and bridge.get_call(call_id) is not None:
        snapshot = bridge.set_video_send(call_id, endpoint_id, enabled)
        direction = snapshot.video_direction_for(endpoint_id)
        _publish_intent_result(
            hass,
            endpoint_id,
            enabled=enabled,
            accepted=snapshot.video_enabled,
            direction=direction,
        )
        return True

    local_source = registry.resource_for(call_id, "browser_source")
    if isinstance(local_source, PendingLocalSource) and local_source.call.caller_endpoint_id == endpoint_id:
        from .local_video_source import apply_local_video_intent
        accepted = await apply_local_video_intent(local_source, enabled)
        _publish_intent_result(hass, endpoint_id, enabled=enabled, accepted=accepted,
            direction=str(local_source.media.get("video_direction") or "inactive"),
            negotiated=local_source.media.get("invite"))
        return accepted

    client = registry.sip_client_for(call_id)
    if client is not None and client.dialog is not None:
        from .local_call_media import ApplicationCallSource
        media = registry.resource_for(call_id, "softphone_media")
        if (isinstance(media, dict) and isinstance(media.get("invite"), ApplicationCallSource)
                and media.get("endpoint_id") == endpoint_id):
            return await _async_apply_retained_source_video_intent(hass, endpoint_id, enabled, session, client, media)
        previous = client.dialog
        formats = _video_formats(client)
        reservation = None
        rtp_socket = None
        rtcp_socket = None
        port = int(previous.local_video_rtp_port or 0)
        if enabled and previous.video_format is None:
            try:
                reservation, rtp_socket, rtcp_socket = reserve_sip_video_media(hass)
                port = int(reservation.ports[1])
            except (OSError, RuntimeError):
                _LOGGER.exception("Could not reserve video media call_id=%s", call_id)
                _publish_intent_result(
                    hass,
                    endpoint_id,
                    enabled=enabled,
                    accepted=False,
                    direction="inactive",
                    reason="local_video_resources_unavailable",
                )
                return False
        direction = "sendrecv" if enabled else "recvonly"
        try:
            candidate = await _prepare_client_reinvite(
                client,
                port=port,
                formats=formats,
                direction=direction,
                media_sockets={"video": rtp_socket, "video_rtcp": rtcp_socket} if rtp_socket is not None else None,
            )
            if candidate is not None:
                identity = client.prepared_reinvite_identity(candidate)
                if identity is None:
                    return False
                previous = identity.previous
            current_store = _ha_softphone_store(hass, endpoint_id)
            if (
                not registry.is_generation_current(call_id, generation)
                or str(current_store.get("call_id") or "") != call_id
                or str(current_store.get("state") or "") not in _ACTIVE_STATES
            ):
                if candidate is not None:
                    client.abort_prepared_reinvite(previous, candidate)
                return False
            if candidate is None:
                reason = f"sip_{int(getattr(client, 'last_sip_status_code', 0)) or 488}"
                _publish_intent_result(
                    hass,
                    endpoint_id,
                    enabled=enabled,
                    accepted=previous.video_format is not None,
                    direction=str(previous.local_video_direction or "inactive"),
                    reason=reason,
                )
                return False
            if not client.commit_prepared_reinvite(previous, candidate):
                client.abort_prepared_reinvite(previous, candidate)
                return False
            accepted_video = candidate.video_format is not None
            video_session = require_runtime_data(hass).media.sessions_for("video").get(
                (call_id, endpoint_id)
            )
            if video_session is not None and accepted_video:
                video_session.camera_send_enabled = bool(enabled)
                commit_video_session_update(
                    video_session,
                    candidate,
                    local_direction=candidate.local_video_direction,
                )
            elif video_session is not None:
                video_session.removed = True
                video_session.media_generation += 1
                video_session.update_event.set()
            if reservation is not None and accepted_video:
                previous_reservation = getattr(client, "media_reservation", None)
                if previous_reservation is not None:
                    retained = RtpPortReservation.merge(
                        hass, (previous_reservation.ports, reservation.ports),
                        (previous_reservation.ports[0], reservation.ports[1]),
                    )
                    previous_reservation.detach()
                    reservation.detach()
                    reservation = retained
                else:
                    reservation = RtpPortReservation.adopt_bound_source(
                        hass, client.local_rtp_port, reservation=reservation,
                        retained_port=reservation.ports[1],
                    )
                for previous_socket in (client.video_rtp_socket, client.video_rtcp_socket):
                    if previous_socket is not None:
                        previous_socket.close()
                client.media_reservation = reservation
                client.video_rtp_socket = rtp_socket
                client.video_rtcp_socket = rtcp_socket
                reservation = None
                rtp_socket = None
                rtcp_socket = None
            if bool(current_store.get("send_video", False)) == bool(enabled):
                _publish_intent_result(
                    hass,
                    endpoint_id,
                    enabled=enabled,
                    accepted=accepted_video,
                    direction=str(candidate.local_video_direction or "inactive"),
                    reason="" if accepted_video or not enabled else "video_rejected",
                    negotiated=candidate,
                )
            return accepted_video or not enabled
        finally:
            if rtp_socket is not None:
                rtp_socket.close()
            if rtcp_socket is not None:
                rtcp_socket.close()
            if reservation is not None:
                reservation.release()

    media = registry.resource_for(call_id, "softphone_media")
    manager = sip_endpoint_manager(hass)
    if not isinstance(media, dict) or manager is None or media.get("invite") is None:
        return False
    previous = media["invite"]
    formats = _video_formats()
    reservation = None
    rtp_socket = None
    rtcp_socket = None
    port = int(media.get("local_video_rtp_port") or 0)
    if enabled and previous.video_format is None:
        try:
            reservation, rtp_socket, rtcp_socket = reserve_sip_video_media(hass)
            port = int(reservation.ports[1])
        except (OSError, RuntimeError):
            _LOGGER.exception("Could not reserve inbound video media call_id=%s", call_id)
            return False
    direction = "sendrecv" if enabled else "recvonly"
    try:
        prepared = await _prepare_endpoint_reinvite(
            manager,
            call_id,
            port=port,
            formats=formats,
            direction=direction,
        )
        current_store = _ha_softphone_store(hass, endpoint_id)
        if (
            not registry.is_generation_current(call_id, generation)
            or str(current_store.get("call_id") or "") != call_id
            or str(current_store.get("state") or "") not in _ACTIVE_STATES
        ):
            if prepared is not None:
                await prepared.restore(
                    local_video_rtp_port=int(media.get("local_video_rtp_port") or 0),
                    video_formats=formats,
                )
            return False
        if prepared is None:
            status, _reason = manager.video_reinvite_result(call_id)
            _publish_intent_result(
                hass,
                endpoint_id,
                enabled=enabled,
                accepted=previous.video_format is not None,
                direction=str(media.get("video_direction") or "inactive"),
                reason=f"sip_{status or 488}",
            )
            return False
        if not prepared.commit():
            return False
        media["invite"] = prepared.candidate
        media["camera_send_authorized"] = bool(enabled)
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
        remote_video = sdp.parse_video_sdp(prepared.candidate.remote_sdp)
        negotiated_direction = (
            sdp.local_direction_for_offer(str(remote_video["direction"]))
            if remote_video is not None
            else "inactive"
        )
        media["video_direction"] = negotiated_direction
        video_session = browser_media.sessions_for("video").get((call_id, endpoint_id))
        if video_session is not None and accepted_video:
            video_session.camera_send_enabled = bool(enabled)
            commit_video_session_update(
                video_session,
                prepared.candidate,
                local_direction=negotiated_direction,
            )
        elif video_session is not None:
            video_session.removed = True
            video_session.media_generation += 1
            video_session.update_event.set()
        if not accepted_video:
            for key in ("video_rtp_socket", "video_rtcp_socket"):
                previous_socket = media.pop(key, None)
                if previous_socket is not None and video_session is None:
                    previous_socket.close()
            previous_reservation = media.pop("video_rtp_reservation", None)
            if previous_reservation is not None:
                previous_reservation.release()
            media["local_video_rtp_port"] = 0
        if reservation is not None and accepted_video:
            media["local_video_rtp_port"] = port
            media["video_rtp_reservation"] = reservation
            media["video_rtp_socket"] = rtp_socket
            media["video_rtcp_socket"] = rtcp_socket
            reservation = None
            rtp_socket = None
            rtcp_socket = None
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
    finally:
        if rtp_socket is not None:
            rtp_socket.close()
        if rtcp_socket is not None:
            rtcp_socket.close()
        if reservation is not None:
            reservation.release()
