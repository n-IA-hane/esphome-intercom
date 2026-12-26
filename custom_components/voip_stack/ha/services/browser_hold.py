# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Pause an established document conversation without releasing its account."""

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...core.task_cleanup import async_wait_for_cleanup
from ...drivers.sip.local_hold import prepare_hold_offer
from ...drivers.sip.media_leg_updates import prepare_accepted_leg_update
from ...drivers.ws.camera import camera_send_authorized
from ...drivers.ws.frame_ports import document_audio_port, document_video_port
from ...drivers.ws.hold import DocumentHold, hold_participants, commit_document_hold
from ...drivers.ws.browser_media_descriptor import browser_media_descriptor, record_browser_media_observation
from ...drivers.ws.media_session_updates import commit_audio_session_update
from ..media.source_offer import compensate_camera_offer
from ..runtime.entry import require_runtime_data
from ..sip.signaling import inbound_sip_dialog
from .browser_commands import async_resolve_browser_call_command
from .browser_video_intent import select_document_intent_target


async def async_set_hold(call: ServiceCall) -> None:
    """Authenticate the account, then retain the exact document and generation."""
    if not call.data["device_id"].strip():
        raise ServiceValidationError("Choose a SIP account")
    if call.data.get("media_client_id") and not str(call.data.get("call_id") or "").strip():
        raise ServiceValidationError("Select the browser's call ID")
    command = await async_resolve_browser_call_command(call.hass, call)
    target = select_document_intent_target(call.hass, command.endpoint_id, call_id=command.call_id,
        expected_generation=call.data.get("expected_generation"),
        media_client_id=call.data.get("media_client_id", ""), context=call.context)
    if target is None:
        raise ServiceValidationError("Choose an established browser conversation")
    session = target.claim.session
    from ...pbx.bridge.video import HasConnectionVideoUpgrade
    connection = command.registry.resource_for(session.call_id, "relay")
    if isinstance(connection, HasConnectionVideoUpgrade):
        await connection.video_upgrade.wait()
    async with session.video_intent_lock:
        pair = hold_participants(session, command.endpoint_id)
        if (not target.current() or pair is None or pair[0] is not target.participant
                or command.registry.resource_for(session.call_id, "relay") is not connection):
            raise ServiceValidationError("This conversation is no longer available")
        leg, peer = pair
        enabled = call.service == "hold"
        if enabled == (leg.driver.local_hold is not None):
            return
        if enabled and peer.accepted_media is not None and peer.accepted_media.remotely_held:
            raise ServiceValidationError("The other participant has put this call on hold")
        try:
            await async_wait_for_cleanup(session.create_task(
                _change_hold(call.hass, target, peer, enabled), name="voip-document-hold"))
        except (RuntimeError, ValueError) as error:
            raise ServiceValidationError(str(error)) from error


async def _change_hold(hass, target, peer, enabled):
    session, leg = target.claim.session, target.participant
    runtime = require_runtime_data(hass)
    registry = runtime.sip
    endpoint_id = target.claim.endpoint_id
    audio, video = document_audio_port(leg), document_video_port(leg)
    previous = leg.driver.local_hold
    audio_direction = audio.direction if audio else "inactive"
    video_direction = video.direction if video else "inactive"
    prepared = update = None
    directions = None
    committed = False

    def current():
        pair = hold_participants(session, endpoint_id)
        return (target.current() and pair is not None and pair[0] is leg and pair[1] is peer
                and document_audio_port(leg) is audio and document_video_port(leg) is video)

    try:
        if document_audio_port(peer) is None:
            server = inbound_sip_dialog(runtime, session.call_id)[0] if peer.dialog is None else None
            prepared, directions = await prepare_hold_offer(peer, server, previous.peer_directions if previous else None)
            candidate = prepared.candidate
            update = await prepare_accepted_leg_update(registry, session.call_id,
                prepared.previous, candidate, validate_owner=current, before_commit=prepared.commit)
            await update.commit()
            update.commit_accepted(candidate)
            descriptor = browser_media_descriptor(registry, session.call_id, endpoint_id)
            if descriptor is not None and descriptor.get("invite") is prepared.previous:
                descriptor["invite"] = candidate
            worker = runtime.media.sessions_for("audio").get((session.call_id, endpoint_id))
            if worker is not None and getattr(worker, "audio_leg", None) is peer.media.audio:
                event = candidate.recv_dtmf_format
                commit_audio_session_update(worker, candidate,
                    dtmf_payload_type=event.payload_type if event else None,
                    dtmf_events=event.events if event else frozenset())
        if not current():
            raise RuntimeError("The conversation changed while applying hold")
        descriptor = browser_media_descriptor(registry, session.call_id, endpoint_id)
        camera_allowed = camera_send_authorized(session, endpoint_id,
            (descriptor or {}).get("camera_send_authorized", False), owner=descriptor)
        commit_document_hold(leg, DocumentHold(audio_direction, video_direction, directions) if enabled else None,
            camera_allowed=camera_allowed)
        committed = True
        record_browser_media_observation(registry, session, endpoint_id,
            method="LOCAL_HOLD" if enabled else "LOCAL_RESUME", accepted=True)
    finally:
        if not committed:
            if update is not None:
                await update.rollback()
            if prepared is not None:
                await compensate_camera_offer(hass, session=session, participation_id=peer.leg_id,
                    prepared=prepared, owns=current)
