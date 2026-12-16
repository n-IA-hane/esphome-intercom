# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare or compensate offers on the retained SIP participant and its current media consumer."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from ...core import sdp
from ...drivers.sip import calls as sip_calls
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent
from ..runtime.entry import call_runtime_artifacts as call_registry, require_runtime_data


if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...drivers.sip.sip_endpoint import PreparedEndpointVideoReinvite
    from ...pbx.call.session import CallSession


async def prepare_source_video_update(hass, call_id, *, source_client=None, **options):
    """Offer through the exact current endpoint without resolving an unrelated listener."""
    from ...drivers.sip.bridge_signaling import prepare_retained_video
    from ..sip.signaling import inbound_sip_dialog

    return await prepare_retained_video(source_client,
        lambda: inbound_sip_dialog(require_runtime_data(hass), call_id), **options)


async def compensate_source_media(hass, call_id, prepared, *, owner_guard):
    """Apply the actual full compensating answer through the shared leg update."""
    from ...drivers.sip.media_leg_updates import prepare_accepted_leg_update

    registry = call_registry(hass)
    session_id = registry.resolve_session_id(call_id)
    session = registry.get_session(session_id)
    client = prepared.endpoint if prepared.call_id is None else None
    leg = sip_calls.client_leg_for(registry, client, call_id=session_id)
    if client is not None and leg is None:
        return None
    leg_id = leg.leg_id if leg is not None else prepared.previous.call_id
    owner = registry.get_leg_media(session_id, leg_id)

    baseline = prepared.current_contract()
    if (not owner_guard() or owner is None or owner.audio is None
            or baseline is not prepared.previous and baseline is not prepared.candidate):
        return None
    compensation = await prepared.compensate(baseline)
    if compensation is None:
        return None
    accepted = compensation.candidate
    stream = owner.video
    consumer = stream.attachment.owner if stream is not None and stream.attachment is not None else None
    update = None

    def validate():
        if (not owner_guard() or prepared.current_contract() is not compensation.previous
                or client is not None and sip_calls.client_leg_for(registry, client, call_id=session_id) is not leg
                or registry.get_leg_media(session_id, leg_id) is not owner):
            raise RuntimeError("The compensating media owner changed before publication")

    try:
        update = await prepare_accepted_leg_update(registry, session_id,
            compensation.previous, accepted, validate_owner=validate,
            before_commit=compensation.commit)
        await update.commit()
        # Worker preparation has already applied the complete video generation.
        # Refresh only its public descriptor and audio control projection here.
        if consumer is not None and getattr(consumer, "media_stream", None) is stream:
            from ...drivers.ws.browser_media_descriptor import browser_media_descriptor
            from ...core.media.application_source import ApplicationCallSource
            from ...drivers.sip.application_source import application_source_from_dialog
            from ...drivers.ws.media_session_updates import commit_audio_session_update
            endpoint_id = consumer.endpoint_id
            runtime = require_runtime_data(hass)
            descriptor = browser_media_descriptor(registry, session_id, endpoint_id)
            source = descriptor.get("invite") if isinstance(descriptor, dict) else None
            direction = (getattr(accepted, "local_video_direction", None)
                or (sdp.local_direction_for_remote(accepted.video_format.direction)
                    if accepted.video_format is not None else "inactive"))
            if isinstance(descriptor, dict) and descriptor.get("video_stream") is stream:
                descriptor["invite"] = (application_source_from_dialog(accepted,
                    call_id=source.call_id, caller=source.caller, target=source.target,
                    trunk_id=source.trunk_id, max_forwards=source.max_forwards,
                    outbound_trunk_id=source.outbound_trunk_id, allow_video=True)
                    if isinstance(source, ApplicationCallSource) and prepared.call_id is None else accepted)
                descriptor["video_direction"] = direction
                descriptor["local_video_rtp_port"] = stream.local_port if accepted.video_format is not None else 0
            audio_session = runtime.media.sessions_for("audio").get((session_id, endpoint_id))
            if audio_session is not None and audio_session.audio_leg is owner.audio:
                event = getattr(accepted, "recv_dtmf_format", None)
                commit_audio_session_update(audio_session, accepted,
                    dtmf_payload_type=event.payload_type if event is not None else None,
                    dtmf_events=event.events if event is not None else frozenset())
        if update.commit_accepted is not None:
            update.commit_accepted(accepted)
        return accepted
    except BaseException:
        try:
            if update is not None:
                await update.rollback()
        finally:
            if (session is not None and owner_guard()
                    and (prepared.current_contract() is compensation.previous or prepared.current_contract() is compensation.candidate)):
                registry.request_termination(session_id,
                    TerminationIntent(TerminalReason.MEDIA_ERROR, detail='video_handoff_restore_failed'), generation=session.generation)
        raise


async def compensate_camera_offer(
    hass: HomeAssistant, *, session: CallSession, participation_id: str,
    prepared: PreparedEndpointVideoReinvite, owns: Callable[[], bool],
) -> None:
    """Restore the actual accepted AV answer, without touching a successor."""
    from ...core.task_cleanup import async_wait_for_cleanup

    restored = await async_wait_for_cleanup(session.create_cleanup_task(
        compensate_source_media(hass, participation_id, prepared, owner_guard=owns),
        name="voip-camera-intent-compensation"))
    if (restored is None and owns()
            and (prepared.is_current(prepared.previous) or prepared.is_current(prepared.candidate))):
        registry = call_registry(hass)
        if registry.get_session(session.call_id) is session:
            registry.request_termination(session.call_id, TerminationIntent(TerminalReason.MEDIA_ERROR, detail='video_intent_restore_failed'),
                generation=session.generation)
