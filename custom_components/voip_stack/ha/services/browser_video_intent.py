# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Apply browser camera intent to the currently owned call generation."""

from __future__ import annotations

from ..media.source_offer import compensate_camera_offer
from ...drivers.ws.frame_ports import document_audio_port


from ...drivers.ws.participants import find_document_participant, live_browser_sessions


from ...drivers.sip import calls as sip_calls
from ...drivers.sip.dialog_observations import confirmed_client_for
from ...drivers.sip.hold import PreparedSipHold

from ...pbx.bridge.video import HasConnectionVideoUpgrade


import logging
import inspect
from dataclasses import dataclass

from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized

from ...pbx.call.claims import EndpointClaimReceipt
from ...pbx.call.control import CallControl
from ...pbx.call.facts import CallDocumentControllerGrant
from ...pbx.call.session import CallLeg
from ..configuration.config import transport_config
from ..configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from ...core import sdp
from ...core.trace import call_progress
from ...core.sdp import DEFAULT_VIDEO_FORMATS, browser_video_send_supported
from ..runtime.entry import call_runtime_artifacts as call_registry
from ..media.sip_bridge import acquire_leg_video
from ...drivers.ws.media_session_updates import commit_audio_session_update, commit_video_session_update as commit_video_session_update
from ..runtime.entry import call_projection, require_runtime_data
from ..web.authorization import media_controller_status
from ..sip.signaling import inbound_sip_dialog
from ...drivers.ws.browser_media_descriptor import browser_media_descriptor, record_browser_media_observation
from ...drivers.ws.camera import DocumentCameraRelation
from ...drivers.sip.video_renegotiation import (
    prepare_client_video_reinvite as _prepare_client_reinvite,
    prepare_endpoint_video_reinvite as _prepare_endpoint_reinvite,
)


_LOGGER = logging.getLogger(__name__)
_ACTIVE_STATES = frozenset({"in_call"})


@dataclass(frozen=True, slots=True)
class DocumentIntentTarget:
    """Keep the original account admission, document and controller through awaits."""

    claim: EndpointClaimReceipt
    participant: CallLeg
    control: CallControl
    document_id: str
    grant: CallDocumentControllerGrant | None
    user_id: str

    def current(self) -> bool:
        session, leg = self.claim.session, self.participant
        if (not self.claim.current or session.control is not self.control
                or session.controllers.document_grant_for(leg.leg_id) is not self.grant
                or leg.media_client_id != self.document_id or leg.state not in _ACTIVE_STATES):
            return False
        try:
            if find_document_participant(session, self.claim.endpoint_id) is not leg:
                return False
        except RuntimeError:
            return False
        return (not self.user_id or self.grant is not None
            or media_controller_status(session.state_runtime, session.call_id,
                self.claim.endpoint_id, self.user_id) == "self")


def select_document_intent_target(
    hass: HomeAssistant, endpoint_id: str, *, call_id: str = "", expected_generation: int | None = None,
    media_client_id: str = "", context: Context | None = None,
) -> DocumentIntentTarget | None:
    """Resolve one established document and validate its account and controller."""
    registry = call_projection(hass)
    if not call_id and media_client_id:
        if expected_generation is not None:
            raise ServiceValidationError("Select a call ID with the document's call generation")
        return None
    if call_id:
        session = registry.control_session(call_id) if registry is not None else None
    else:
        sessions = live_browser_sessions(registry, endpoint_id) if registry is not None else ()
        if len(sessions) > 1:
            raise ServiceValidationError("Choose one current call for this phone")
        session = next(iter(sessions), None)
    if (session is None or not session.live or endpoint_id not in session.endpoint_claims
            or expected_generation is not None and expected_generation != session.generation):
        if call_id or expected_generation is not None:
            raise ServiceValidationError("The selected call has ended or changed generation")
        return None
    try:
        participant = find_document_participant(session, endpoint_id)
    except RuntimeError as err:
        raise ServiceValidationError("This account has multiple active browser participants") from err
    if participant is None or participant.state not in _ACTIVE_STATES:
        if call_id:
            raise ServiceValidationError("The selected call has no established browser participant")
        return None
    if media_client_id and participant.media_client_id != media_client_id:
        raise ServiceValidationError("This browser does not own the selected call")
    descriptor = browser_media_descriptor(registry, session.call_id, endpoint_id,
        document_id=participant.media_client_id)
    if descriptor is not None and descriptor.get("document_scoped"):
        # A paging output owns a receive-only document, never an account camera.
        return None
    grant = session.controllers.document_grant_for(participant.leg_id)
    user_id = str(getattr(context, "user_id", "") or "")
    if grant is not None:
        if grant.leg is not participant or grant.document_id != participant.media_client_id:
            raise ServiceValidationError("The browser assigned to this call has changed")
        if user_id and grant.user_id != user_id:
            raise Unauthorized(context=context, user_id=user_id)
    elif user_id and media_controller_status(registry, session.call_id, endpoint_id, user_id) != "self":
        raise Unauthorized(context=context, user_id=user_id)
    claim = registry.endpoint_claim_receipt(session.call_id, endpoint_id)
    if claim is None:
        raise ServiceValidationError("The phone no longer owns the selected call")
    return DocumentIntentTarget(claim, participant, session.control, participant.media_client_id, grant, user_id)


select_camera_intent_target = select_document_intent_target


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
    sip_status: int | None = None,
) -> None:
    recorded = record_browser_media_observation(call_registry(hass), session, endpoint_id,
        method="LOCAL_VIDEO_INTENT", video_requested=enabled,
        failure_detail=reason, accepted=accepted)
    if not recorded or not reason:
        return
    action = "Enable camera" if enabled else "Disable camera"
    # The legacy UI maps a missing status to 488. Only log an observed code.
    if sip_status is None and reason.startswith("sip_") and len(reason) == 7 and reason[4:].isdecimal():
        sip_status = int(reason[4:])
    if sip_status and 300 <= sip_status < 700:
        call_progress(_LOGGER, session.generation, "%s | Video re-INVITE refused (SIP %s)", action, sip_status)
        return
    detail = {
        "video_rejected": "Peer accepted audio but declined video",
        "video_disabled": "Video sending disabled by configuration",
    }.get(reason, "Video could not be activated")
    call_progress(_LOGGER, session.generation, "%s | %s", action, detail)


async def async_apply_send_video_intent(
    hass: HomeAssistant,
    endpoint_id: str,
    enabled: bool,
    *,
    target: DocumentIntentTarget | None = None,
) -> bool:
    """Apply camera intent without creating a parallel call lifecycle."""

    if target is None:
        target = select_camera_intent_target(hass, endpoint_id)
    if target is None or target.claim.endpoint_id != endpoint_id or not target.current():
        return False
    registry = call_registry(hass)
    session, participant = target.claim.session, target.participant
    call_id = session.call_id
    if registry.get_session(call_id, generation=session.generation) is not session:
        return False
    from ..media.media_camera_authorization import request_camera_send
    authorization = request_camera_send(hass, session, endpoint_id, enabled, owns_target=target.current)
    connection = registry.resource_for(call_id, "relay")
    if document_audio_port(participant) is not None and isinstance(connection, HasConnectionVideoUpgrade):
        # OFF has already revoked capture. Wait outside the intention lock,
        # then revalidate this Call and connection before applying the choice.
        await connection.video_upgrade.wait()
    async with session.video_intent_lock:
        if not target.current() or registry.resource_for(call_id, "relay") is not connection:
            return False
        if enabled and any(getattr(leg.driver, "local_hold", None) is not None for leg in session.legs.values()):
            raise ServiceValidationError("Resume the conversation before starting the camera")
        return await _async_apply_send_video_intent(hass, target, enabled, authorization.admitted())


async def _async_apply_retained_source_video_intent(hass, target, enabled, client, media, authorization):
    """Publish the complete accepted contract on the existing SIP media leg."""
    from ...core.media.application_source import ApplicationCallSource
    from ...drivers.sip.application_source import application_source_from_dialog
    from ...core.task_cleanup import async_wait_for_cleanup
    from ...drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite

    registry = call_registry(hass)
    session, endpoint_id = target.claim.session, target.claim.endpoint_id
    call_id = session.call_id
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
        return (target.current()
            and browser_media_descriptor(registry, call_id, endpoint_id) is media
            and (not isinstance(media, dict) or media.get("endpoint_id") == endpoint_id)
            and (sip_calls.sip_client_for(registry, call_id) is client or sip_calls.source_sip_client_for(registry, call_id) is client)
            and sip_calls.client_leg_for(registry, client, call_id=call_id) is client_leg
            and client_leg.driver is driver and driver.current()
            and client_leg.media is owner and owner.audio is audio)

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
            status = int(getattr(client, "last_sip_status_code", 0))
            _record_intent_result(hass, session, endpoint_id, enabled=enabled, accepted=False,
                reason=f"sip_{status or 488}", sip_status=status)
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
                if target.current() and authorization.current:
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
    target: DocumentIntentTarget,
    enabled: bool,
    authorization,
) -> bool:
    """Prepare and publish one camera choice while its call owner is locked."""

    session, endpoint_id = target.claim.session, target.claim.endpoint_id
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
    media = browser_media_descriptor(registry, call_id, endpoint_id)
    native: DocumentCameraRelation | None = media.get("native_video") if isinstance(media, dict) else None
    if native is not None:
        def native_current() -> bool:
            return (
                native.current
                and target.current()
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
            hass, target, enabled, client, media, authorization)

    media = browser_media_descriptor(registry, call_id, endpoint_id)
    manager, wire_id, _uri = inbound_sip_dialog(require_runtime_data(hass), call_id)
    if not isinstance(media, dict) or manager is None or media.get("invite") is None:
        return False
    previous = media["invite"]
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
        return (target.current()
            and sip_participant.driver is driver and driver.current()
            and sip_participant.media is owner and owner.audio is audio
            and browser_media_descriptor(registry, call_id, endpoint_id) is media)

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
        if not owns():
            return False
        if prepared is None:
            status, _reason = manager.video_reinvite_result(wire_id)
            _record_intent_result(hass, session, endpoint_id, enabled=enabled, accepted=False,
                reason=f'sip_{status or 488}', sip_status=status)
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
                if target.current() and authorization.current:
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
