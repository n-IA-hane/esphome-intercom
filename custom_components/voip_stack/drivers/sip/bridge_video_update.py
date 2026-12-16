# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare, install and settle a two-dialog SIP video change on its retained streams."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
from typing import TYPE_CHECKING

from ...core.media.update import MediaUpdateRefusal, MediaUpdateResult, PreparedMediaUpdate
from ...core.sdp import RtpVideoFormat
from ...core.task_cleanup import run_cleanup
from ...pbx.bridge.media_leg import MediaConnection
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent
from . import calls as sip_calls
from .bridge_contract import BridgeVideoProposal, answer_video_reinvite, configure_answered_video_relay, negotiated_video_rtp_peer
from .bridge_signaling import exchange_bridge_video_offer
from .video_renegotiation import discover_bridge_video_endpoints
from .bridge_video_binding import VideoBridgeBinding
from .bridge_video_recovery import restore_video_bridge
from .hold import PreparedSipHold, commit_sip_hold_updates
from .sip_client_types import SipDialog
from .sip_server_state import SipInvite
from .video_generation import VideoGenerationCommit, prepare_owned_video_generation, stage_video_peer_pair
from .video_media_leg import video_leg

if TYPE_CHECKING:
    from ...core.media.rtp_peer import RtpPeer, VideoRtpPeer
    from .sip_endpoint import PreparedEndpointVideoReinvite
    from .sip_video_relay import SipVideoRtpRelay
    from .video_media_leg import VideoHoldConnection


_LOGGER = logging.getLogger(__name__)


class BridgeVideoUpdate[Contract: (SipInvite, SipDialog)]:
    """Keep the original dialogs, media receipts and optional new relay until the wire settles."""

    def __init__(self, binding: VideoBridgeBinding, previous: Contract, updated: Contract):
        self.binding = binding
        self.previous: Contract = previous
        self.updated: Contract = updated
        self.relay = binding.relay
        self.original_video: SipVideoRtpRelay | None = binding.relay.video_relay
        self.previous_holds: tuple[VideoHoldConnection, ...] = binding.relay.video_holds
        self.new_video: SipVideoRtpRelay | None = None
        self.peer_accepted = False
        self.peer_offer: PreparedEndpointVideoReinvite
        self.peer_answer: SipDialog | SipInvite
        self.previous_source_peer: RtpPeer
        self.previous_destination_peer: RtpPeer
        self.previous_video_left: VideoRtpPeer | None
        self.previous_video_right: VideoRtpPeer | None
        self.peer_previous = binding.previous_dialog
        self.source_update: PreparedSipHold
        self.peer_update: PreparedSipHold
        self.audio_revisions: list[PreparedSipHold] = []
        self.video_connection: MediaConnection | None = None
        self.install_codecs: VideoGenerationCommit | None = None
        self.restore_codecs: Callable[[], Awaitable[None]] | None = None
        self.committed = False
        self.rolled_back = False
        self.finalized = False
        self.proposal = BridgeVideoProposal.capture(updated, self.original_video)

    def opposite_offer(self, send: RtpVideoFormat | None, receive: RtpVideoFormat | None):
        binding = self.binding
        if self.proposal.adding:
            if not binding.video_enabled:
                return MediaUpdateRefusal.UNSUPPORTED_FORMAT
            host = (self.peer_previous.remote_host if isinstance(self.peer_previous, SipDialog)
                    else self.peer_previous.source_host)
            try:
                self.new_video = binding.reserve_video(host)
            except (OSError, RuntimeError, ValueError) as error:
                _LOGGER.warning("SIP bridge video reservation failed call_id=%s: %s", self.updated.call_id, error)
                return MediaUpdateRefusal.UNAVAILABLE_TRANSPORT
        video = self.new_video if self.new_video is not None else self.original_video
        port = getattr(video, f"{binding.destination_side}_port") if video is not None and not self.proposal.removing else 0
        offer = self.proposal.opposite(self.peer_previous, port=port,
            fallback=tuple(getattr(binding.destination_client, "video_formats", ())),
            send=send, receive=receive, transcode=binding.transcoding_enabled)
        return offer or MediaUpdateRefusal.UNSUPPORTED_FORMAT

    async def prepare(self, local_ip: str, *, opposite_send: RtpVideoFormat | None,
                      opposite_receive: RtpVideoFormat | None) -> MediaUpdateResult[Contract]:
        binding = self.binding
        transferred = False
        try:
            offer = self.opposite_offer(opposite_send, opposite_receive)
            if isinstance(offer, MediaUpdateRefusal):
                return offer
            peer_offer = await exchange_bridge_video_offer(binding, offer, self.new_video)
            if peer_offer is None:
                return MediaUpdateRefusal.PEER_REFUSED
            peer_offer.validate()
            self.peer_offer = peer_offer
            self.peer_accepted = True
            self.peer_answer = self.peer_offer.candidate
            self.peer_previous = self.peer_offer.previous
            added_answer = None
            if self.new_video is not None:
                added_answer = configure_answered_video_relay(self.updated, self.peer_answer, self.new_video,
                    codecs=binding.codecs, enable_transcoding=binding.transcoding_enabled, source_side=binding.source_side)
                if added_answer is None:
                    return MediaUpdateRefusal.UNSUPPORTED_FORMAT
            video = self.new_video if self.proposal.adding else self.original_video if self.proposal.retaining else None
            port = getattr(video, f"{binding.source_side}_port") if video is not None else 0
            answer = answer_video_reinvite(self.previous, self.updated, self.peer_answer,
                local_ip=local_ip, source_audio=binding.source_audio, video_port=port,
                retained_video=self.original_video, source_side=binding.source_side,
                destination_side=binding.destination_side, added_answer=added_answer)
            if isinstance(answer, MediaUpdateRefusal):
                return answer
            self.updated = answer.contract
            endpoints = await self.prepare_new_video() if self.new_video is not None else None
            self.previous_source_peer = getattr(self.relay, binding.source_side)
            self.previous_destination_peer = getattr(self.relay, binding.destination_side)
            self.source_update = PreparedSipHold(binding.source_driver, binding.source_audio, self.updated)
            self.audio_revisions.append(self.source_update)
            self.peer_update = PreparedSipHold(binding.destination_driver, binding.destination_audio, self.peer_answer)
            self.audio_revisions.append(self.peer_update)
            self.previous_video_left = self.original_video.left if self.original_video is not None and self.proposal.retaining else None
            self.previous_video_right = self.original_video.right if self.original_video is not None and self.proposal.retaining else None
            await self.prepare_video_attachment()
            result = PreparedMediaUpdate(answer_description=answer.description, contract=self.updated, endpoints=endpoints,
                commit=self.commit, rollback=self.rollback, finalize=self.finalize, validate=self.validate,
                commit_accepted=self.commit_accepted)
            transferred = True
            return result
        except (OSError, RuntimeError, TypeError, ValueError) as error:
            _LOGGER.warning("SIP bridge video preparation failed call_id=%s: %s", self.updated.call_id, error)
            return MediaUpdateRefusal.PREPARATION_FAILED
        finally:
            if not transferred:
                await self.release_preparation()

    async def prepare_new_video(self):
        assert self.new_video is not None
        answer_media_endpoints = None
        source_stream = getattr(self.new_video, f"{self.binding.source_side}_stream")
        setattr(self.new_video, self.binding.source_side,
            video_leg(source_stream).retained_peer(negotiated_video_rtp_peer(self.updated)))
        source_client = sip_calls.sip_client_for(self.binding.registry, self.updated.call_id)
        if source_client is not None and source_client.media_endpoints:
            answer_media_endpoints = await discover_bridge_video_endpoints(
                source_client, self.new_video.pending_media_sockets(self.binding.source_side), timeout=3)
        await self.new_video.prepare()
        return answer_media_endpoints

    async def prepare_video_attachment(self) -> None:
        if self.new_video is not None:
            self.video_connection = MediaConnection(*self.new_video.prepared_attachments)
        elif self.original_video is not None and self.proposal.removing:
            self.video_connection = MediaConnection(*(stream.prepare_disconnect(self.relay)
                for stream in (self.original_video.left_stream, self.original_video.right_stream)))
        elif self.proposal.retaining:
            source_video, destination_video = negotiated_video_rtp_peer(self.updated), negotiated_video_rtp_peer(self.peer_answer)
            left_video, right_video = ((source_video, destination_video) if self.binding.source_side == "left" else (destination_video, source_video))
            with stage_video_peer_pair(self.original_video, left_video, right_video):
                self.install_codecs, self.restore_codecs = await prepare_owned_video_generation(
                    self.binding.registry, self.binding.session, self.original_video, left=left_video, right=right_video,
                    compensate_committed=True, before_commit=self.commit_contracts, after_commit=self.finish_contracts)

    async def apply_restored_contract(self, compensation):
        await restore_video_bridge(self.binding, compensation, previous=self.previous, updated=self.updated,
            source_update=self.audio_revisions[0] if self.audio_revisions else None, previous_video=self.original_video, previous_holds=self.previous_holds,
            staged_video=self.new_video)

    async def restore_destination(self, *, reject_failed_restore: bool) -> None:
        # A reparented participant or a later offer owns its own wire contract.
        current = self.binding.current_dialog()
        if (not self.binding.owns()
                or current is not self.peer_offer.previous and current is not self.peer_answer):
            return
        restored = await self.peer_offer.compensate(current)
        if restored is not None:
            await self.apply_restored_contract(restored)
            return
        current = self.binding.current_dialog()
        if self.binding.owns() and (current is self.peer_answer or current is self.peer_previous):
            self.binding.registry.request_termination(self.binding.session.call_id,
                TerminationIntent(TerminalReason.MEDIA_ERROR, detail="media_contract_restore_failed"),
                generation=self.binding.generation)
            detail = "SIP destination could not compensate its accepted media contract"
            if reject_failed_restore:
                raise RuntimeError(detail)
            _LOGGER.error("%s call_id=%s", detail, self.binding.session.call_id)

    def retire_abandoned_offer(self) -> None:
        # A reparented permanent participant retains the original SIP dialog.
        # Its former connection cannot send a BYE to that successor.
        if not self.binding.destination_driver.current():
            self.peer_offer.abort()

    def require_current(self) -> None:
        if self.binding.validate_source is not None and self.binding.validate_source() is False:
            raise RuntimeError("The source media ownership changed")
        current = {
            "session generation": self.binding.registry.is_generation_current(self.binding.session.call_id, self.binding.generation),
            "relay": self.binding.registry.resource_for(self.binding.session.call_id, "relay") is self.relay,
            "destination leg": self.binding.session.legs.get(self.binding.destination_leg.leg_id) is self.binding.destination_leg,
            "destination dialog": self.binding.current_dialog() is self.peer_previous,
            "source audio": getattr(self.relay, self.binding.source_side) is self.previous_source_peer,
            "destination audio": getattr(self.relay, self.binding.destination_side) is self.previous_destination_peer,
            "video connection": self.relay.video_relay is self.original_video,
            "video peers": not self.proposal.retaining or (self.original_video is not None and self.original_video.left is self.previous_video_left
                and self.original_video.right is self.previous_video_right),
        }
        if not all(current.values()):
            raise RuntimeError("SIP bridge media owner changed before commit: "
                + ", ".join(name for name, valid in current.items() if not valid))

    def validate(self) -> None:
        self.require_current()
        self.source_update.validate()
        self.peer_update.validate()
        if self.video_connection is not None:
            self.video_connection.validate()
        if self.install_codecs is not None:
            self.install_codecs.validate()
        self.peer_offer.validate()

    def commit_contracts(self) -> None:
        self.validate()
        if not self.peer_offer.commit():
            raise RuntimeError("SIP destination re-INVITE owner changed")
        self.source_update.commit(notify=False)
        self.peer_update.commit(notify=False)
        if self.video_connection is not None:
            self.video_connection.commit(flush=False)
        if self.new_video is not None:
            self.new_video.activate()
            self.relay.attach_video_relay(self.new_video)
            self.relay.video_holds = ()
        elif self.original_video is not None and self.proposal.removing:
            for stream in (self.original_video.left_stream, self.original_video.right_stream):
                video_leg(stream).accept(None)
            self.relay.video_relay = None
        self.committed = True


    def finish_contracts(self) -> None:
        self.source_update.finish()
        self.peer_update.finish()
        if self.video_connection is not None:
            self.video_connection.flush()


    async def commit(self) -> None:
        async with self.relay.media_reconfiguration_guard():
            self.require_current()
            if self.install_codecs is not None:
                await self.install_codecs()
            else:
                self.commit_contracts()
                self.finish_contracts()

    async def finalize(self) -> None:
        if self.finalized or self.rolled_back:
            return
        self.finalized = True
        if self.proposal.removing and self.original_video is not None:
            await self.original_video.stop()
        if self.proposal.adding:
            await asyncio.gather(*(hold.stop() for hold in self.previous_holds))

    async def rollback(self) -> None:
        for revision in self.audio_revisions:
            revision.discard()
        if self.rolled_back or self.finalized:
            return
        self.rolled_back = True
        try:
            if not self.binding.owns():
                self.retire_abandoned_offer()
                return
            if self.committed and (self.binding.current_dialog() is not self.peer_answer
                    or self.binding.source_audio.contract is not self.source_update.contract
                    or self.binding.destination_audio.contract is not self.peer_update.contract):
                # A later accepted dialog owns the live connection. The
                # old transaction may not restore even its exact tokens.
                return
            if self.video_connection is not None:
                self.video_connection.rollback()
            if self.restore_codecs is not None:
                await self.restore_codecs()
            if self.binding.owns():
                await self.restore_destination(reject_failed_restore=True)
            else:
                self.retire_abandoned_offer()
        finally:
            # A superseding update may retain published video. Its relay
            # owner remains responsible for releasing that resource.
            if self.new_video is not None and self.relay.video_relay is not self.new_video:
                await self.new_video.stop()

    def commit_accepted(self, actual: Contract) -> None:
        commit_sip_hold_updates(((self.source_update, actual), (self.peer_update, self.peer_answer)))

    async def release_preparation(self) -> None:
        for revision in self.audio_revisions:
            revision.discard()
        try:
            if self.restore_codecs is not None:
                await self.restore_codecs()
            if self.peer_accepted:
                if self.binding.registry.is_generation_current(self.binding.session.call_id, self.binding.generation):
                    await self.restore_destination(reject_failed_restore=False)
                else:
                    self.retire_abandoned_offer()
        finally:
            if self.new_video is not None:
                await run_cleanup(
                    self.new_video.stop, name=f"voip-video-reinvite-rollback-{self.updated.call_id}",
                )
