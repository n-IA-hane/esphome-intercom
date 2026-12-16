# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP re-offers on the frame and transport resources of one admitted document."""

from __future__ import annotations

import logging

from ...drivers.ws.browser_media_descriptor import record_browser_media_observation
from ...core.media import negotiator as media_negotiator
from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult, PreparedMediaUpdate
from ...core.sdp import build_answer_directional, constrained_video_direction
from ...drivers.sip.hold import PreparedSipHold
from ...core.media.media_offer_answer import validate_direct_video_reoffer
from ...core.utilities.media_reservation import release_video_media_reservation as _release_video_media_reservation
from ...drivers.ws.media_session_updates import commit_audio_session_update
from ..runtime.entry import require_runtime_data
from ...drivers.sip.bridge_contract import invite_video_rtp_peer
from ...drivers.sip.sip_server_state import SipInvite
from .sip_offer import SipMediaOffer


_LOGGER = logging.getLogger(__name__)


async def prepare_document_offer(
    offer: SipMediaOffer[SipInvite], media,
) -> MediaUpdateResult[SipInvite]:
    """Apply only the media negotiated for this exact document/SIP participation."""
    hass = offer.hass
    registry = offer.registry
    session = offer.session
    call_id = session.call_id
    local_ip = offer.local_ip
    previous = offer.previous
    updated = offer.updated
    participant = offer.participant
    method = offer.method
    call_generation = session.generation
    media_endpoint_id = str(
        media.get("endpoint_id")
        or (
            (session.metadata if session is not None else {}).get(
                "endpoint_id"
            )
        )
    ).strip()
    if not media_endpoint_id:
        return MediaUpdateRefusal.UNKNOWN_PARTICIPATION
    local_rtp_port = int(media.get("local_rtp_port") or 0)
    if not local_rtp_port:
        return MediaUpdateRefusal.UNAVAILABLE_TRANSPORT
    browser_media = require_runtime_data(hass).media
    audio_session = browser_media.sessions_for("audio").get((call_id, media_endpoint_id))
    previous_video = previous.video_format
    updated_video = updated.video_format
    video_session = browser_media.sessions_for("video").get((call_id, media_endpoint_id))
    from .sip_bridge import acquire_leg_video
    new_video_stream = None
    if media.get("local_video_rtp_port"):
        media["video_stream"] = acquire_leg_video(hass, call_id, call_id)
    video_offer = validate_direct_video_reoffer(
        previous_video,
        previous.recv_video_format,
        updated_video,
        updated.recv_video_format,
    )
    if not video_offer.accepted:
        # A direction change can activate a media path which had no
        # live codec contract in the previous offer.  A common SIP
        # camera flow starts with ``recvonly`` and later sends a
        # sendrecv re-INVITE when the user enables their camera.  Do
        # not compare the previously *inactive* receive candidate
        # with the newly active receive format: RFC 3264 permits that
        # path to be negotiated by the new offer.
        previous_remote_direction = (
            str(previous_video.direction) if previous_video else "none"
        )
        updated_remote_direction = (
            str(updated_video.direction) if updated_video else "none"
        )
        _LOGGER.debug(
            "SIP video re-INVITE rejected call_id=%s reason=%s "
            "old_direction=%s new_direction=%s old_tx=%s new_tx=%s "
            "old_rx=%s new_rx=%s",
            call_id,
            video_offer.reason,
            previous_remote_direction,
            updated_remote_direction,
            previous_video.wire_token() if previous_video else "none",
            updated_video.wire_token() if updated_video else "none",
            previous.recv_video_format.wire_token()
            if previous.recv_video_format is not None
            else "none",
            updated.recv_video_format.wire_token()
            if updated.recv_video_format is not None
            else "none",
        )
        return MediaUpdateRefusal.UNSUPPORTED_FORMAT
    local_video_rtp_port = int(media.get("local_video_rtp_port") or 0)
    if (
        previous_video is None
        and updated_video is not None
        and not local_video_rtp_port
    ):
        try:
            new_video_stream = acquire_leg_video(hass, call_id, call_id)
            local_video_rtp_port = new_video_stream.local_port
        except (OSError, RuntimeError) as err:
            _LOGGER.warning(
                "SIP video re-INVITE could not allocate RTP call_id=%s: %s",
                call_id,
                err,
            )
            return MediaUpdateRefusal.UNAVAILABLE_TRANSPORT
    # Per-call camera consent is immutable across hold/resume.  The
    # current negotiated direction may temporarily be recvonly and
    # must not erase the user's original authorization to send when
    # the peer resumes with sendrecv/recvonly.
    allow_video_send = bool(media.get("camera_send_authorized", False))
    video_direction = (
        constrained_video_direction(
            updated_video.direction,
            allow_send=(
                allow_video_send and not updated.remote_video_connection_held
            ),
        )
        if updated_video is not None and local_video_rtp_port
        else "inactive"
    )

    def _release_staged_video() -> None:
        # Only the leg's terminal cleanup releases this stable allocation.
        pass

    try:
        answer = build_answer_directional(
            local_ip,
            local_ip,
            local_rtp_port,
            updated.send_format,
            updated.recv_format,
            recv_formats=updated.recv_formats, send_formats=updated.send_formats,
            audio_rtcp=updated.audio_rtcp_min_interval > 0, remote_sdp=updated.remote_sdp, dtmf_direction=getattr(updated, "dtmf_direction", None),
            video_port=local_video_rtp_port,
            video_format=updated.answer_video_format,
            video_direction=video_direction,
        )
    except Exception:
        _release_staged_video()
        raise

    from .sip_bridge import acquire_leg_audio
    audio_leg = media.get("audio_leg") or acquire_leg_audio(hass, previous, local_rtp_port,
        call_id=call_id, reservation=media.get("rtp_reservation"))
    media["audio_leg"] = audio_leg
    try:
        audio_update = PreparedSipHold(participant.driver, audio_leg, updated)
    except (ValueError, RuntimeError):
        _release_staged_video()
        return MediaUpdateRefusal.PREPARATION_FAILED
    video_update = None
    try:
        if video_session is not None and not video_session.removed:
            from ...core.media.video_revision import prepare_video_session_update
            video_update = await prepare_video_session_update(video_session, updated,
                local_direction=video_direction)
    except BaseException:
        audio_update.discard()
        _release_staged_video()
        raise

    def _validate_softphone_update():
        if not registry.is_generation_current(call_id, call_generation):
            raise RuntimeError(
                "SIP softphone media update belongs to a terminated call"
            )
        if registry.resource_for(call_id, "softphone_media") is not media:
            raise RuntimeError("The browser media connection changed during offer preparation")
        audio_update.validate()
        if video_update is not None:
            video_update.validate()

    async def _commit_softphone_update() -> None:
        _validate_softphone_update()
        audio_update.commit(notify=False)
        if new_video_stream is not None:
            media["local_video_rtp_port"] = local_video_rtp_port
            media["video_stream"] = new_video_stream
            media["video_rtp_socket"] = new_video_stream.rtp_socket
            media["video_rtcp_socket"] = new_video_stream.rtcp_socket
        media["invite"] = updated
        media["video_direction"] = video_direction
        if audio_session is not None:
            dtmf_direction = media_negotiator.negotiate_dtmf(updated.remote_sdp)
            dtmf_format = dtmf_direction.recv if dtmf_direction is not None else None
            commit_audio_session_update(
                audio_session,
                updated,
                dtmf_payload_type=(
                    dtmf_format.payload_type if dtmf_format is not None else None
                ),
                dtmf_events=(
                    dtmf_format.events if dtmf_format is not None else frozenset()
                ),
            )
        if video_update is not None:
            registry.clear_video_parameter_sets(call_id)
            video_update.commit()
        else:
            media_owner = registry.get_leg_media(call_id, previous.call_id)
            if media_owner is not None and media_owner.video is not None:
                from ...drivers.sip.video_media_leg import video_leg
                video_leg(media_owner.video).accept(invite_video_rtp_peer(updated)
                    if updated_video is not None else None)
        audio_update.finish()
        if updated_video is None:
            _release_video_media_reservation(media)
            media["local_video_rtp_port"] = 0
        media["video_failure_reason"] = ""
        if video_update is not None:
            await video_update.finalize()

    def _commit_accepted_softphone_update(actual):
        from ...core.sip_dialog import AcceptedMediaSuperseded

        if (registry.get_session(call_id, generation=call_generation) is not session
                or registry.resource_for(call_id, "softphone_media") is not media
                or media.get("invite") is not actual):
            raise AcceptedMediaSuperseded("The accepted browser media owner changed")

        def publish():
            record_browser_media_observation(registry, session, media_endpoint_id,
                method=method, video_requested=actual.video_format is not None, accepted=True)
        audio_update.commit_accepted(actual, publish=publish)

    async def _rollback_softphone_update() -> None:
        if video_update is not None:
            await video_update.rollback()
        audio_update.discard()
        _release_staged_video()

    return PreparedMediaUpdate(
        answer_description=answer, contract=updated,
        commit=audio_update.guarded(_commit_softphone_update),
        rollback=_rollback_softphone_update,
        commit_accepted=_commit_accepted_softphone_update,
        validate=_validate_softphone_update,
    )
