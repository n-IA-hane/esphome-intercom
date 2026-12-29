# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Direct or bounded cross-codec RTP/RTCP relay for HA-owned SIP bridges."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
import logging
import secrets
import socket
import struct
from time import monotonic
from typing import Any, Awaitable, Callable

from ...core import rtp
from ...core.h264_timing import encoder_h264_payload
from ...core.task_runtime import create_deferred_task
from ...core.media.rtp_peer import VideoRtpPeer
from ...core.trace import call_progress
from ...core.video_rtp import JpegDepacketizer, parse_jpeg_rtp_header
from ...core.sip_stun import is_stun_message
from ...core.sdp import (
    RtpVideoFormat,
    remote_can_receive,
    remote_can_send,
    video_formats_passthrough_compatible,
)
from ...core.task_cleanup import async_wait_for_cleanup, run_cleanup
from ...pbx.bridge.media_leg import MediaConnection
from .media_stream import MediaStream
from .video_media_leg import video_leg
from ...core.media.video_conversion import jpeg_size_transcode_required, video_transcode_supported
from .relay_codecs import RelayVideoCodecs, RelayVideoWorker
from ...core.video_rtcp import (
    RtcpError,
    build_fir,
    build_pli,
    build_receiver_compound,
    parse_compound,
)


_LOGGER = logging.getLogger(__name__)
_TRANSCODE_STARTUP_MAX_PACKETS = 64
_TRANSCODE_STARTUP_MAX_BYTES = 256 * 1024
_REOFFER_STAGE_MAX_PACKETS = 256
_REOFFER_STAGE_MAX_BYTES = 1024 * 1024


@dataclass(slots=True)
class _StagedVideoPeer:
    peer: VideoRtpPeer
    packets: list[tuple[bytes, tuple[Any, ...]]]
    byte_count: int = 0


@dataclass(slots=True)
class _TranscodeGeneration:
    directions: set[str]
    transcoders: dict[str, RelayVideoWorker]
    transports: dict[tuple[str, bool], asyncio.DatagramTransport]
    sockets: dict[tuple[str, bool], socket.socket | None]
    _cleanup_task: asyncio.Task[None] | None = field(default=None, repr=False, compare=False)


class VideoTranscodeRestoreError(RuntimeError):
    """A failed replacement also lost the previous conversion contract."""


def _receive_mapping(peer: VideoRtpPeer, payload_type: int) -> RtpVideoFormat | None:
    """Resolve the source's local RX number, never its peer-facing TX number."""
    if peer.recv_format.payload_type == payload_type:
        return peer.recv_format
    return next((fmt for fmt in peer.recv_formats
                 if fmt.payload_type == payload_type and remote_can_send(fmt)), None)


def _passthrough_mapping(incoming: RtpVideoFormat, destination: VideoRtpPeer) -> RtpVideoFormat:
    """Choose the first compatible receiver independent of PT and list position."""
    if video_formats_passthrough_compatible(incoming, destination.send_format):
        return destination.send_format
    for fmt in destination.send_formats:
        if (fmt.payload_type != destination.send_format.payload_type
                and remote_can_receive(fmt) and video_formats_passthrough_compatible(incoming, fmt)):
            return fmt
    raise ValueError("directional RTP codec contracts are incompatible")


class _VideoRelayProtocol(asyncio.DatagramProtocol):
    def __init__(
        self, relay: "SipVideoRtpRelay", side: str, *, rtcp: bool = False
    ) -> None:
        self.relay = relay
        self.side = side
        self.rtcp = rtcp

    def datagram_received(self, data: bytes, addr) -> None:
        if self.rtcp:
            self.relay.handle_rtcp(self.side, data, addr)
        else:
            self.relay.handle_rtp(self.side, data, addr)


class _TranscodedOutputProtocol(asyncio.DatagramProtocol):
    def __init__(
        self,
        relay: "SipVideoRtpRelay",
        source_side: str,
        *,
        rtcp: bool = False,
    ) -> None:
        self.relay = relay
        self.source_side = source_side
        self.rtcp = rtcp
        self.transport = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, _addr) -> None:
        if (self.relay._stop_requested or self.transport is None
                or self.relay._transcode.transports.get((self.source_side, self.rtcp)) is not self.transport
                or self.transport.is_closing()):
            return
        if self.rtcp:
            self.relay.handle_transcoded_rtcp(self.source_side, data)
        else:
            self.relay.handle_transcoded_rtp(self.source_side, data)


class SipVideoRtpRelay:
    """Relay direct video or transcode only incompatible directions.

    On a compatible direct path, the payload type is the only RTP header field
    rewritten because it is negotiated independently on each SIP leg. RTP
    extensions, CSRCs, marker, sequence, timestamp and encoded payload remain
    byte-for-byte intact. A configured FFmpeg fallback owns separate loopback
    RTP pairs and never changes the direct direction.
    """

    @classmethod
    def for_pending_peer(cls, source: VideoRtpPeer, host: str, *, source_stream: MediaStream,
                         destination_stream: MediaStream, source_side: str) -> SipVideoRtpRelay:
        """Attach the two reserved streams to the offered and still unanswered SIP video legs."""
        pending = VideoRtpPeer(host=host, port=0, rtcp_host=host, rtcp_port=0, signaling_host=host,
                               video_format=source.video_format, local_video_format=source.video_format)
        if source_side == "left":
            return cls(left=source, right=pending, left_stream=source_stream, right_stream=destination_stream)
        if source_side == "right":
            return cls(left=pending, right=source, left_stream=destination_stream, right_stream=source_stream)
        raise ValueError("Invalid source video side")

    def __init__(
        self,
        *,
        left: VideoRtpPeer,
        right: VideoRtpPeer,
        left_stream: MediaStream,
        right_stream: MediaStream,
        on_media_processing_changed: Callable[[], None] | None = None,
    ) -> None:
        self.left = video_leg(left_stream).retained_peer(left)
        self.right = video_leg(right_stream).retained_peer(right)
        if left_stream is right_stream:
            raise ValueError("A video connection needs two distinct media streams")
        self._streams = {"left": left_stream, "right": right_stream}
        self._attachments = {}
        self._activation = {}
        self._prepared_consumers = {}
        self._connection = None
        self._protocols = {}
        self._transports: dict[tuple[str, bool], asyncio.DatagramTransport] = {}
        self._transcode = _TranscodeGeneration(set(), {}, {}, {})
        self._codecs: RelayVideoCodecs | None = None
        self._transcode_call_id = ""
        self.call_generation = 0
        self._transcode_registered = False
        self._preparation_tasks: set[asyncio.Task[Any]] = set()
        self._provisional_transcodes: dict[int, _TranscodeGeneration] = {}
        self._transcode_startup_rtp: dict[str, list[bytes]] = {
            "left": [],
            "right": [],
        }
        self._transcode_startup_bytes = {"left": 0, "right": 0}
        self._keyframe_requests: dict[str, int | None] = {}
        self._feedback_pt: dict[str, int] = {}
        self._keyframe_attempts: dict[str, tuple[int, int, float]] = {}
        self._transcoded_ssrc: dict[str, int] = {}
        self._staged_peers: dict[str, _StagedVideoPeer] = {}
        self.on_media_processing_changed = on_media_processing_changed
        self._processing_snapshot = None
        # One successful choice per direction. Peers are mutable, formats are frozen.
        self._direct_formats = {}
        self._jpeg_geometry_task: asyncio.Task | None = None
        self._jpeg_pending_directions: set[str] = set()
        self._jpeg_failed_key = None
        self._jpeg_failed_directions: set[str] = set()
        self._lifecycle_lock = asyncio.Lock()
        self._start_task: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._stop_requested = False
        self._nat_timer: asyncio.TimerHandle | None = None
        self.started = False
        self.forwarded = 0
        self.rtcp_forwarded = 0
        self.dropped = 0
        self.drop_connection_hold = 0
        self.left_rx_packets = 0
        self.left_rx_bytes = 0
        self.left_tx_packets = 0
        self.left_tx_bytes = 0
        self.right_rx_packets = 0
        self.right_rx_bytes = 0
        self.right_tx_packets = 0
        self.right_tx_bytes = 0
        self.transcoded_input_packets = 0
        self.transcoded_output_packets = 0
        self.transcoded_rtcp_packets = 0
        self.transcode_rtcp_dropped = 0
        self.transcode_startup_buffered = 0
        self.transcode_startup_dropped = 0
        self.ignored_after_stop = 0
        self.rtp_drop_reasons: dict[str, int] = {}

    def _record_rtp_drop(self, error: BaseException) -> None:
        reason = str(error) or type(error).__name__
        self.rtp_drop_reasons[reason] = self.rtp_drop_reasons.get(reason, 0) + 1

    @property
    def left_stream(self) -> MediaStream:
        return self._streams["left"]

    @property
    def right_stream(self) -> MediaStream:
        return self._streams["right"]

    @property
    def left_port(self) -> int:
        return self._streams["left"].local_port

    @property
    def right_port(self) -> int:
        return self._streams["right"].local_port

    def media_stream(self, side: str) -> MediaStream:
        """Return the leg-owned transport; stopping this connection cannot close it."""
        return self._streams[side]

    def _accept_leg_contracts(self) -> None:
        video_leg(self._streams["left"]).accept(self.left)
        video_leg(self._streams["right"]).accept(self.right)

    def _output(self, side: str, *, control: bool = False):
        """A retired consumer cannot send through a successor's live socket."""
        attachment = self._streams[side].attachment
        if attachment is None or attachment.owner is not self or not attachment.current:
            return None
        return self._transports.get((side, control))

    def pending_media_sockets(self, side: str) -> dict:
        """Borrow pre-bound descriptors for discovery before media starts."""
        if self.started or self._start_task is not None or self._stop_requested:
            raise RuntimeError("Media discovery must precede relay startup")
        stream = self._streams[side]
        return {"video": stream.rtp_socket, "video_rtcp": stream.rtcp_socket}

    @staticmethod
    def _loopback_socket_pair() -> tuple[socket.socket, socket.socket]:
        for _attempt in range(64):
            rtp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            rtcp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                rtp_socket.setblocking(False)
                rtcp_socket.setblocking(False)
                rtp_socket.bind(("127.0.0.1", 0))
                rtp_port = int(rtp_socket.getsockname()[1])
                if rtp_port & 1 or rtp_port >= 65535:
                    continue
                rtcp_socket.bind(("127.0.0.1", rtp_port + 1))
                return rtp_socket, rtcp_socket
            except OSError:
                pass
            finally:
                if not (
                    rtp_socket.fileno() >= 0
                    and rtcp_socket.fileno() >= 0
                    and rtp_socket.getsockname()[1] + 1 == rtcp_socket.getsockname()[1]
                ):
                    rtp_socket.close()
                    rtcp_socket.close()
        raise OSError("unable to reserve FFmpeg loopback RTP pair")

    @property
    def transcoding(self) -> bool:
        return bool(self._transcode.directions)

    def transcodes_from(self, side: str) -> bool:
        """Return whether RTP sourced by this side uses its transcoder."""

        if side not in {"left", "right"}:
            raise ValueError(f"unknown video relay side: {side}")
        return side in self._transcode.directions

    def _direct_format(self, side, incoming, destination):
        last = self._direct_formats.get(side)
        if (last is not None and last[0] is incoming and last[1] is destination.send_format
                and last[2] is destination.send_formats):
            return last[3]
        outgoing = _passthrough_mapping(incoming, destination)
        self._direct_formats[side] = incoming, destination.send_format, destination.send_formats, outgoing
        return outgoing

    def _bounded_jpeg(self, side):
        source, destination = self._peers(side)
        attributes = destination.send_format.image_attributes
        return (source.recv_format.encoding == destination.send_format.encoding == "JPEG"
                and attributes is not None and attributes.recv is not None
                and not attributes.recv.wildcard)

    def processing_known_from(self, side: str) -> bool:
        """Report only settled processing, independently of SDP geometry hints."""
        if side not in {"left", "right"}:
            raise ValueError(f"unknown video relay side: {side}")
        if side in self._jpeg_pending_directions:
            return False
        if (side in self._jpeg_failed_directions
                and self._jpeg_failed_key == self._jpeg_processing_key()):
            return False
        bounded = self._bounded_jpeg(side)
        if bounded and self._peers(side)[0].jpeg_frame_blocked:
            return False
        if side in self._transcode.directions:
            worker = self._transcode.transcoders.get(side)
            return worker is not None and bool(getattr(worker, "ready", False))
        if bounded:
            source, destination = self._peers(side)
            if source.jpeg_geometry is None or source.jpeg_frame_blocked:
                return False
            try:
                return not self._jpeg_needs_resize(source, destination)
            except (RuntimeError, ValueError):
                return False
        return True

    @staticmethod
    def _jpeg_needs_resize(source, destination, dimensions=None):
        # Cache the plan on the existing stream owner. Repeated fragments and
        # equal-size frames only compare their small header/contract facts.
        dimensions = source.jpeg_geometry if dimensions is None else dimensions
        key = (source.recv_format, destination.send_format, dimensions)
        if key != source.jpeg_resize_key:
            source.jpeg_resize_key = key
            source.jpeg_resize_required = None
            source.jpeg_resize_required = jpeg_size_transcode_required(
                source.recv_format, destination.send_format, dimensions=dimensions)
        if source.jpeg_resize_required is None:
            raise ValueError("JPEG receiver has no usable image size")
        return source.jpeg_resize_required

    def _notify_media_processing(self):
        snapshot = tuple((self.processing_known_from(side), self.transcodes_from(side))
                         for side in ("left", "right"))
        if snapshot == self._processing_snapshot:
            return
        self._processing_snapshot = snapshot
        callback = self.on_media_processing_changed
        if callback is not None and not self._stop_requested:
            try:
                callback()
            except Exception:
                _LOGGER.debug("Video media processing observer failed", exc_info=True)

    def _jpeg_context_key(self):
        return (id(self.left), id(self.right), id(self._transcode),
                tuple((peer.recv_format, peer.send_format)
                      for peer in (self.left, self.right)))

    def _jpeg_processing_key(self):
        # Startup errors are latched for this operation/source, not retried
        # for every equal-operation geometry in an alternating JPEG stream.
        return (self._jpeg_context_key(), self.left.jpeg_ssrc, self.right.jpeg_ssrc,
                frozenset(self.transcode_directions_for(self.left, self.right)))

    @staticmethod
    def _reset_jpeg_observation(peer):
        peer.jpeg_geometry = peer.jpeg_timestamp = peer.jpeg_frame_contract = None
        peer.jpeg_frame_blocked = False
        peer.jpeg_resize_key = peer.jpeg_resize_required = None
        peer.jpeg_parser = None
        peer.jpeg_ssrc = None
        peer.jpeg_raw_bootstrap = False

    @classmethod
    def _retain_jpeg_observation(cls, previous, candidate):
        """Carry codec facts for the same source; validate its SSRC on use."""
        if candidate is previous:
            return
        cls._reset_jpeg_observation(candidate)
        if (previous.advertised_host == candidate.advertised_host
                and previous.signaling_host == candidate.signaling_host
                and replace(previous.recv_format, direction="sendrecv")
                == replace(candidate.recv_format, direction="sendrecv")):
            for name in ("jpeg_geometry", "jpeg_timestamp", "jpeg_frame_contract", "jpeg_frame_blocked",
                         "jpeg_resize_key", "jpeg_resize_required", "jpeg_parser", "jpeg_ssrc",
                         "jpeg_raw_bootstrap"):
                setattr(candidate, name, getattr(previous, name))

    def _observe_jpeg_packet(self, side, source, destination, packet):
        facts = parse_jpeg_rtp_header(packet.payload)
        if source.jpeg_ssrc != packet.ssrc:
            self._reset_jpeg_observation(source)
            source.jpeg_ssrc = packet.ssrc
        if source.jpeg_parser is None:
            source.jpeg_parser = JpegDepacketizer()
        dimensions = (facts.width, facts.height)
        resize = self._jpeg_needs_resize(source, destination, dimensions)
        latest = (source.jpeg_timestamp is None
                  or ((packet.timestamp - source.jpeg_timestamp) & 0xFFFFFFFF) < 0x80000000)
        if facts.fragment_offset == 0 and latest:
            source.jpeg_timestamp = packet.timestamp
            source.jpeg_frame_contract = facts.frame_contract
            source.jpeg_geometry = dimensions
            source.jpeg_frame_blocked = False
        elif source.jpeg_geometry is None:
            source.jpeg_geometry = dimensions
        if source.jpeg_frame_blocked and packet.timestamp == source.jpeg_timestamp:
            raise ValueError("JPEG frame was discarded during preparation")
        try:
            source.jpeg_parser.read_header(packet.payload)
        except ValueError:
            # An opaque relay never needed local decoder state. Require the
            # cache only when this packet must cross a decoder/cutover path.
            if resize or side in self._transcode.directions or side in self._jpeg_pending_directions:
                if latest:
                    source.jpeg_frame_blocked = True
                raise
        return facts, resize

    def _discard_jpeg_startup(self, side):
        count = len(self._transcode_startup_rtp[side])
        self._transcode_startup_rtp[side].clear()
        self._transcode_startup_bytes[side] = 0
        self.dropped += count
        self.transcode_startup_dropped += count

    def _buffer_jpeg_processing(self, side, data, facts):
        # Only the latest JPEG is useful while a worker starts. These packets
        # have already passed RTP admission; never replay them through admit().
        if facts.fragment_offset == 0:
            self._discard_jpeg_startup(side)
        if self._buffer_transcode_startup_rtp(side, data):
            self._account_received(side, len(data))
            return
        self._discard_jpeg_startup(side)
        self._peers(side)[0].jpeg_frame_blocked = True

    def _flush_jpeg_processing(self):
        for side in ("left", "right"):
            pending = self._transcode_startup_rtp[side]
            self._transcode_startup_rtp[side] = []
            self._transcode_startup_bytes[side] = 0
            source, destination = self._peers(side)
            for data in pending:
                try:
                    packet = rtp.parse_packet(data)
                    if (self._stop_requested or not remote_can_send(source.video_format)
                            or not remote_can_receive(destination.video_format,
                                                      connection_held=destination.connection_held)
                            or packet.payload_type != int(source.recv_format.payload_type)):
                        raise ValueError("queued JPEG direction or mapping changed")
                    if self._bounded_jpeg(side):
                        facts = parse_jpeg_rtp_header(packet.payload)
                        if (source.jpeg_frame_blocked or source.jpeg_timestamp != packet.timestamp
                                or source.jpeg_frame_contract != facts.frame_contract):
                            raise ValueError("queued JPEG frame is no longer current")
                        if (side not in self._transcode.directions
                                and self._jpeg_needs_resize(source, destination)):
                            raise ValueError("queued JPEG exceeds the receiver contract")
                    self._deliver_admitted_rtp(side, data, packet, received=False)
                except (OSError, RuntimeError, ValueError) as err:
                    self.dropped += 1
                    self.transcode_startup_dropped += 1
                    self._record_rtp_drop(err)

    def _queue_jpeg_processing(self, side, data, facts):
        wanted = self.transcode_directions_for(self.left, self.right)
        task = self._jpeg_geometry_task
        running = task is not None and not task.done()
        changing = wanted ^ self._transcode.directions
        if not (side in changing or side in self._jpeg_pending_directions
                or self._transcode_startup_rtp[side]):
            return False
        if not running:
            if (not self.started or self._codecs is None or self._staged_peers
                    or self._preparation_tasks
                    or facts.fragment_offset != 0
                    or self._peers(side)[0].jpeg_timestamp is None
                    or self._jpeg_failed_key == self._jpeg_processing_key()):
                return False
            self._jpeg_pending_directions = changing
            task = create_deferred_task(self._run_jpeg_processing(), name="voip-jpeg-processing-prepare")
            self._jpeg_geometry_task = task
            self._preparation_tasks.add(task)
            task.add_done_callback(self._preparation_tasks.discard)
        self._jpeg_pending_directions |= changing | {side}
        self._buffer_jpeg_processing(side, data, facts)
        self._notify_media_processing()
        return True

    async def _run_jpeg_processing(self):
        left, right = self.left, self.right
        try:
            while (not self._stop_requested and not self._staged_peers
                   and self.left is left and self.right is right):
                key = self._jpeg_processing_key()
                wanted = self.transcode_directions_for(self.left, self.right)
                changing = wanted ^ self._transcode.directions
                if not changing:
                    break
                self._jpeg_pending_directions = changing | {
                    side for side in ("left", "right") if self._transcode_startup_rtp[side]}
                rollback = None
                try:
                    commit, rollback = await self._prepare_peer_generation(
                        left=self.left, right=self.right,
                        processing_directions=wanted, processing_key=self._jpeg_context_key())
                    await commit()
                    self._jpeg_failed_key = None
                    self._jpeg_failed_directions.clear()
                except BaseException as error:
                    if rollback is not None:
                        await run_cleanup(rollback, name="voip-jpeg-processing-rollback")
                    if isinstance(error, asyncio.CancelledError):
                        raise
                    if self._stop_requested or self._jpeg_processing_key() == key:
                        self._jpeg_failed_key = key
                        self._jpeg_failed_directions = changing
                        _LOGGER.debug("JPEG processing preparation failed", exc_info=True)
                        break
                    # A newer admitted geometry supersedes this preparation.
        finally:
            self._jpeg_pending_directions.clear()
            if self._jpeg_geometry_task is asyncio.current_task():
                self._jpeg_geometry_task = None
            if not self._stop_requested:
                if self.left is left and self.right is right:
                    self._flush_jpeg_processing()
                else:
                    for side in ("left", "right"):
                        self._discard_jpeg_startup(side)
                self._notify_media_processing()

    def transcode_directions_for(
        self,
        left: VideoRtpPeer,
        right: VideoRtpPeer,
    ) -> set[str]:
        directions: set[str] = set()
        for side, source, destination in (
            ("left", left, right),
            ("right", right, left),
        ):
            if not remote_can_send(source.video_format) or not remote_can_receive(
                destination.video_format, connection_held=destination.connection_held
            ):
                continue
            if video_formats_passthrough_compatible(
                source.recv_format,
                destination.send_format,
            ) and not (self._codecs is not None and self._jpeg_needs_resize(source, destination)):
                continue
            if not video_transcode_supported(
                source.recv_format,
                destination.send_format,
            ):
                raise ValueError(
                    "unsupported directional SIP video transcode "
                    f"{source.recv_format.encoding}->{destination.send_format.encoding}"
                )
            directions.add(side)
        return directions

    def arm_keyframe_request(self, side: str) -> bool:
        """Arm recovery only for the decoder this relay actually owns."""

        if side not in self._transcode.directions:
            return False
        source, _destination = self._peers(side)
        feedback = set(source.recv_format.rtcp_feedback)
        if (
            not feedback.intersection({"ccm fir", "nack pli"})
        ):
            return False
        self._keyframe_requests.setdefault(side, None)
        return True

    def _feedback_format(self, side: str, source: VideoRtpPeer) -> RtpVideoFormat:
        """Local feedback must use the active payload's negotiated attributes."""
        if side in self._feedback_pt and side not in self._transcode.directions:
            return _receive_mapping(source, self._feedback_pt[side]) or source.recv_format
        return source.recv_format

    def request_keyframe(self, side: str) -> bool:
        """Use the same validated RTCP request for feedback and legacy SIP INFO.

        This requests recovery from the remote source. FFmpeg output continues
        to use its configured periodic keyframes; no dynamic encoder API exists.
        """
        if side not in {"left", "right"} or self._stop_requested:
            return False
        source, _destination = self._peers(side)
        if not set(self._feedback_format(side, source).rtcp_feedback).intersection({"ccm fir", "nack pli"}):
            return False
        previous = self._keyframe_attempts.get(side)
        if previous is not None and (side not in self._keyframe_requests or previous[1] >= 3):
            self._keyframe_attempts[side] = (previous[0], 0, previous[2])
        self._keyframe_requests[side] = None
        self._send_armed_keyframe_request(side, source)
        return True

    def request_connection_keyframes(self) -> None:
        """Recover a newly connected decoder from the retained RTP source.

        A passthrough destination has a fresh decoder even though its source
        keeps the same socket, SSRC and receive state.  The connection commit
        owns that recovery request; retiring a PBX application cannot issue it
        against a successor's media generation.
        """
        if not self.started or self._stop_requested or any(
            stream.attachment is None or stream.attachment.owner is not self
            or not stream.attachment.current for stream in self._streams.values()
        ):
            return
        for side in ("left", "right"):
            source, destination = self._peers(side)
            if (self._feedback_format(side, source).encoding in {"H264", "VP8"}
                    and remote_can_send(source.video_format)
                    and remote_can_receive(destination.video_format,
                        connection_held=destination.connection_held)):
                self.request_keyframe(side)

    def _send_armed_keyframe_request(self, side: str, source: VideoRtpPeer) -> None:
        if (
            side not in self._keyframe_requests
            or source.rx_ssrc is None
        ):
            return
        feedback = set(self._feedback_format(side, source).rtcp_feedback)
        if not feedback.intersection({"ccm fir", "nack pli"}):
            return
        now = monotonic()
        ssrc, count, previous = self._keyframe_attempts.get(side, (source.rx_ssrc, 0, 0.0))
        if ssrc != source.rx_ssrc:
            count, previous = 0, 0.0
        if count >= 3 or now - previous < 0.5:
            return
        leg = video_leg(self._streams[side])
        if "ccm fir" in feedback:
            leg.fir_sequence = (leg.fir_sequence + 1) & 0xFF
            packet = build_fir(leg.receiver_ssrc, source.rx_ssrc, leg.fir_sequence)
        else:
            packet = build_pli(leg.receiver_ssrc, source.rx_ssrc)
        output = self._output(side, control=True)
        if output is None or source.rtcp_port <= 0:
            return
        raw = build_receiver_compound(
            leg.receiver_ssrc,
            source.rx_ssrc,
            feedback=packet,
        )
        self._keyframe_requests[side] = source.rx_ssrc
        self._keyframe_attempts[side] = (source.rx_ssrc, count + 1, now)
        try:
            output.sendto(raw, (source.rtcp_host, int(source.rtcp_port)))
        except (OSError, RuntimeError):
            # Feedback must not discard admitted RTP or bypass its retry budget.
            _LOGGER.debug("SIP video recovery feedback failed side=%s", side, exc_info=True)
            return
        self.rtcp_forwarded += 1

    @property
    def stopping(self) -> bool:
        """Return whether a subsequent call may await this relay's release."""

        return self._stop_requested

    @property
    def transcoding_configured(self) -> bool:
        """Whether this relay can prepare a codec conversion for a revised offer."""
        return self._codecs is not None

    def configure_transcoding(self, codecs: RelayVideoCodecs, call_id: str) -> None:
        """Configure every incompatible negotiated direction for FFmpeg.

        A later RFC 3264 offer may change ``recvonly`` or ``sendonly`` to
        ``sendrecv`` without changing codecs.  Provision both codec paths at
        bridge creation so that such a direction change is an atomic peer
        update, not a second media lifecycle.
        """

        if self.started or self._start_task is not None:
            raise RuntimeError("cannot configure transcoding after relay start")
        self._codecs = codecs
        self._transcode_call_id = str(call_id or "sip-video")
        self._transcode.directions = self.transcode_directions_for(self.left, self.right)

    @property
    def prepared_attachments(self):
        return tuple(self._prepared_consumers.values())

    async def prepare(self):
        """Prepare transports and codecs while the preceding consumers run."""
        async with self._lifecycle_lock:
            if self.started or self._connection is not None:
                return self
            if self._stop_requested or self._stop_task is not None:
                raise RuntimeError("SIP video relay has already been stopped")
            task = self._start_task
            if task is None:
                task = create_deferred_task(self._start(),
                    name=f"voip-video-relay-prepare-{self.left_port}-{self.right_port}")
                self._start_task = task
        try:
            await task
        finally:
            async with self._lifecycle_lock:
                if self._start_task is task and task.done():
                    self._start_task = None
        return self

    def validate(self) -> None:
        if self._stop_requested or self._connection is None:
            raise RuntimeError("The video connection is not prepared")
        self._connection.validate()

    def activate(self) -> None:
        """Finish the connection after a common audio/video token swap."""
        attachments = tuple(item.committed for item in self.prepared_attachments)
        if (self._stop_requested or len(attachments) != 2
                or any(item is None or not item.current for item in attachments)):
            raise RuntimeError("The video connection was not committed")
        self._attachments = dict(zip(self._prepared_consumers, attachments, strict=True))
        self._connection.attachments = attachments
        self._activation = {}
        for side, stream in self._streams.items():
            leg = video_leg(stream)
            self._activation[side] = leg.activate_peer(getattr(self, side))
        for side in ("left", "right"):
            self.arm_keyframe_request(side)
        self.started = True
        self._maintain_nat()
        # A newly joined receiver needs a fresh reference picture from a
        # retained source. An initial passthrough call has no displaced
        # consumer and leaves recovery feedback to its actual receiver.
        if any(item.previous is not None for item in self.prepared_attachments):
            self.request_connection_keyframes()

    def rollback_activation(self) -> bool:
        """Restore peers only after this connection's exact token rollback."""
        restored = False
        for side, activation in tuple(self._activation.items()):
            if activation.restore(self._prepared_consumers[side]):
                del self._activation[side]
                restored = True
        self.started = False
        if self._nat_timer is not None:
            self._nat_timer.cancel()
            self._nat_timer = None
        return restored

    def commit(self) -> None:
        self.validate()
        self._connection.commit()
        self.activate()

    async def start(self) -> None:
        await self.prepare()
        if not self.started:
            self.commit()

    async def _start(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            prepared = {}
            for side, stream in self._streams.items():
                rtp_protocol = _VideoRelayProtocol(self, side)
                rtcp_protocol = _VideoRelayProtocol(self, side, rtcp=True)
                self._protocols[(side, False)] = rtp_protocol
                self._protocols[(side, True)] = rtcp_protocol
                prepared[side] = stream.prepare_consumer(
                    self, rtp_protocol.datagram_received, rtcp_protocol.datagram_received
                )
            for side, stream in self._streams.items():
                await stream.start()
                if self._stop_requested:
                    raise asyncio.CancelledError
                self._transports[(side, False)] = stream.rtp_transport
                self._transports[(side, True)] = stream.rtcp_transport
            if self._transcode.directions:
                await self._start_transcoding(loop)
            if self._stop_requested:
                raise asyncio.CancelledError
            self._prepared_consumers = prepared
            self._connection = MediaConnection(*prepared.values())
            self._connection.validate()
            for stream in self._streams.values():
                stream.add_resource(f"video_connection:{id(self)}", self, self.stop)
        except BaseException:
            await self._stop_transcoding()
            self._close_resources()
            raise
        _LOGGER.debug(
            "SIP video relay ready left=%s/%s right=%s/%s codec=%s",
            self.left_port,
            self.left_port + 1,
            self.right_port,
            self.right_port + 1,
            self.left.video_format.encoding,
        )

    async def _start_transcoding(self, loop: asyncio.AbstractEventLoop) -> None:
        codecs = self._codecs
        if codecs is None:
            raise RuntimeError("SIP video transcode has no Home Assistant owner")
        await codecs.register(self, self.stop)
        self._transcode_registered = True
        try:
            generation = await self._build_transcode_generation(
                loop,
                self.left,
                self.right,
            )
            self._install_transcode_generation(generation)
            self._flush_transcode_startup_rtp()
        except BaseException:
            await self._stop_transcoding()
            raise

    def _maintain_nat(self) -> None:
        """Keep receive-only video reachable without producing RTP media.

        RFC 6263 section 4.4: a STUN Binding Indication opens the actual RTP
        tuple and is ignored by peers that do not implement STUN. It does not
        introduce another RTP source or require negotiated RTCP multiplexing.
        """
        if self._nat_timer is not None:
            self._nat_timer.cancel()
            self._nat_timer = None
        if not self.started or self._stop_requested:
            return
        for side, peer in (("left", self.left), ("right", self.right)):
            if peer.connection_held:
                continue
            for rtcp, host, port in ((False, peer.host, peer.port),
                                     (True, peer.rtcp_host, peer.rtcp_port)):
                transport = self._output(side, control=rtcp)
                if transport is None or port <= 0:
                    continue
                indication = struct.pack("!HHI", 0x0011, 0, 0x2112A442) + secrets.token_bytes(12)
                try:
                    transport.sendto(indication, (host, port))
                except OSError as err:
                    _LOGGER.debug("Video NAT indication failed side=%s rtcp=%s: %s", side, rtcp, err)
        # A peer may install its RTP tuple only after the SDP transaction ACK.
        # Probe promptly until the negotiated sender is observed, then maintain
        # the mapping at the ordinary interval. The peer's RTP latch owns this
        # readiness state, including after a committed address change.
        awaiting_source = any(
            remote_can_send(peer.video_format) and peer.rx_ssrc is None
            for peer in (self.left, self.right)
        )
        self._nat_timer = asyncio.get_running_loop().call_later(
            1 if awaiting_source else 15, self._maintain_nat
        )

    async def _build_transcode_generation(
        self,
        loop: asyncio.AbstractEventLoop,
        left: VideoRtpPeer,
        right: VideoRtpPeer,
        *,
        suffix: str = "",
        directions: set[str] | None = None,
    ) -> _TranscodeGeneration:
        codecs = self._codecs
        if codecs is None:
            raise RuntimeError("SIP video transcode has no Home Assistant owner")
        generation = _TranscodeGeneration(
            self.transcode_directions_for(left, right) if directions is None else set(directions),
            {},
            {},
            {},
        )
        try:
            for source_side in sorted(generation.directions):
                source, destination = (
                    (left, right) if source_side == "left" else (right, left)
                )
                pair = self._loopback_socket_pair()
                rtp_port = int(pair[0].getsockname()[1])
                for rtcp, sock in ((False, pair[0]), (True, pair[1])):
                    key = (source_side, rtcp)
                    generation.sockets[key] = sock
                    transport, _ = await loop.create_datagram_endpoint(
                        lambda source_side=source_side, rtcp=rtcp: (
                            _TranscodedOutputProtocol(self, source_side, rtcp=rtcp)
                        ),
                        sock=sock,
                    )
                    generation.sockets[key] = None
                    generation.transports[key] = transport
                generation.transcoders[source_side] = codecs.worker(
                    call_id=(f"{self._transcode_call_id}-{source_side}{suffix}"),
                    input_format=source.recv_format,
                    output_format=destination.send_format,
                    output_port=rtp_port,
                    owner=self,
                )
            await asyncio.gather(
                *(item.async_start() for item in generation.transcoders.values())
            )
        except BaseException:
            await self._close_transcode_generation(generation)
            raise
        return generation

    @staticmethod
    def _take_transcode_resources(generation, directions):
        """Move resources for selected directions without sharing their ownership."""
        return _TranscodeGeneration(set(directions),
            {side: generation.transcoders.pop(side) for side in directions if side in generation.transcoders},
            {key: generation.transports.pop(key) for key in tuple(generation.transports) if key[0] in directions},
            {key: generation.sockets.pop(key) for key in tuple(generation.sockets) if key[0] in directions})

    @staticmethod
    def _adopt_transcode_resources(target, source):
        for name in ("transcoders", "transports", "sockets"):
            getattr(target, name).update(getattr(source, name))
            getattr(source, name).clear()

    def _install_transcode_generation(
        self,
        generation: _TranscodeGeneration,
    ) -> None:
        self._transcode = generation
        self._keyframe_requests.clear()
        self._keyframe_attempts.clear()
        self._transcoded_ssrc.clear()
        for side in ("left", "right"):
            self.arm_keyframe_request(side)

    def _buffer_transcode_startup_rtp(self, side: str, data: bytes) -> bool:
        pending = self._transcode_startup_rtp[side]
        pending_bytes = self._transcode_startup_bytes[side]
        if (
            len(pending) >= _TRANSCODE_STARTUP_MAX_PACKETS
            or pending_bytes + len(data) > _TRANSCODE_STARTUP_MAX_BYTES
        ):
            self.dropped += 1
            self.transcode_startup_dropped += 1
            return False
        pending.append(data)
        self._transcode_startup_bytes[side] = pending_bytes + len(data)
        self.transcode_startup_buffered += 1
        return True

    def _flush_transcode_startup_rtp(self) -> None:
        for side in ("left", "right"):
            pending = self._transcode_startup_rtp[side]
            self._transcode_startup_rtp[side] = []
            self._transcode_startup_bytes[side] = 0
            transcoder = self._transcode.transcoders.get(side)
            if transcoder is None or not transcoder.ready:
                self.dropped += len(pending)
                self.transcode_startup_dropped += len(pending)
                continue
            for data in pending:
                try:
                    transcoder.send_rtp(data)
                except (OSError, RuntimeError, ValueError):
                    self.dropped += 1
                    self.transcode_startup_dropped += 1
                    continue
                self.transcoded_input_packets += 1

    async def _stop_transcoding(self) -> None:
        for side in ("left", "right"):
            self._transcode_startup_rtp[side].clear()
            self._transcode_startup_bytes[side] = 0
        generation = self._transcode
        self._transcode = _TranscodeGeneration(set(), {}, {}, {})
        await self._close_transcode_generation(generation)
        if self._transcode_registered and self._codecs is not None:
            await self._codecs.unregister(self)
        self._transcode_registered = False

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._stop_requested = True
            self.on_media_processing_changed = None
            task = self._stop_task
            if task is None:
                task = create_deferred_task(
                    self._stop(),
                    name=(f"voip-video-relay-stop-{self.left_port}-{self.right_port}"),
                )
                self._stop_task = task
        await async_wait_for_cleanup(task)

    async def _stop(self) -> None:
        """Finish one idempotent shutdown independently of caller lifetime."""

        async with self._lifecycle_lock:
            start_task = self._start_task
            if start_task is not None and not start_task.done():
                start_task.cancel()
            preparations = tuple(self._preparation_tasks)
            for preparation in preparations:
                preparation.cancel()
        if start_task is not None and start_task is not asyncio.current_task():
            await asyncio.gather(start_task, return_exceptions=True)
        await asyncio.gather(*preparations, return_exceptions=True)
        self._preparation_tasks.difference_update(preparations)
        async with self._lifecycle_lock:
            try:
                for generation in tuple(self._provisional_transcodes.values()):
                    await self._close_transcode_generation(generation)
                    self._provisional_transcodes.pop(id(generation), None)
                await self._stop_transcoding()
            finally:
                self._close_resources()

    def _close_resources(self) -> None:
        """Detach this connection; the SIP legs retain RTP/RTCP and their leases."""

        if self._nat_timer is not None:
            self._nat_timer.cancel()
            self._nat_timer = None
        self._staged_peers.clear()
        self._feedback_pt.clear()
        for stream in self._streams.values():
            stream.resources.pop(f"video_connection:{id(self)}", None)
        for attachment in self._attachments.values():
            attachment.detach()
        self._attachments.clear()
        self._prepared_consumers.clear()
        self._connection = None
        self._transports.clear()
        self._protocols.clear()
        was_started = self.started
        self.started = False
        if was_started:
            missing = []
            for side, source, target, received in (
                ("left", self.left, self.right, self.left_rx_packets),
                ("right", self.right, self.left, self.right_rx_packets),
            ):
                if (not received and source.port and target.port and not source.connection_held
                        and remote_can_send(source.video_format)
                        and remote_can_receive(target.video_format, connection_held=target.connection_held)):
                    missing.append(f"{side} ({source.recv_format.encoding})")
            if missing:
                call_progress(_LOGGER, self.call_generation,
                    "Video relay ended | No incoming RTP accepted from %s | Received left %s, right %s, dropped %s",
                    ", ".join(missing), self.left_rx_packets, self.right_rx_packets, self.dropped)
            _LOGGER.debug(
                "SIP video relay stopped forwarded=%d rtcp=%d dropped=%d "
                "transcoded_in=%d transcoded_out=%d",
                self.forwarded,
                self.rtcp_forwarded,
                self.dropped,
                self.transcoded_input_packets,
                self.transcoded_output_packets,
            )

    def _peers(self, side: str) -> tuple[VideoRtpPeer, VideoRtpPeer]:
        return (self.left, self.right) if side == "left" else (self.right, self.left)

    def _retain_receive_identity(self, side, previous, candidate):
        retained = video_leg(self._streams[side]).retained_peer(candidate)
        if retained is not candidate:
            for name in ("host", "port", "rtcp_host", "rtcp_port", "rx_ssrc",
                         "rtcp_source_port", "receive_state"):
                setattr(candidate, name, getattr(retained, name))
        elif candidate is not previous:
            candidate.rx_ssrc = None
            candidate.receive_state = rtp.RtpReceiveState()
            candidate.rtcp_source_port = None
        if candidate.receive_state is not previous.receive_state:
            self._feedback_pt.pop(side, None)
        self._retain_jpeg_observation(previous, candidate)

    def prepare_peer_reconfiguration(
        self, side: str, peer: VideoRtpPeer
    ) -> Callable[[], None]:
        """Stage one video peer update and reject a stale commit."""

        if side not in {"left", "right"}:
            raise ValueError(f"unknown video relay side: {side}")
        previous = self.left if side == "left" else self.right

        def _commit() -> None:
            current = self.left if side == "left" else self.right
            if current is not previous:
                raise RuntimeError(f"video relay peer changed before {side} commit")
            self._retain_receive_identity(side, previous, peer)
            if side == "left":
                self.left = peer
            else:
                self.right = peer
            video_leg(self._streams[side]).accept(peer)
            for source_side in ("left", "right"):
                self._keyframe_requests.pop(source_side, None)
                self._keyframe_attempts.pop(source_side, None)
                self.arm_keyframe_request(source_side)

        return _commit

    def stage_peer_reconfiguration(
        self, side: str, peer: VideoRtpPeer
    ) -> tuple[Callable[[], None], Callable[[], None]]:
        """Buffer bounded RTP for a pending SDP peer contract.

        An offerer may switch to a newly offered receive path before the
        answer transaction completes.  Preserve only packets matching the
        pending authenticated peer, then replay them after the same atomic
        peer commit so in-band H.264 SPS/PPS are not lost.
        """

        if side not in {"left", "right"}:
            raise ValueError(f"unknown video relay side: {side}")
        if side in self._staged_peers:
            raise RuntimeError(f"video relay already stages {side} peer")
        staged = _StagedVideoPeer(peer, [])
        self._staged_peers[side] = staged
        commit_peer = self.prepare_peer_reconfiguration(side, peer)

        def rollback() -> None:
            if self._staged_peers.get(side) is staged:
                self._staged_peers.pop(side, None)

        def commit() -> None:
            if self._staged_peers.get(side) is not staged:
                raise RuntimeError(f"video relay staged {side} peer expired")
            self._staged_peers.pop(side, None)
            commit_peer()
            _LOGGER.debug(
                "SIP video peer stage committed side=%s packets=%d bytes=%d",
                side,
                len(staged.packets),
                staged.byte_count,
            )
            for data, addr in staged.packets:
                self.handle_rtp(side, data, addr)

        return commit, rollback

    async def async_prepare_peer_generation(
        self,
        *,
        left: VideoRtpPeer,
        right: VideoRtpPeer,
        before_commit: Callable[[], None] | None = None,
        after_commit: Callable[[], None] | None = None,
    ) -> tuple[Callable[[], Awaitable[None]], Callable[[], Awaitable[None]]]:
        """Join preparation through a child owned by this relay, not its SIP caller."""

        if self._stop_requested:
            raise RuntimeError("video relay is stopping")
        geometry_task = self._jpeg_geometry_task
        if geometry_task is not None and not geometry_task.done():
            geometry_task.cancel()
            await asyncio.gather(geometry_task, return_exceptions=True)
        task = create_deferred_task(
            self._prepare_peer_generation(left=left, right=right, before_commit=before_commit,
                after_commit=after_commit),
            name=f"voip-video-generation-prepare-{self.left_port}-{self.right_port}",
        )
        self._preparation_tasks.add(task)

        async def abort() -> None:
            if not task.done():
                task.cancel()
            result = (await asyncio.gather(task, return_exceptions=True))[0]
            if not isinstance(result, BaseException):
                _commit, rollback = result
                await rollback()

        try:
            return await task
        except BaseException:
            await run_cleanup(abort, name="voip-video-generation-abort")
            raise
        finally:
            self._preparation_tasks.discard(task)

    async def _prepare_peer_generation(
        self,
        *,
        left: VideoRtpPeer,
        right: VideoRtpPeer,
        before_commit: Callable[[], None] | None = None,
        after_commit: Callable[[], None] | None = None,
        processing_directions: set[str] | None = None,
        processing_key: tuple | None = None,
    ) -> tuple[Callable[[], Awaitable[None]], Callable[[], Awaitable[None]]]:
        """Share one atomic generation cutover for SDP and admitted RTP facts."""

        if not self.started:
            raise RuntimeError("video relay is not active")
        previous_left = self.left
        previous_right = self.right
        staged_left = self._staged_peers.get("left")
        processing_only = processing_directions is not None
        if processing_only and (left is not previous_left or right is not previous_right or self._staged_peers):
            raise RuntimeError("RTP processing cannot replace an SDP peer")
        if not processing_only and left is not previous_left and (
            staged_left is None or staged_left.peer is not left
        ):
            raise RuntimeError("left video peer is not staged")
        staged_right = self._staged_peers.get("right")
        if not processing_only and (staged_right is None or staged_right.peer is not right):
            raise RuntimeError("right video peer is not staged")
        directions = (self.transcode_directions_for(left, right) if processing_directions is None
                      else set(processing_directions))

        # A direction/address change does not invalidate codec reference frames.
        # Retain the existing conversion processes when their contracts match.
        same_codecs = directions == self._transcode.directions and all(
            replace(before, direction="sendrecv") == replace(after, direction="sendrecv")
            for old, new in ((previous_left, left), (previous_right, right))
            for before, after in (
                (old.recv_format, new.recv_format),
                (old.send_format, new.send_format),
            )
        )
        if (not self._transcode.directions and not directions) or same_codecs:
            settled = False

            async def rollback_passthrough() -> None:
                nonlocal settled
                if settled:
                    return
                settled = True
                if processing_only:
                    return
                if self._staged_peers.get("left") is staged_left:
                    self._staged_peers.pop("left", None)
                if self._staged_peers.get("right") is staged_right:
                    self._staged_peers.pop("right", None)

            async def commit_passthrough() -> None:
                nonlocal settled
                if settled:
                    raise RuntimeError("video peer generation already settled")
                if (
                    self._stop_requested
                    or self.left is not previous_left
                    or self.right is not previous_right
                    or (
                        staged_left is not None
                        and self._staged_peers.get("left") is not staged_left
                    )
                    or self._staged_peers.get("right") is not staged_right
                    or (processing_only and (
                        self._jpeg_context_key() != processing_key
                        or self.transcode_directions_for(self.left, self.right) != directions))
                ):
                    await rollback_passthrough()
                    raise RuntimeError(
                        "video relay peer changed before generation commit"
                    )
                if before_commit is not None:
                    before_commit()
                settled = True
                if processing_only:
                    self._flush_jpeg_processing()
                    return
                if staged_left is not None:
                    self._staged_peers.pop("left", None)
                self._staged_peers.pop("right", None)
                self._retain_receive_identity("left", previous_left, left)
                self._retain_receive_identity("right", previous_right, right)
                self.left = left
                self.right = right
                self._accept_leg_contracts()
                if after_commit is not None:
                    after_commit()
                self._maintain_nat()
                for staged_side, staged_peer in (
                    ("left", staged_left),
                    ("right", staged_right),
                ):
                    if staged_peer is None:
                        continue
                    for data, addr in staged_peer.packets:
                        self.handle_rtp(staged_side, data, addr)

            return commit_passthrough, rollback_passthrough

        old = self._transcode
        retained = set()
        for side in old.directions & directions:
            old_source, old_destination = ((previous_left, previous_right) if side == "left"
                                            else (previous_right, previous_left))
            source, destination = (left, right) if side == "left" else (right, left)
            if all(replace(before, direction="sendrecv") == replace(after, direction="sendrecv")
                    for before, after in ((old_source.recv_format, source.recv_format),
                                          (old_destination.send_format, destination.send_format))):
                retained.add(side)
        new_directions = directions - retained
        replaced = old.directions & new_directions
        removed = old.directions - directions
        if new_directions and self._codecs is None:
            raise RuntimeError("video relay transcoding is not configured")
        loop = asyncio.get_running_loop()
        new_owner_registration = bool(new_directions and not self._transcode_registered)
        generation = _TranscodeGeneration(set(), {}, {}, {})

        def current():
            return (not self._stop_requested and self._transcode is old
                and self.left is previous_left and self.right is previous_right
                and (staged_left is None or self._staged_peers.get("left") is staged_left)
                and self._staged_peers.get("right") is staged_right
                and (not processing_only or (
                    self._jpeg_context_key() == processing_key
                    and self.transcode_directions_for(self.left, self.right) == directions)))

        def clear_stages():
            for side, staged in (("left", staged_left), ("right", staged_right)):
                if self._staged_peers.get(side) is staged:
                    self._staged_peers.pop(side, None)

        async def restore_replaced():
            # Another leg may commit an RTP tuple while this offer is pending.
            # Restore this generation's workers without reverting that peer.
            if not replaced or self._stop_requested or self._transcode is not old:
                return
            try:
                restored = await self._build_transcode_generation(loop, previous_left, previous_right,
                    suffix="-restore", directions=replaced)
            except BaseException as err:
                if self._stop_requested or self._transcode is not old:
                    return
                raise VideoTranscodeRestoreError("Previous video converters could not be restored") from err
            if self._stop_requested or self._transcode is not old:
                await self._close_transcode_generation(restored)
                return
            self._adopt_transcode_resources(old, restored)
            for side in replaced:
                self._keyframe_requests.pop(side, None)
                self._keyframe_attempts.pop(side, None)
                self._transcoded_ssrc.pop(side, None)
                self.arm_keyframe_request(side)

        async def recover():
            try:
                await self._close_transcode_generation(generation)
                self._provisional_transcodes.pop(id(generation), None)
                await restore_replaced()
            finally:
                clear_stages()
                if new_owner_registration:
                    await self._codecs.unregister(self)
                    self._transcode_registered = False

        try:
            if new_owner_registration:
                await self._codecs.register(self, self.stop)
                self._transcode_registered = True
            if not current():
                raise RuntimeError("video relay owner changed before converter preparation")
            # A changed codec cannot share a worker with the old contract.
            # Stop only those directions before starting their replacements.
            if replaced:
                previous = self._take_transcode_resources(old, replaced)
                await run_cleanup(lambda: self._close_transcode_generation(previous),
                                  name="voip-video-replace-close")
            if not current():
                raise RuntimeError("video relay owner changed before replacement start")
            if new_directions:
                generation = await self._build_transcode_generation(loop, left, right,
                    suffix="-reoffer", directions=new_directions)
                self._provisional_transcodes[id(generation)] = generation
            if not current():
                raise RuntimeError("video relay owner changed during generation preparation")
        except BaseException:
            await run_cleanup(recover, name="voip-video-prepare-recovery")
            raise

        settled = False

        async def rollback() -> None:
            nonlocal settled
            if settled:
                return
            settled = True
            task = create_deferred_task(recover(), name="voip-video-generation-rollback")
            self._preparation_tasks.add(task)
            try:
                await async_wait_for_cleanup(task)
            finally:
                self._preparation_tasks.discard(task)

        async def settle_commit() -> None:
            if not current():
                await recover()
                raise RuntimeError("video relay owner changed before commit settlement")
            if before_commit is not None:
                before_commit()
            for side, candidate, previous in (("left", left, previous_left), ("right", right, previous_right)):
                self._retain_receive_identity(side, previous, candidate)
            retired = self._take_transcode_resources(old, removed)
            self._adopt_transcode_resources(old, generation)
            self._provisional_transcodes.pop(id(generation), None)
            old.directions = directions
            self.left = left
            self.right = right
            self._accept_leg_contracts()
            if after_commit is not None:
                after_commit()
            for side in removed:
                source, destination = self._peers(side)
                if source.recv_format.encoding == destination.send_format.encoding == "JPEG":
                    source.jpeg_raw_bootstrap = True
            self._maintain_nat()
            for side in ("left", "right"):
                self._keyframe_requests.pop(side, None)
                self._keyframe_attempts.pop(side, None)
                if side in removed | new_directions:
                    self._transcoded_ssrc.pop(side, None)
                self.arm_keyframe_request(side)
            await self._close_transcode_generation(retired)
            clear_stages()
            if processing_only:
                self._flush_jpeg_processing()
            else:
                for side in ("left", "right"):
                    self._transcode_startup_rtp[side].clear()
                    self._transcode_startup_bytes[side] = 0
            for staged_side, staged_peer in (
                ("left", staged_left),
                ("right", staged_right),
            ):
                if staged_peer is None:
                    continue
                for data, addr in staged_peer.packets:
                    self.handle_rtp(staged_side, data, addr)
            if not directions and self._transcode_registered:
                await self._codecs.unregister(self)
                self._transcode_registered = False

        async def commit() -> None:
            nonlocal settled
            if settled:
                raise RuntimeError("video peer generation already settled")
            if not current():
                await rollback()
                raise RuntimeError("video relay peer changed before generation commit")
            settled = True
            task = create_deferred_task(settle_commit(), name="voip-video-generation-commit")
            self._preparation_tasks.add(task)
            try:
                await async_wait_for_cleanup(task)
            finally:
                self._preparation_tasks.discard(task)

        return commit, rollback

    @staticmethod
    async def _close_transcode_generation(
        generation: _TranscodeGeneration,
    ) -> None:
        if generation._cleanup_task is None:
            generation._cleanup_task = create_deferred_task(
                SipVideoRtpRelay._dispose_transcode_generation(generation),
                name="voip-video-generation-close",
            )
        await async_wait_for_cleanup(generation._cleanup_task)

    @staticmethod
    async def _dispose_transcode_generation(
        generation: _TranscodeGeneration,
    ) -> None:
        await asyncio.gather(
            *(item.async_close() for item in generation.transcoders.values()),
            return_exceptions=True,
        )
        for transport in generation.transports.values():
            transport.close()
        for sock in generation.sockets.values():
            if sock is not None:
                sock.close()

    def reconfigure_peer(self, side: str, peer: VideoRtpPeer) -> None:
        """Atomically replace one negotiated video peer and reset its latch."""

        self.prepare_peer_reconfiguration(side, peer)()

    def handle_rtp(self, side: str, data: bytes, addr) -> None:
        if is_stun_message(data):
            return
        if self._stop_requested:
            self.ignored_after_stop += 1
            return
        source, destination = self._peers(side)
        staged = self._staged_peers.get(side)
        if staged is not None and self._matches_staged_rtp(staged.peer, data, addr):
            if (
                len(staged.packets) >= _REOFFER_STAGE_MAX_PACKETS
                or staged.byte_count + len(data) > _REOFFER_STAGE_MAX_BYTES
            ):
                self.dropped += 1
                return
            staged.packets.append((data, tuple(addr)))
            staged.byte_count += len(data)
            return
        try:
            if destination.connection_held:
                self.drop_connection_hold += 1
                raise ValueError("destination connection is held")
            if not remote_can_send(source.video_format) or not remote_can_receive(
                destination.video_format,
                connection_held=destination.connection_held,
            ):
                raise ValueError("RTP direction is not negotiated")
            if not source.accepts_rtp_source_host(str(addr[0])):
                raise ValueError("unexpected RTP source host")
            packet = rtp.parse_packet(data)
            incoming = _receive_mapping(source, packet.payload_type)
            if incoming is None:
                raise ValueError("unexpected RTP payload type")
            if side in self._transcode.directions:
                # The worker owns a fixed input codec and a separate output
                # SSRC. Do not mix direct RTP with its reports or decoder.
                if incoming is not source.recv_format:
                    raise ValueError("unexpected transcoder input payload type")
                outgoing = destination.send_format
            else:
                outgoing = self._direct_format(side, incoming, destination)
            primary = incoming is source.recv_format and outgoing is destination.send_format
            if not primary and incoming.encoding == "JPEG" and outgoing.image_attributes is not None:
                # Secondary mappings never start a new converter. Check the
                # actual frame against this receiver, not the primary codec.
                header = parse_jpeg_rtp_header(packet.payload)
                if jpeg_size_transcode_required(incoming, outgoing, dimensions=(header.width, header.height)):
                    raise ValueError("actual JPEG exceeds the receiver contract")
            if source.receive_state.ssrc is None and source.rx_ssrc is not None:
                source.receive_state.ssrc = source.rx_ssrc
            if not source.receive_state.admit(packet):
                raise ValueError("duplicate RTP or unconfirmed source transition")
            if source.receive_state.changed:
                waiting = side in self._keyframe_requests
                self._keyframe_requests.pop(side, None)
                self._keyframe_attempts.pop(side, None)
                if not self.arm_keyframe_request(side) and waiting:
                    # Retain an explicit receiver request across a validated
                    # SSRC change; this does not arm an idle pure relay.
                    self._keyframe_requests[side] = None
            source.rx_ssrc = packet.ssrc
            if len(source.recv_formats) > 1 and (source.receive_state.highest & 0xFFFF) == packet.sequence:
                self._feedback_pt[side] = packet.payload_type
            self._send_armed_keyframe_request(side, source)
            source.host = str(addr[0])
            source.port = int(addr[1])
            if primary and self._bounded_jpeg(side):
                facts, resize = self._observe_jpeg_packet(side, source, destination, packet)
                current_frame = packet.timestamp == source.jpeg_timestamp
                if current_frame and self._queue_jpeg_processing(side, data, facts):
                    return
                if side not in self._transcode.directions and resize:
                    self._notify_media_processing()
                    raise ValueError("actual JPEG exceeds the receiver contract")
            self._deliver_admitted_rtp(side, data, packet, output_format=outgoing)
            self._notify_media_processing()
        except (OSError, RuntimeError, ValueError) as err:
            self.dropped += 1
            self._record_rtp_drop(err)
            self._notify_media_processing()
            _LOGGER.debug("SIP video RTP relay drop side=%s: %s", side, err)
            return

    def _deliver_admitted_rtp(self, side, data, packet, *, received=True, output_format=None):
        """Deliver an already admitted packet, counting its input at most once."""
        source, destination = self._peers(side)
        destination_side = "right" if side == "left" else "left"
        if side in self._transcode.directions:
            transcoder = self._transcode.transcoders.get(side)
            if transcoder is None or not getattr(transcoder, "ready", True):
                if not self.started and received:
                    if self._buffer_transcode_startup_rtp(side, data):
                        self._account_received(side, len(data))
                    return
                raise RuntimeError("directional FFmpeg transcoder is not ready")
            internal = (source.jpeg_parser.bootstrap_rtp(data, packet)
                        if source.jpeg_parser is not None else data)
            transcoder.send_rtp(internal)
            if received:
                self._account_received(side, len(data))
            self.transcoded_input_packets += 1
            return
        output = self._output(destination_side)
        if output is None or destination.port <= 0 or destination.connection_held:
            raise ValueError("destination RTP leg is not ready")
        payload_type = int((output_format or destination.send_format).payload_type)
        if not 0 <= payload_type <= 127:
            raise ValueError("invalid destination RTP payload type")
        outgoing = data
        bootstrap = packet.payload_type == source.recv_format.payload_type and source.jpeg_raw_bootstrap
        if bootstrap and source.jpeg_parser is not None:
            if parse_jpeg_rtp_header(packet.payload).fragment_offset:
                raise ValueError("JPEG passthrough restart needs a first fragment")
            outgoing = source.jpeg_parser.bootstrap_rtp(data, packet)
        if payload_type != packet.payload_type:
            outgoing = bytes((outgoing[0], (outgoing[1] & 0x80) | payload_type)) + outgoing[2:]
        output.sendto(outgoing, (destination.host, int(destination.port)))
        if bootstrap:
            source.jpeg_raw_bootstrap = False
        if received:
            self._account_received(side, len(data))
        self._account_sent(destination_side, len(outgoing))
        self.forwarded += 1

    @staticmethod
    def _matches_staged_rtp(
        candidate: VideoRtpPeer,
        data: bytes,
        addr,
    ) -> bool:
        """Return whether RTP belongs only to the pending peer contract."""

        if not remote_can_send(candidate.video_format):
            return False
        if not candidate.accepts_rtp_source_host(str(addr[0])):
            return False
        try:
            packet = rtp.parse_packet(data)
        except ValueError:
            return False
        return _receive_mapping(candidate, packet.payload_type) is not None

    def handle_transcoded_rtp(self, source_side: str, data: bytes) -> None:
        _source, destination = self._peers(source_side)
        destination_side = "right" if source_side == "left" else "left"
        output = self._output(destination_side)
        try:
            if destination.connection_held or destination.port <= 0:
                raise ValueError("transcoded destination RTP leg is not ready")
            packet = rtp.parse_packet(data)
            if packet.payload_type != int(destination.send_format.payload_type):
                raise ValueError("unexpected transcoded RTP payload type")
            if destination.send_format.encoding == "H264":
                payload = encoder_h264_payload(packet.payload)
                if payload is not packet.payload:
                    data = rtp.build_packet(replace(packet, payload=payload))
            self._transcoded_ssrc[source_side] = packet.ssrc
            if output is None:
                raise ValueError("transcoded destination RTP transport is not ready")
            output.sendto(data, (destination.host, int(destination.port)))
        except (OSError, RuntimeError, ValueError) as err:
            self.dropped += 1
            _LOGGER.debug(
                "SIP transcoded video RTP drop side=%s: %s",
                source_side,
                err,
            )
            return
        if packet.marker:
            # A complete output frame from the existing FFmpeg consumer proves
            # its upstream decoder has recovered. A relay-only leg has no
            # decoder, buffer or implicit recovery train of its own.
            self._keyframe_requests.pop(source_side, None)
        self._account_sent(destination_side, len(data))
        self.transcoded_output_packets += 1
        self.forwarded += 1

    def handle_transcoded_rtcp(self, source_side: str, data: bytes) -> None:
        _source, destination = self._peers(source_side)
        destination_side = "right" if source_side == "left" else "left"
        output = self._output(destination_side, control=True)
        try:
            parse_compound(data)
            if output is None or destination.rtcp_port <= 0:
                raise ValueError("transcoded destination RTCP leg is not ready")
            output.sendto(data, (destination.rtcp_host, int(destination.rtcp_port)))
        except (OSError, RuntimeError, RtcpError, ValueError) as err:
            self.dropped += 1
            _LOGGER.debug(
                "SIP transcoded video RTCP drop side=%s: %s",
                source_side,
                err,
            )
            return
        self.transcoded_rtcp_packets += 1
        self.rtcp_forwarded += 1

    def handle_rtcp(self, side: str, data: bytes, addr) -> None:
        if is_stun_message(data):
            return
        source, destination = self._peers(side)
        destination_side = "right" if side == "left" else "left"
        output = self._output(destination_side, control=True)
        try:
            if destination.connection_held:
                self.drop_connection_hold += 1
                raise ValueError("destination RTCP connection is held")
            if not source.accepts_rtcp_source_host(str(addr[0])):
                raise ValueError("unexpected RTCP source host")
            packets = parse_compound(data)
            selected = []
            source_transcoded = self.transcodes_from(side)
            destination_transcoded = self.transcodes_from(destination_side)
            expected = (self._transcoded_ssrc.get(destination_side)
                        if destination_transcoded else destination.rx_ssrc)
            for packet in packets:
                payload, count = packet.payload, packet.fmt
                if packet.packet_type in {205, 206}:
                    if len(payload) < 8:
                        self.dropped += 1
                        continue
                    if packet.packet_type != 206 or count not in {1, 4}:
                        # Unsupported feedback does not invalidate reports or
                        # supported feedback in the same compound datagram.
                        self.transcode_rtcp_dropped += 1
                        continue
                    if ((count == 1 and len(payload) != 8)
                            or (count == 4 and (len(payload) < 16 or (len(payload) - 8) % 8))):
                        self.dropped += 1
                        continue
                    targets = (tuple(struct.unpack_from("!I", payload, offset)[0]
                        for offset in range(8, len(payload), 8))
                        if packet.packet_type == 206 and count == 4 else
                        (struct.unpack_from("!I", payload, 4)[0],))
                    if expected is not None and any(target != expected for target in targets):
                        self.dropped += 1
                        continue
                    if destination_transcoded:
                        # The encoder's output stream has a distinct SSRC and
                        # counters. It has periodic recovery, no live FFmpeg
                        # keyframe control. Only request upstream decoder repair.
                        if packet.packet_type == 206 and count in {1, 4}:
                            self.request_keyframe(destination_side)
                        self.transcode_rtcp_dropped += 1
                        continue
                elif packet.packet_type in {200, 201}:
                    base = 24 if packet.packet_type == 200 else 4
                    if len(payload) != base + count * 24:
                        self.dropped += 1
                        continue
                    blocks = []
                    for offset in range(base, len(payload), 24):
                        target = struct.unpack_from("!I", payload, offset)[0]
                        if expected is not None and target != expected:
                            self.dropped += 1
                            continue
                        if not destination_transcoded:
                            blocks.append(payload[offset:offset + 24])
                    if packet.packet_type == 200 and source_transcoded:
                        # Preserve any reports about the independent relayed
                        # direction without forwarding the input sender counts.
                        payload, count = payload[:4] + b"".join(blocks), len(blocks)
                        selected.append(struct.pack("!BBH", 0x80 | count, 201, len(payload) // 4) + payload)
                        continue
                    payload = payload[:base] + b"".join(blocks)
                    count = len(blocks)
                elif source_transcoded and packet.packet_type not in {202, 203}:
                    # Opaque sender-specific extensions describe the input
                    # stream. SDES/BYE still identify the preserved RR sender.
                    continue
                selected.append(struct.pack("!BBH", 0x80 | count, packet.packet_type,
                                             len(payload) // 4) + payload)
            if not selected:
                return
            data = b"".join(selected)
            source_port = int(addr[1])
            if (
                source.rtcp_source_port is not None
                and source_port != source.rtcp_source_port
            ):
                raise ValueError("unexpected RTCP source port")
            if source.rtcp_source_port is None:
                source.rtcp_source_port = source_port
            source.rtcp_host = str(addr[0])
            source.rtcp_port = source_port
            if output is None or destination.rtcp_port <= 0:
                raise ValueError("destination RTCP leg is not ready")
            output.sendto(data, (destination.rtcp_host, int(destination.rtcp_port)))
        except (OSError, RuntimeError, RtcpError, ValueError) as err:
            self.dropped += 1
            _LOGGER.debug("SIP video RTCP relay drop side=%s: %s", side, err)
            return
        self.rtcp_forwarded += 1

    def _account(self, side: str, received: int, sent: int) -> None:
        self._account_received(side, received)
        self._account_sent("right" if side == "left" else "left", sent)

    def _account_received(self, side: str, received: int) -> None:
        if side == "left":
            self.left_rx_packets += 1
            self.left_rx_bytes += int(received)
        else:
            self.right_rx_packets += 1
            self.right_rx_bytes += int(received)

    def _account_sent(self, side: str, sent: int) -> None:
        if side == "left":
            self.left_tx_packets += 1
            self.left_tx_bytes += int(sent)
        else:
            self.right_tx_packets += 1
            self.right_tx_bytes += int(sent)

    def snapshot(self) -> dict[str, Any]:
        return {
            "codec": self.left.video_format.encoding,
            "left_port": self.left_port,
            "right_port": self.right_port,
            "left_peer": f"{self.left.host}:{self.left.port}",
            "right_peer": f"{self.right.host}:{self.right.port}",
            "forwarded_packets": self.forwarded,
            "forwarded_rtcp_packets": self.rtcp_forwarded,
            "dropped_packets": self.dropped,
            "drop_connection_hold": self.drop_connection_hold,
            "left_connection_held": self.left.connection_held,
            "right_connection_held": self.right.connection_held,
            "left_send_format": self.left.send_format.wire_token(),
            "left_recv_format": self.left.recv_format.wire_token(),
            "right_send_format": self.right.send_format.wire_token(),
            "right_recv_format": self.right.recv_format.wire_token(),
            "left_rx_packets": self.left_rx_packets,
            "left_rx_bytes": self.left_rx_bytes,
            "left_tx_packets": self.left_tx_packets,
            "left_tx_bytes": self.left_tx_bytes,
            "right_rx_packets": self.right_rx_packets,
            "right_rx_bytes": self.right_rx_bytes,
            "right_tx_packets": self.right_tx_packets,
            "right_tx_bytes": self.right_tx_bytes,
            "transcoding": self.transcoding,
            "transcode_directions": sorted(self._transcode.directions),
            "transcoded_input_packets": self.transcoded_input_packets,
            "transcoded_output_packets": self.transcoded_output_packets,
            "transcoded_rtcp_packets": self.transcoded_rtcp_packets,
            "transcode_rtcp_dropped": self.transcode_rtcp_dropped,
            "transcode_startup_buffered": self.transcode_startup_buffered,
            "transcode_startup_dropped": self.transcode_startup_dropped,
            "rtp_drop_reasons": dict(sorted(self.rtp_drop_reasons.items())),
            "transcoder_status": {
                side: {
                    "ready": transcoder.ready,
                    "returncode": (
                        transcoder.process.returncode
                        if transcoder.process is not None
                        else None
                    ),
                    "stderr_tail": list(transcoder.stderr_tail),
                }
                for side, transcoder in sorted(self._transcode.transcoders.items())
            },
            "ignored_after_stop": self.ignored_after_stop,
        }
