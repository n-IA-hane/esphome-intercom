# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Install an accepted compensating SDP answer on the captured SIP and media owners."""

from __future__ import annotations

from .bridge_contract import optional_video_peer
from .bridge_video_binding import VideoBridgeBinding
from .hold import PreparedSipHold, commit_sip_hold_updates
from .video_generation import prepare_owned_video_generation, stage_video_peer_pair
from .video_media_leg import video_leg


async def restore_video_bridge(binding: VideoBridgeBinding, compensation, *, previous, updated, source_update,
                               previous_video, previous_holds, staged_video):
    """Apply the actual compensation answer to its unchanged participant."""
    restored = compensation.candidate
    async with binding.relay.media_reconfiguration_guard():
        if not binding.owns() or not compensation.is_current(compensation.previous):
            return
        if binding.validate_source is not None and binding.validate_source() is False:
            return
        # Only the opposite peer has answered the compensating offer. A
        # physical source proposal may still precede its final SIP answer.
        # Restore its basis only while that exact description owns the wire.
        source_contract = previous
        undo_source = None
        if source_update is not None and source_update.applied and binding.source_audio.contract is source_update.contract:
            if source_update.operation.receipt is None and binding.source_driver.owns_signaling_contract(previous):
                undo_source = PreparedSipHold(binding.source_driver, binding.source_audio, previous)
            else:
                source_contract = updated
        try:
            right_update = PreparedSipHold(binding.destination_driver, binding.destination_audio, restored)
        except BaseException:
            if undo_source is not None:
                undo_source.discard()
            raise

        def publish():
            if not binding.owns():
                raise RuntimeError("The bridge changed before publishing SIP compensation")
            compensation.validate()
            right_update.validate()
            if undo_source is not None:
                undo_source.validate()
                if not binding.source_driver.owns_signaling_contract(previous):
                    raise RuntimeError("The source accepted another description before rollback")
            if not compensation.commit():
                raise RuntimeError("The compensating SIP dialog changed")
            if undo_source is not None:
                undo_source.commit(notify=False)
            right_update.commit(notify=False)
            binding.relay.video_relay = previous_video
            binding.relay.video_holds = previous_holds
        def finish_audio():
            if undo_source is not None:
                undo_source.finish()
            right_update.finish()
        undo_generation = None
        try:
            if previous_video is not None:
                source_peer = optional_video_peer(source_contract)
                destination_peer = optional_video_peer(restored)
                if source_peer is None or destination_peer is None:
                    raise RuntimeError("The restored peer did not accept the previous video route")
                left_peer, right_peer = ((source_peer, destination_peer) if binding.source_side == "left" else (destination_peer, source_peer))
                with stage_video_peer_pair(previous_video, left_peer, right_peer):
                    publish_generation, undo_generation = await prepare_owned_video_generation(
                        binding.registry, binding.session, previous_video, left=left_peer, right=right_peer,
                        before_commit=publish, after_commit=finish_audio)
                    await publish_generation()
            else:
                publish()
                if staged_video is not None:
                    video_leg(getattr(staged_video, f"{binding.source_side}_stream")).accept(
                        optional_video_peer(source_contract))
                    video_leg(getattr(staged_video, f"{binding.destination_side}_stream")).accept(
                        optional_video_peer(restored))
                finish_audio()
            accept = [(right_update, restored)]
            if undo_source is not None:
                accept.insert(0, (undo_source, previous))
            commit_sip_hold_updates(tuple(accept))
        except BaseException:
            if undo_generation is not None:
                await undo_generation()
            raise
        finally:
            if undo_source is not None:
                undo_source.discard()
            right_update.discard()
