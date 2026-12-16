# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Renegotiation of the permanent media reserved by an already answered caller."""

from __future__ import annotations

import logging

from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult, PreparedMediaUpdate
from ...core.sdp import build_answer_directional, constrained_video_direction
from ...core.media.media_offer_answer import validate_direct_video_reoffer
from ...drivers.sip.sip_listener import SipInvite
from .sip_offer import SipMediaOffer


_LOGGER = logging.getLogger(__name__)


async def prepare_preanswered_offer(
    offer: SipMediaOffer[SipInvite], preanswered,
) -> MediaUpdateResult[SipInvite]:
    """Stage a renegotiation on the reservations retained before destination selection."""
    hass = offer.hass
    registry = offer.registry
    session = offer.session
    call_id = session.call_id
    local_ip = offer.local_ip
    previous = offer.previous
    updated = offer.updated
    wire_call_id = updated.call_id
    # The trunk dialog is already established while DTMF and the
    # bounded automation decision select its destination.  It still
    # owns real RTP/video reservations even though no browser or relay
    # has won yet, so in-dialog offers must update this pending media
    # contract instead of being rejected as ownerless.
    call_generation = session.generation
    preparation_control = session.control
    previous_video = previous.video_format
    updated_video = updated.video_format
    video_offer = validate_direct_video_reoffer(
        previous_video,
        previous.recv_video_format,
        updated_video,
        updated.recv_video_format,
    )
    if not video_offer.accepted:
        return MediaUpdateRefusal.UNSUPPORTED_FORMAT
    local_rtp_port = int(preanswered.get("local_rtp_port") or 0)
    if not local_rtp_port:
        return MediaUpdateRefusal.UNAVAILABLE_TRANSPORT
    from .sip_bridge import acquire_leg_audio
    try:
        audio_leg = acquire_leg_audio(hass, previous, local_rtp_port,
            call_id=call_id, leg_id=wire_call_id,
            reservation=preanswered.get("rtp_reservation"),
            sender=preanswered.get("audio_rtp_source"))
    except (RuntimeError, ValueError):
        return MediaUpdateRefusal.UNAVAILABLE_TRANSPORT
    local_rtp_port = audio_leg.local_port
    local_video_rtp_port = int(
        preanswered.get("local_video_rtp_port") or 0
    )
    from .sip_bridge import acquire_leg_video
    staged_video_stream = None
    existing_video_stream = None
    if local_video_rtp_port:
        existing_video_stream = acquire_leg_video(hass, call_id, wire_call_id)
    if updated_video is not None and not local_video_rtp_port:
        try:
            staged_video_stream = acquire_leg_video(hass, call_id, wire_call_id)
            local_video_rtp_port = staged_video_stream.local_port
        except (OSError, RuntimeError) as err:
            _LOGGER.warning(
                "SIP pre-answer video re-INVITE could not allocate RTP "
                "call_id=%s: %s",
                call_id,
                err,
            )
            return MediaUpdateRefusal.UNAVAILABLE_TRANSPORT
    video_direction = (
        constrained_video_direction(
            updated_video.direction,
            allow_send=not updated.remote_video_connection_held,
        )
        if updated_video is not None and local_video_rtp_port
        else "inactive"
    )
    answer = build_answer_directional(
        local_ip,
        local_ip,
        local_rtp_port,
        updated.send_format,
        updated.recv_format,
        recv_formats=updated.recv_formats, send_formats=updated.send_formats,
        audio_rtcp=updated.audio_rtcp_min_interval > 0, remote_sdp=updated.remote_sdp,
        dtmf_direction=updated.dtmf_direction, audio_direction=updated.local_audio_direction,
        video_port=local_video_rtp_port,
        video_format=updated.answer_video_format,
        video_direction=video_direction,
    )

    prepared_owner = registry.get_leg_media(call_id, wire_call_id)
    prepared_video_stream = (staged_video_stream or existing_video_stream
        or (prepared_owner.video if prepared_owner is not None else None))
    accepted_update = None
    committed = False

    def _validate_preanswered_owner():
        if not registry.is_generation_current(call_id, call_generation):
            raise RuntimeError(
                "SIP pre-answer media update belongs to a terminated call"
            )
        current = registry.resource_for(call_id, "preanswered")
        if (current is not preanswered or session.control is not preparation_control
                or registry.resource_for(call_id, "relay") is not None
                or registry.resource_for(call_id, "softphone_media") is not None):
            raise RuntimeError("SIP pre-answer media owner changed")
        if (registry.get_leg_media(call_id, wire_call_id) is not prepared_owner
                or prepared_owner is None or prepared_owner.audio is not audio_leg
                or prepared_owner.video is not prepared_video_stream):
            raise RuntimeError("SIP pre-answer media leg changed")
        audio_leg.stream.validate_binding(require_bound=True)
        if prepared_video_stream is not None:
            prepared_video_stream.validate_binding(require_bound=True)

    async def _rollback_preanswered_update() -> None:
        if accepted_update is not None:
            await accepted_update.rollback()
        if staged_video_stream is not None and not committed:
            from ...drivers.sip.streams import discard_provisional_video
            await discard_provisional_video(registry, call_id, wire_call_id, prepared_owner,
                staged_video_stream, release_empty_owner=True)

    from ...drivers.sip.media_leg_updates import prepare_accepted_leg_update
    try:
        accepted_update = await prepare_accepted_leg_update(registry, call_id,
            previous, updated, validate_owner=_validate_preanswered_owner)
    except (RuntimeError, ValueError, OSError):
        await _rollback_preanswered_update()
        return MediaUpdateRefusal.PREPARATION_FAILED
    except BaseException:
        await _rollback_preanswered_update()
        raise

    async def _commit_preanswered_update() -> None:
        nonlocal committed
        await accepted_update.commit()
        committed = True

    def _publish_preanswered_update(actual: SipInvite) -> None:
        from ...core.sip_dialog import AcceptedMediaSuperseded
        from ...core.transactions import on_rollback
        from ...pbx.call.session import SessionHandoff

        try:
            _validate_preanswered_owner()
        except RuntimeError as error:
            raise AcceptedMediaSuperseded(str(error)) from error
        with SessionHandoff(registry, session):
            accepted_update.commit_accepted(actual)
            registry.set_pending_invite(call_id, actual)
            # The descriptor keeps its identity across this Call generation.
            # Restore it with the receipt if an enclosing publication fails.
            original = preanswered.copy()
            def restore() -> None:
                preanswered.clear()
                preanswered.update(original)
            on_rollback(restore)
            preanswered.update(audio_leg=audio_leg, local_rtp_port=audio_leg.local_port,
                video_direction=video_direction, invite=actual)
            if prepared_video_stream is not None:
                preanswered.update(video_stream=prepared_video_stream,
                    video_rtp_socket=prepared_video_stream.rtp_socket,
                    video_rtcp_socket=prepared_video_stream.rtcp_socket,
                    local_video_rtp_port=prepared_video_stream.local_port)

    return PreparedMediaUpdate(
        answer_description=answer, contract=updated,
        commit=_commit_preanswered_update,
        rollback=_rollback_preanswered_update,
        validate=accepted_update.validate,
        commit_accepted=_publish_preanswered_update,
    )
