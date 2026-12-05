"""Apply browser camera intent to the currently owned call generation."""

from __future__ import annotations

from ..media.source_offer import compensate_camera_offer
from ...drivers.ws.frame_ports import document_audio_port


from ...drivers.ws.participants import find_document_participant


from ...drivers.sip import calls as sip_calls
from ...drivers.sip.dialog_observations import confirmed_client_for
from ...drivers.sip.hold import PreparedSipHold

from ...pbx.call.causes import TerminalReason
from ...pbx.bridge.video import HasConnectionVideoUpgrade


import logging
import inspect

from homeassistant.core import HomeAssistant

from ..configuration.config import transport_config
from ..configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from ...core import sdp
from ...core.sdp import DEFAULT_VIDEO_FORMATS, browser_video_send_supported
from ..runtime.entry import call_runtime_artifacts as call_registry
from ..media.sip_bridge import acquire_leg_video
from ...drivers.ws.media_session_updates import commit_audio_session_update, commit_video_session_update as commit_video_session_update
from ..runtime.entry import require_runtime_data
from ..sip.signaling import inbound_sip_dialog
from ..presentation.browser_phone_data import _ha_softphone_store
from ...drivers.ws.browser_media_descriptor import browser_media_descriptor, record_browser_media_observation
from ...drivers.ws.camera import DocumentCameraRelation
from ...drivers.sip.video_renegotiation import (
    prepare_client_video_reinvite as _prepare_client_reinvite,
    prepare_endpoint_video_reinvite as _prepare_endpoint_reinvite,
)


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


def _record_intent_result(
    hass: HomeAssistant,
    session,
    endpoint_id: str,
    *,
    enabled: bool,
    accepted: bool,
    reason: str = "",
) -> None:
    record_browser_media_observation(call_registry(hass), session, endpoint_id,
        method="LOCAL_VIDEO_INTENT", video_requested=enabled,
        failure_detail=reason, accepted=accepted)


async def async_apply_send_video_intent(
    hass: HomeAssistant,
    endpoint_id: str,
    enabled: bool,
) -> bool:
    """Apply camera intent without creating a parallel call lifecycle."""

    registry = call_registry(hass)
    endpoint = require_runtime_data(hass).endpoints.get(endpoint_id)
    call_id = endpoint.active_call_id if endpoint is not None else ""
    session = registry.get_session(registry.resolve_session_id(call_id)) if call_id else None
    participant = find_document_participant(session, endpoint_id) if session is not None else None
    if (session is None or not session.live or endpoint_id not in session.endpoint_claims
            or participant is None or participant.state not in _ACTIVE_STATES):
        return False
    call_id = session.call_id
    control = session.control
    from ..media.media_camera_authorization import request_camera_send
    authorization = request_camera_send(hass, session, endpoint_id, enabled)
    generation = session.generation
    connection = registry.resource_for(call_id, "relay")
    if document_audio_port(participant) is not None and isinstance(connection, HasConnectionVideoUpgrade):
        # OFF has already revoked capture. Wait outside the intention lock,
        # then revalidate this Call and connection before applying the choice.
        await connection.video_upgrade.wait()
    async with session.video_intent_lock:
        if (
            registry.get_session(call_id) is not session
            or not registry.is_generation_current(call_id, generation)
            or session.control is not control
            or registry.resource_for(call_id, "relay") is not connection
            or not session.live or endpoint_id not in session.endpoint_claims
            or find_document_participant(session, endpoint_id) is not participant
            or participant.state not in _ACTIVE_STATES
        ):
            return False
        return await _async_apply_send_video_intent(hass, session, endpoint_id, enabled, authorization.admitted())


async def _async_apply_retained_source_video_intent(hass, endpoint_id, enabled, session, client, media, authorization):
    """Publish the complete accepted contract on the existing SIP media leg."""
    from ...core.media.application_source import ApplicationCallSource
    from ...drivers.sip.application_source import application_source_from_dialog
    from ...core.task_cleanup import async_wait_for_cleanup
    from ...drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite

    registry = call_registry(hass)
    call_id, generation, control = session.call_id, session.generation, session.control
    participant = find_document_participant(session, endpoint_id)
    client_leg = sip_calls.client_leg_for(registry, client, call_id=call_id)
    if client_leg is None or client_leg.driver is None:
        return False
    driver = client_leg.driver
    owner = client_leg.media
    if owner is None or owner.audio is None:
        return False
    audio = owner.audio
    previous = client.dialog
    formats = _video_formats(client, camera_send=enabled)
    prepared = audio_update = video_update = None
    committed = False
    stream = None
    port = int(previous.local_video_rtp_port or 0)

    def owns():
        return (registry.get_session(call_id) is session and session.live
            and registry.is_generation_current(call_id, generation) and session.control is control
            and browser_media_descriptor(registry, call_id, endpoint_id) is media
            and (not isinstance(media, dict) or media.get("endpoint_id") == endpoint_id)
            and (sip_calls.sip_client_for(registry, call_id) is client or sip_calls.source_sip_client_for(registry, call_id) is client)
            and sip_calls.client_leg_for(registry, client, call_id=call_id) is client_leg
            and client_leg.driver is driver and driver.current()
            and client_leg.media is owner and owner.audio is audio
            and endpoint_id in session.endpoint_claims
            and find_document_participant(session, endpoint_id) is participant
            and participant is not None and participant.state in _ACTIVE_STATES)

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
            _record_intent_result(hass, session, endpoint_id, enabled=False, accepted=False)
            return True
        if port or enabled:
            stream = acquire_leg_video(hass, call_id, client_leg.leg_id)
            port = stream.local_port
        await async_wait_for_cleanup(session.create_task(prepare(), name="voip-browser-video-intent"))
        if not owns():
            return False
        if prepared is None:
            _record_intent_result(hass, session, endpoint_id, enabled=enabled, accepted=False, reason=f"sip_{int(getattr(client, 'last_sip_status_code', 0)) or 488}")
            return False
        candidate = prepared.candidate
        audio_update = PreparedSipHold(driver, audio, candidate)
        browser_media = require_runtime_data(hass).media
        video_session = browser_media.sessions_for("video").get((call_id, endpoint_id))
        if video_session is not None and not video_session.removed:
            from ...core.media.video_revision import prepare_video_session_update
            video_update = await prepare_video_session_update(video_session, candidate,
                local_direction=candidate.local_video_direction)
        source = media.get("invite") if isinstance(media, dict) else None
        updated_source = (application_source_from_dialog(candidate, call_id=call_id,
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
                from ...drivers.sip.bridge_contract import dialog_video_rtp_peer
                from ...drivers.sip.video_media_leg import video_leg
                video_leg(stream).accept(dialog_video_rtp_peer(candidate) if accepted_video else None)
            audio_update.finish()

            def publish_observation():
                if bool(_ha_softphone_store(hass, endpoint_id).get("send_video", False)) == bool(enabled):
                    _record_intent_result(hass, session, endpoint_id, enabled=enabled,
                        accepted=accepted_video,
                        reason='' if accepted_video or not enabled else 'video_rejected')

            audio_update.commit_accepted(candidate, publish=publish_observation)
            committed = True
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
                await compensate_camera_offer(hass, session=session, participation_id=call_id, prepared=prepared, owns=owns)


async def _async_apply_send_video_intent(
    hass: HomeAssistant,
    session,
    endpoint_id: str,
    enabled: bool,
    authorization,
) -> bool:
    """Prepare and publish one camera choice while its call owner is locked."""

    call_id = session.call_id
    cfg = transport_config(hass)
    directory = require_runtime_data(hass).endpoints
    endpoint = directory.get(endpoint_id)
    if enabled and not (
        bool(cfg.get(CONF_SIP_VIDEO, False))
        and bool(cfg.get(CONF_VIDEO_CAMERA_SEND, False))
        and endpoint is not None and endpoint.supports("video")
    ):
        _record_intent_result(hass, session, endpoint_id, enabled=enabled, accepted=False, reason='video_disabled')
        return False

    registry = call_registry(hass)
    generation = session.generation
    participant = find_document_participant(session, endpoint_id)

    media = browser_media_descriptor(registry, call_id, endpoint_id)
    native: DocumentCameraRelation | None = media.get("native_video") if isinstance(media, dict) else None
    if native is not None:
        control = session.control

        def native_current() -> bool:
            return (
                native.current
                and registry.get_session(call_id) is session
                and registry.is_generation_current(call_id, generation)
                and session.control is control
                and find_document_participant(session, endpoint_id) is participant
                and participant is not None
                and participant.state in _ACTIVE_STATES
                and browser_media_descriptor(registry, call_id, endpoint_id) is media
                and media.get("native_video") is native
                and authorization.current
                and authorization.state.owner is media
            )

        if not native_current():
            return False
        outcome = native.apply_camera(endpoint_id, enabled, authorization)
        if inspect.isawaitable(outcome):
            outcome = await outcome
        if not native_current():
            return False
        _record_intent_result(hass, session, endpoint_id, enabled=enabled,
            accepted=outcome.sdp_committed, reason=outcome.failure_detail)
        return outcome.accepted
    client = confirmed_client_for(registry, call_id)
    if client is not None:
        return await _async_apply_retained_source_video_intent(
            hass, endpoint_id, enabled, session, client, media, authorization)

    media = browser_media_descriptor(registry, call_id, endpoint_id)
    manager, wire_id, _uri = inbound_sip_dialog(require_runtime_data(hass), call_id)
    if not isinstance(media, dict) or manager is None or media.get("invite") is None:
        return False
    previous = media["invite"]
    session_control = session.control
    candidates = tuple(leg for leg in session.legs.values()
        if (leg.sip_call_id or leg.leg_id) == wire_id)
    if len(candidates) != 1 or candidates[0].driver is None:
        return False
    sip_participant = candidates[0]
    driver = sip_participant.driver
    owner = sip_participant.media
    if owner is None or owner.audio is None:
        return False
    audio = owner.audio

    def owns():
        return (registry.get_session(call_id) is session and session.live
            and registry.is_generation_current(call_id, generation)
            and session.control is session_control
            and sip_participant.driver is driver and driver.current()
            and sip_participant.media is owner and owner.audio is audio
            and browser_media_descriptor(registry, call_id, endpoint_id) is media
            and endpoint_id in session.endpoint_claims
            and find_document_participant(session, endpoint_id) is participant
            and participant is not None and participant.state in _ACTIVE_STATES)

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
        from ...core.task_cleanup import async_wait_for_cleanup
        await async_wait_for_cleanup(session.create_task(prepare(), name="voip-inbound-camera-intent"))
        current_store = _ha_softphone_store(hass, endpoint_id)
        if not owns():
            return False
        if prepared is None:
            status, _reason = manager.video_reinvite_result(wire_id)
            _record_intent_result(hass, session, endpoint_id, enabled=enabled, accepted=False, reason=f'sip_{status or 488}')
            return False
        audio_update = PreparedSipHold(driver, audio, prepared.candidate)
        browser_media = require_runtime_data(hass).media
        video_session = browser_media.sessions_for("video").get((call_id, endpoint_id))
        remote_video = sdp.parse_video_sdp(prepared.candidate.remote_sdp)
        negotiated_direction = (sdp.local_direction_for_offer(str(remote_video["direction"]))
            if remote_video is not None else "inactive")
        if video_session is not None and not video_session.removed:
            from ...core.media.video_revision import prepare_video_session_update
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
                from ...drivers.sip.bridge_contract import invite_video_rtp_peer
                from ...drivers.sip.video_media_leg import video_leg
                video_leg(stream).accept(invite_video_rtp_peer(prepared.candidate) if accepted_video else None)
            media["local_video_rtp_port"] = port if accepted_video else 0
            if stream is not None:
                media.update(video_stream=stream, video_leg_id=wire_id,
                    video_rtp_socket=stream.rtp_socket, video_rtcp_socket=stream.rtcp_socket)
            audio_update.finish()

            def publish_observation():
                if bool(current_store.get("send_video", False)) == bool(enabled):
                    _record_intent_result(hass, session, endpoint_id, enabled=enabled,
                        accepted=accepted_video,
                        reason='' if accepted_video or not enabled else 'video_rejected')

            audio_update.commit_accepted(prepared.candidate, publish=publish_observation)
            committed = True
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
            await compensate_camera_offer(hass, session=session, participation_id=wire_id, prepared=prepared, owns=owns)
