# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Publish and compensate one generation of an owned SIP video relay."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent
from .sip_video_relay import VideoTranscodeRestoreError


@dataclass(frozen=True, slots=True)
class VideoGenerationCommit:
    apply: Callable[[], Awaitable[None]]
    validate: Callable[[], None]

    def __call__(self) -> Awaitable[None]:
        return self.apply()


async def prepare_owned_video_generation(registry, session, video, *, left, right, compensate_committed=False,
                                         source_capability=None, owner_guard=None, before_commit=None, after_commit=None):
    """A lost converter rollback is fatal only to its still-current SIP owner."""
    owner = registry.resource_for(session.call_id, "relay")
    generation = session.generation
    prepared_left, prepared_right = video.left, video.right
    prepared_stages = dict(video._staged_peers)
    prepared_streams = tuple((stream, stream.attachment, stream.connection_generation, stream.media_generation)
        for stream in (video.left_stream, video.right_stream))
    previous_left, previous_right = (video.left, video.right) if compensate_committed else (None, None)

    def owns_video():
        if owner_guard is not None and not owner_guard():
            return False
        if source_capability is not None:
            return source_capability.owns_video_handoff(video)
        return (registry.is_generation_current(session.call_id, generation)
            and registry.resource_for(session.call_id, "relay") is owner
            and getattr(owner, "video_relay", None) is video)

    def owns_candidate():
        return owns_video() and video.left is left and video.right is right

    def terminate_restore_failure():
        if owns_video():
            registry.request_termination(session.call_id,
                TerminationIntent(TerminalReason.MEDIA_ERROR, detail='video_converter_restore_failed'), generation=generation)

    async def apply(operation):
        try:
            return await operation
        except VideoTranscodeRestoreError:
            terminate_restore_failure()
            raise

    commit, rollback = await apply(video.async_prepare_peer_generation(
        left=left, right=right, before_commit=before_commit, after_commit=after_commit))

    committed = False

    def validate_owned():
        for stream, _attachment, _connection_generation, _media_generation in prepared_streams:
            stream.validate_binding()
        if (not owns_video() or video._stop_requested
                or video.left is not prepared_left or video.right is not prepared_right
                or any(video._staged_peers.get(side) is not stage
                    for side, stage in prepared_stages.items())
                or any(stream.closed or stream.quiesced or stream.attachment is not attachment
                    or stream.connection_generation != connection_generation
                    or stream.media_generation != media_generation
                    for stream, attachment, connection_generation, media_generation in prepared_streams)):
            raise RuntimeError("The prepared video media owner changed before publication")

    async def commit_owned():
        nonlocal committed
        try:
            validate_owned()
            await apply(commit())
        finally:
            committed = bool(compensate_committed and video.left is left and video.right is right)

    async def rollback_owned():
        nonlocal committed
        await apply(rollback())
        if not committed or not owns_candidate() or video._staged_peers:
            return
        committed = False
        undos, stages = [], {}
        restore_rollback = None
        try:
            for side, peer in (("left", previous_left), ("right", previous_right)):
                _, undo = video.stage_peer_reconfiguration(side, peer)
                undos.append(undo)
                stages[side] = video._staged_peers[side]
            restore_commit, restore_rollback = await video.async_prepare_peer_generation(
                left=previous_left, right=previous_right)
            if not owns_candidate() or any(video._staged_peers.get(side) is not stage
                    for side, stage in stages.items()):
                await restore_rollback()
                return
            await restore_commit()
        except BaseException as error:
            if restore_rollback is not None:
                await restore_rollback()
            if (not isinstance(error, asyncio.CancelledError) and owns_candidate()
                    and all(stages.get(side) is stage for side, stage in video._staged_peers.items())):
                terminate_restore_failure()
                raise VideoTranscodeRestoreError("Previous video generation could not be restored") from error
            raise
        finally:
            for undo in reversed(undos):
                undo()

    return VideoGenerationCommit(commit_owned, validate_owned), rollback_owned


@contextmanager
def stage_video_peer_pair(video, left, right):
    """Withdraw exactly the revisions staged here if preparation or installation fails."""
    undos = []
    try:
        for side, peer in (("left", left), ("right", right)):
            _, undo = video.stage_peer_reconfiguration(side, peer)
            undos.append(undo)
        yield
    except BaseException:
        for undo in reversed(undos):
            undo()
        raise
