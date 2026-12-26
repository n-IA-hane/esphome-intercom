# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Video contract and receive state owned by the permanent media leg.

A hold is a packet consumer on the existing RTP/RTCP pair. It has no second
peer, no new reservation, and does not change the signaling contract.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
import secrets
from typing import TYPE_CHECKING

from ...core import rtp, sdp
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from ...core.sip_stun import is_stun_message
from ...core.video_rtcp import RtcpError, build_receiver_compound, parse_compound

if TYPE_CHECKING:
    from ...pbx.bridge.media_leg import MediaAttachment, PreparedMediaAttachment
    from .media_stream import MediaStream
    from ...core.media.rtp_peer import VideoRtpPeer


def _wire_contract(peer: VideoRtpPeer):
    fmt = peer.recv_format
    return (peer.advertised_host, peer.advertised_port,
            peer.advertised_rtcp_host, peer.advertised_rtcp_port,
            peer.signaling_host, sdp.video_format_signature(fmt),
            tuple(sdp.video_format_signature(item) for item in peer.recv_formats[1:]))


@dataclass(frozen=True, slots=True)
class VideoPeerActivation:
    """A speculative peer publication paired with its exact consumer swap."""

    leg: VideoMediaLeg
    previous: VideoRtpPeer | None
    revision: int
    media_generation: int

    def restore(self, prepared: PreparedMediaAttachment) -> bool:
        """Restore the predecessor only immediately after this swap was undone."""
        stream = self.leg.stream
        if (
            stream is not prepared.stream
            or stream.closed
            or stream.attachment is not prepared.previous
            or stream.connection_generation != prepared.attachment.generation + 1
            or stream.media_generation != self.media_generation
            or self.leg.peer_revision != self.revision
        ):
            return False
        self.leg.accept(self.previous)
        return True


class VideoMediaLeg:
    """Accepted peer and RTP identity survive replacement of a consumer."""

    def __init__(self, stream: MediaStream) -> None:
        self.stream = stream
        self.peer: VideoRtpPeer | None = None
        self.receive_observation: Callable[[VideoRtpPeer], None] | None = None
        self._accepted_contract = None
        self.peer_revision = 0
        self.startup: VideoStartup | None = None
        self.receiver_ssrc = secrets.randbelow(0xFFFFFFFF) + 1
        self.fir_sequence = 0

    def retained_peer(self, peer: VideoRtpPeer) -> VideoRtpPeer:
        """Prepare a peer without publishing an uncommitted SDP change."""
        previous = self.peer
        if previous is None or _wire_contract(previous) != _wire_contract(peer):
            return peer
        self.capture_receive()
        candidate = replace(peer, host=previous.host, port=previous.port,
            rtcp_host=previous.rtcp_host, rtcp_port=previous.rtcp_port,
            rx_ssrc=previous.rx_ssrc, rtcp_source_port=previous.rtcp_source_port,
            receive_state=previous.receive_state)
        for name in ("jpeg_geometry", "jpeg_timestamp", "jpeg_frame_contract",
                     "jpeg_frame_blocked", "jpeg_resize_key", "jpeg_resize_required",
                     "jpeg_parser", "jpeg_ssrc", "jpeg_raw_bootstrap"):
            setattr(candidate, name, getattr(previous, name))
        return candidate

    def capture_receive(self) -> None:
        """Merge the active consumer's learned RTP source before retaining a peer."""
        if self.peer is not None and self.receive_observation is not None:
            self.receive_observation(self.peer)

    def accept(self, peer: VideoRtpPeer | None) -> None:
        contract = self._contract(peer) if peer is not None else None
        if self._accepted_contract != contract:
            self.stream.media_generation += 1
        self._accepted_contract = contract
        self.peer = peer
        self.peer_revision += 1

    def activate_peer(self, peer: VideoRtpPeer | None) -> VideoPeerActivation:
        """Capture rollback authority for one reversible consumer activation."""
        previous = self.peer
        self.accept(peer)
        return VideoPeerActivation(
            self, previous, self.peer_revision, self.stream.media_generation
        )

    @staticmethod
    def _contract(peer):
        return (_wire_contract(peer), sdp.video_format_signature(peer.send_format),
                tuple(sdp.video_format_signature(item) for item in peer.send_formats[1:]),
                sdp.video_format_signature(peer.recv_format), peer.send_format.direction,
                peer.recv_format.direction, peer.connection_held)


def video_leg(stream: MediaStream, peer: VideoRtpPeer | None = None) -> VideoMediaLeg:
    leg = stream.state.get("video_leg")
    if leg is None:
        leg = stream.state["video_leg"] = VideoMediaLeg(stream)
    if peer is not None and leg.peer is None:
        leg.accept(peer)
    return leg


class VideoStartup:
    """Defer first RTP admission until a new retained stream joins its bridge.

    A sender may transmit immediately on answering a re-INVITE. The accepted
    leg briefly has a hold consumer while the second side is prepared. Only
    that first hold can stage packets, and only its exact successor can play
    them. Ordinary parking and hold never collect or replay media.
    """

    def __init__(self) -> None:
        self.leg: VideoMediaLeg | None = None
        self.first_hold: MediaAttachment | None = None
        self.media_generation = 0
        self.packets: list[tuple[bytes, tuple[str, int]]] = []
        self.size = 0

    def bind(self, stream: MediaStream) -> None:
        if stream.connection_generation or stream.attachment is not None:
            return
        self.leg = video_leg(stream)
        self.leg.startup = self

    def stage(self, hold: VideoHoldConnection, data: bytes, addr: tuple[str, int]) -> bool:
        if (hold.leg is not self.leg or not hold.current
                or hold.stream.connection_generation != 1
                or hold.peer.recv_format.encoding != "H264"
                or not sdp.remote_can_send(hold.peer.video_format)):
            return False
        if self.first_hold is None:
            self.first_hold = hold.attachment
            self.media_generation = hold.stream.media_generation
        if self.first_hold is not hold.attachment or self.media_generation != hold.stream.media_generation:
            return False
        # Keep the first parameter sets instead of evicting them on overflow.
        if len(self.packets) >= 64 or self.size + len(data) > 256 * 1024:
            hold.dropped += 1
            return True
        self.packets.append((data, addr))
        self.size += len(data)
        return True

    def finish(self, relay: object | None = None) -> None:
        leg, self.leg = self.leg, None
        if leg is None or leg.startup is not self:
            return
        leg.startup = None
        stream = leg.stream
        attachment = stream.attachment
        first, self.first_hold = self.first_hold, None
        if (relay is not None and first is not None and attachment is not None and attachment.current
                and attachment.owner is relay and stream.media_generation == self.media_generation
                and stream.connection_generation == first.generation + 1):
            # The relay performs ordinary host, PT, SSRC and sequence admission
            # once, after both output attachments have become current.
            for data, addr in self.packets:
                if not attachment.current:
                    break
                stream.receive(data, addr)
        self.packets.clear()


class VideoHoldConnection:
    """Consume and report video on one live leg while it has no destination."""

    def __init__(self, stream: MediaStream, peer: VideoRtpPeer | None = None) -> None:
        self.stream = stream
        self.leg = video_leg(stream)
        accepted = peer or self.leg.peer
        if accepted is None:
            raise ValueError("Video hold requires an accepted peer contract")
        self.peer = self.leg.retained_peer(accepted)
        self.attachment = None
        self.previous = None
        self._reports = None
        self._prepared = None
        self._activation = None
        self._stopped = False
        self.received = self.rtcp_received = self.dropped = 0
        self.highest_sequence = self.peer.receive_state.highest or 0

    @property
    def current(self) -> bool:
        return bool(self.attachment is not None and self.attachment.current)

    @property
    def local_port(self) -> int:
        return self.stream.local_port

    @property
    def prepared_attachments(self):
        return (self._prepared,) if self._prepared is not None else ()

    async def prepare(self):
        if self._stopped:
            raise RuntimeError("The video hold has ended")
        if self._prepared is None:
            self._prepared = self.stream.prepare_consumer(self, self._rtp, self._rtcp)
        # The permanent stream already supervises and shields its own start.
        await self.stream.start()
        self.validate()
        return self

    def validate(self) -> None:
        if self._stopped or self._prepared is None:
            raise RuntimeError("The video hold is not prepared")
        self._prepared.validate()

    def activate(self) -> None:
        attachment = self._prepared.committed if self._prepared is not None else None
        if self._stopped or attachment is None or not attachment.current:
            raise RuntimeError("The video hold was not committed")
        self.previous = self._prepared.previous
        self.attachment = attachment
        accepted = self.peer if self.peer.port > 0 else None
        self._activation = self.leg.activate_peer(accepted)
        if self._reports is None:
            self.stream.add_resource(f"video_hold:{id(self)}", self, self.stop)
            self._reports = create_deferred_task(self._report_loop(), name="voip-video-hold-rtcp")

    def rollback_activation(self) -> bool:
        """Restore this candidate's peer after its exact common-token rollback."""
        if self._activation is None or self._prepared is None:
            return False
        if not self._activation.restore(self._prepared):
            return False
        self._activation = None
        if self._reports is not None:
            self._reports.cancel()
        return True

    def commit(self) -> None:
        self.validate()
        self._prepared.commit()
        self.activate()

    async def start(self) -> None:
        if not self.current:
            await self.prepare()
            self.commit()

    def restore(self) -> bool:
        """Resume the previous consumer only while this hold still owns it."""
        return bool(self.attachment is not None
                    and self.attachment.restore_previous(self.previous))

    def prepare_media_update(self, peer):
        """Prepare a real accepted re-offer without replacing the hold consumer."""
        return PreparedVideoHoldUpdate(self, peer)

    async def stop(self) -> None:
        self._stopped = True
        self.stream.resources.pop(f"video_hold:{id(self)}", None)
        if self.attachment is not None:
            self.attachment.detach()
        task = self._reports
        if task is not None:
            task.cancel()
            await async_wait_for_cleanup(asyncio.gather(task, return_exceptions=True))

    def _rtp(self, data: bytes, addr) -> None:
        if is_stun_message(data):
            return
        try:
            if not self.peer.accepts_rtp_source_host(str(addr[0])):
                raise ValueError("Unexpected held video source")
            packet = rtp.parse_packet(data)
            if packet.payload_type != self.peer.recv_format.payload_type:
                raise ValueError("Unexpected held video payload")
            if self.leg.startup is not None and self.leg.startup.stage(self, data, addr):
                return
            if not self.peer.receive_state.admit(packet):
                raise ValueError("Duplicate held video packet")
            self.peer.rx_ssrc = packet.ssrc
            self.peer.host, self.peer.port = str(addr[0]), int(addr[1])
            self.highest_sequence = self.peer.receive_state.highest or packet.sequence
            self.received += 1
        except (ValueError, RuntimeError):
            self.dropped += 1

    def _rtcp(self, data: bytes, addr) -> None:
        if is_stun_message(data):
            return
        try:
            if not self.peer.accepts_rtcp_source_host(str(addr[0])):
                raise ValueError("Unexpected held RTCP source")
            parse_compound(data)
            port = int(addr[1])
            if self.peer.rtcp_source_port is not None and port != self.peer.rtcp_source_port:
                raise ValueError("Unexpected held RTCP source port")
            self.peer.rtcp_source_port = port
            self.peer.rtcp_host, self.peer.rtcp_port = str(addr[0]), port
            self.rtcp_received += 1
        except (RtcpError, ValueError):
            self.dropped += 1

    async def _report_loop(self) -> None:
        while self.current:
            await asyncio.sleep(5)
            if not self.current or self.peer.connection_held or self.peer.rx_ssrc is None:
                continue
            packet = build_receiver_compound(self.leg.receiver_ssrc, self.peer.rx_ssrc,
                highest_sequence=self.highest_sequence)
            try:
                self.stream.send_rtcp(packet, (self.peer.rtcp_host, self.peer.rtcp_port))
            except (OSError, RuntimeError, ValueError):
                self.dropped += 1


class PreparedVideoHoldUpdate:
    """Publish the full negotiated peer on the existing held stream."""

    def __init__(self, hold, peer):
        self.hold = hold
        self.previous = hold.peer
        self.candidate = hold.leg.retained_peer(peer)
        self.attachment = hold.attachment
        self.generation = hold.stream.media_generation
        self.committed = False

    def validate(self):
        self.hold.stream.validate_binding()
        if (self.committed or not self.hold.current
                or self.hold.attachment is not self.attachment
                or self.hold.peer is not self.previous
                or self.hold.stream.media_generation != self.generation):
            raise RuntimeError("The held video contract changed during preparation")

    def commit(self):
        self.validate()
        self.hold.peer = self.candidate
        self.hold.highest_sequence = self.candidate.receive_state.highest or 0
        self.hold.leg.accept(self.candidate if self.candidate.port > 0 else None)
        self.committed = True

    def rollback(self):
        if not self.committed:
            return
        if (not self.hold.current or self.hold.attachment is not self.attachment
                or self.hold.peer is not self.candidate):
            raise RuntimeError("A newer video owner prevents contract rollback")
        self.hold.peer = self.previous
        self.hold.highest_sequence = self.previous.receive_state.highest or 0
        self.hold.leg.accept(self.previous if self.previous.port > 0 else None)
        self.committed = False
