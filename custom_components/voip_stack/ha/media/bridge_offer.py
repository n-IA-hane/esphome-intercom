# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Renegotiate a SIP bridge attachment against its committed opposite receiver."""

from __future__ import annotations

import logging

from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult, PreparedMediaUpdate
from ...core.sdp import (
    remote_can_receive,
    remote_can_send,
)
from ...drivers.sip.bridge_contract import (
    bridge_media_answer,
    retained_receiver_answer,
)
from ...drivers.sip.hold import PreparedSipHold
from ...drivers.sip.bridge_contract import negotiated_video_rtp_peer
from ...drivers.sip.sip_client_types import SipDialog
from ...drivers.sip.sip_rtp_bridge import discard_peer_reconfiguration
from ...drivers.sip.sip_server_state import SipInvite
from .bridge_video_offer import prepare_bridge_video_change, relay_side
from .sip_offer import SipMediaOffer


_LOGGER = logging.getLogger(__name__)


async def prepare_bridge_offer[Contract: (SipInvite, SipDialog)](
    offer: SipMediaOffer[Contract], relay, *, validate_owner=None,
    opposite_video_send_format=None, opposite_video_receive_format=None,
) -> MediaUpdateResult[Contract]:
    """Negotiate one established bridge side, coordinating the peer only when video requires it."""
    hass = offer.hass
    registry = offer.registry
    session = offer.session
    call_id = session.call_id
    local_ip = offer.local_ip
    previous = offer.previous
    updated = offer.updated
    participant = offer.participant
    call_generation = session.generation
    side = relay_side(registry, call_id, updated.call_id, relay)
    opposite = "left" if side == "right" else "right"
    if side is None:
        return MediaUpdateRefusal.MISSING_ATTACHMENT
    right_peer = getattr(relay, opposite)
    video_relay = getattr(relay, "video_relay", None)
    video_direction = "inactive"
    alternatives = ()
    local_video_port = 0
    video_presence_changed = (previous.video_format is None) != (
        updated.video_format is None
    )
    video_direction_changed = bool(
        previous.video_format is not None
        and updated.video_format is not None
        and (
            previous.video_format.direction != updated.video_format.direction
            or previous.remote_video_connection_held
            != updated.remote_video_connection_held
        )
    )
    video_relay_missing = updated.video_format is not None and video_relay is None
    stage_direction = video_direction_changed and not video_presence_changed and not video_relay_missing
    needs_peer_direction = False
    if updated.video_format is not None and video_relay is not None:
        peer = getattr(video_relay, opposite)
        needs_peer_direction = (
            remote_can_send(updated.video_format) and not updated.remote_video_connection_held
            and not remote_can_receive(peer.video_format, connection_held=peer.connection_held)
            or remote_can_receive(updated.video_format, connection_held=updated.remote_video_connection_held)
            and not remote_can_send(peer.video_format)
            or video_direction_changed and video_relay.transcoding
                and (updated.video_format.direction == "inactive" or updated.remote_video_connection_held)
        )
    if video_presence_changed or video_relay_missing or needs_peer_direction:
        return await prepare_bridge_video_change(
            hass,
            local_ip,
            previous,
            updated,
            relay, validate_owner=validate_owner,
            opposite_video_send_format=opposite_video_send_format,
            opposite_video_receive_format=opposite_video_receive_format,
        )
    if updated.video_format is not None:
        if video_relay is None:
            _LOGGER.warning(
                "SIP video update has no active relay call_id=%s",
                call_id,
            )
            return MediaUpdateRefusal.MISSING_ATTACHMENT
        from ...drivers.sip.bridge_contract import prefer_direct_video

        updated = prefer_direct_video(updated, getattr(video_relay, opposite))
        planned_directions = None
        if stage_direction:
            try:
                proposed = negotiated_video_rtp_peer(updated)
                planned_directions = video_relay.transcode_directions_for(
                    proposed if side == "left" else video_relay.left,
                    proposed if side == "right" else video_relay.right)
            except (TypeError, ValueError):
                return MediaUpdateRefusal.UNSUPPORTED_FORMAT
            if planned_directions and not video_relay.transcoding_configured:
                return MediaUpdateRefusal.UNAVAILABLE_TRANSPORT
        source_transcodes = video_relay.transcodes_from(side)
        selection = retained_receiver_answer(previous, updated, getattr(video_relay, opposite),
            source_transcodes=side in planned_directions if planned_directions is not None else source_transcodes,
            destination_transcodes=(opposite in planned_directions if planned_directions is not None
                                    else video_relay.transcodes_from(opposite)),
            passthrough=not source_transcodes)
        if selection.refusal:
            _LOGGER.warning(
                "SIP video relay update rejected call_id=%s old_direction=%s new_direction=%s reason=%s",
                call_id, previous.video_format.direction if previous.video_format is not None else "none",
                updated.video_format.direction, selection.refusal,
            )
            return MediaUpdateRefusal.UNSUPPORTED_FORMAT
        updated, video_direction = selection.contract, selection.direction
        alternatives = selection.alternatives
        local_video_port = int(getattr(video_relay, f"{side}_port"))
    answer = bridge_media_answer(updated, right_peer, local_ip=local_ip,
        opposite_on_hold=relay.waiting.holding(getattr(relay, f"{opposite}_media")),
        audio_port=int(getattr(relay, f"{side}_port")), video_port=local_video_port,
        video_format=updated.answer_video_format, video_direction=video_direction, alternatives=alternatives)
    updated = answer.contract
    audio_leg = getattr(relay, f"{side}_media")
    previous_audio_contract = audio_leg.contract
    previous_video_left = video_relay.left if video_relay is not None else None
    previous_video_right = video_relay.right if video_relay is not None else None
    next_video_peer = (negotiated_video_rtp_peer(updated)
        if video_relay is not None and updated.video_format is not None else None)
    next_video_left = next_video_peer if side == "left" else previous_video_left
    next_video_right = next_video_peer if side == "right" else previous_video_right
    commit_audio = None
    commit_video_generation = rollback_video_generation = None

    def _require_relay_current():
        if validate_owner is not None and validate_owner() is False:
            raise RuntimeError("The source media ownership changed")
        if (not registry.is_generation_current(call_id, call_generation)
                or registry.resource_for(call_id, "relay") is not relay
                or getattr(relay, f"{side}_media") is not audio_leg
                or audio_leg.contract is not previous_audio_contract
                or relay.video_relay is not video_relay
                or video_relay is not None and (
                    video_relay.left is not previous_video_left
                    or video_relay.right is not previous_video_right)):
            raise RuntimeError("SIP relay media owner changed before commit")

    def validate():
        _require_relay_current()
        commit_audio.validate()
        if commit_video_generation is not None:
            commit_video_generation.validate()

    def publish_audio():
        validate()
        commit_audio.commit(notify=False)

    try:
        commit_audio = PreparedSipHold(participant.driver, audio_leg, updated)
        if next_video_peer is not None:
            from ...drivers.sip.video_generation import prepare_owned_video_generation
            undos = []
            try:
                for peer_side, peer in (("left", next_video_left), ("right", next_video_right)):
                    _, undo = video_relay.stage_peer_reconfiguration(peer_side, peer)
                    undos.append(undo)
                commit_video_generation, rollback_video_generation = await prepare_owned_video_generation(
                    registry, session, video_relay, left=next_video_left, right=next_video_right,
                    before_commit=publish_audio, after_commit=commit_audio.finish)
            except BaseException:
                for undo in reversed(undos):
                    undo()
                raise
    except BaseException as error:
        discard_peer_reconfiguration(commit_audio)
        if isinstance(error, (TypeError, ValueError, RuntimeError)):
            return MediaUpdateRefusal.PREPARATION_FAILED
        raise

    async def _commit_relay_update() -> None:
        async with relay.media_reconfiguration_guard():
            validate()
            if commit_video_generation is not None:
                await commit_video_generation()
            else:
                publish_audio()
                commit_audio.finish()

    async def _rollback_relay_update() -> None:
        commit_audio.discard()
        if rollback_video_generation is not None:
            await rollback_video_generation()
        # An applied audio revision belongs to a SIP answer already sent to
        # the peer. The signaling owner retires the exact failed dialog; this
        # rollback releases staging and cannot reinstate an older contract.

    return PreparedMediaUpdate(
        answer_description=answer.description, contract=updated,
        commit=_commit_relay_update, rollback=_rollback_relay_update, validate=validate,
        commit_accepted=commit_audio.commit_accepted)
