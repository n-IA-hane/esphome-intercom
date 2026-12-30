# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One SIP audio leg's RTP, codec, DTMF and RTCP state.

Connections consume encoded packets or PCM. They never own the socket, codec
objects, receive sequence window or sender clock. PCM keeps the negotiated
leg format; only a consumer which requests another format incurs conversion.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import partial
import logging
import time
from typing import TYPE_CHECKING, Protocol

from ...core import rtp
from ...core.task_runtime import create_deferred_task
from ...core.media.connection import PortMedia
from ...core.audio_format import AudioFormat
from ...core.audio_pcm import PcmFrameConverter
from ...core.media.audio_contract import LocalAudioContract
from ...core.rtp_payload import RtpPayloadEncoder
from ...core.sdp_types import RtpPcmFormat
from .audio_contract import audio_contract_from_negotiated, invite_with_audio
from .sip_client_types import SipDialog
from .sip_server_state import SipInvite
from ...core.media.rtp_audio_receiver import RtpAudioReceiver
from ...pbx.bridge.media_leg import MediaAttachment, StaleMediaConnection
from .media_stream import MediaStream

if TYPE_CHECKING:
    from .audio_rtcp import AudioRtcpSession
    from ...core.dtmf import RtpDtmfDecoder, RtpDtmfReport
    from .dialog_signaling import LegMediaSignaling, MediaStrategy

type SipAudioContractInput = LocalAudioContract | SipDialog | SipInvite

_LOGGER = logging.getLogger(__name__)
_INITIAL_RECEIVE_PACKETS = 32
_INITIAL_RECEIVE_BYTES = 128 * 1024
_INITIAL_RECEIVE_MS = 200


def _consumer_converter(source: AudioFormat, target: AudioFormat) -> PcmFrameConverter:
    # Packet-time preference is not a minimum receive duration. A wider
    # accepted native codec can produce a shorter valid packet, and a 20 ms
    # consumer must not wait for a 40 ms preferred wire quantum to hear it.
    if not PcmFrameConverter.same_pcm_format(source, target):
        source = replace(source, frame_ms=min(source.frame_ms, target.frame_ms))
    return PcmFrameConverter(source, target)


@dataclass(eq=False, slots=True)
class AudioAttachment:
    leg: AudioMediaLeg
    owner: object
    generation: int
    pcm_format: AudioFormat
    on_pcm: Callable[[bytes, AudioFormat], None] | None = None
    # Direct copies return True, PCM consumers return False. Reframing
    # returns a consumer that needs the receiver's existing reorder window.
    on_packet: Callable[[AudioMediaLeg, rtp.RtpPacket, RtpPcmFormat, bool], bool | Callable[[], bool | None]] | None = None
    on_dtmf: Callable[[RtpDtmfReport], None] | None = None
    on_discontinuity: Callable[[], None] | None = None
    converter: PcmFrameConverter | None = None
    native_pcm: bool = False
    variable_pcm: bool = False
    native_pending: bytearray = field(default_factory=bytearray)
    signaling: MediaStrategy | None = None
    awaiting_consumer: bool = False
    restored: asyncio.Event | None = field(default=None, kw_only=True, repr=False)

    @property
    def current(self) -> bool:
        return not self.leg.closed and self.leg.attachment is self

    def deliver_dtmf(self, report: RtpDtmfReport) -> None:
        if not self.current or self.awaiting_consumer:
            return
        handler = self.on_dtmf or getattr(self.signaling, "on_rtp_dtmf", None)
        if handler is not None:
            handler(report)

    def detach(self) -> bool:
        if not self.current:
            return False
        self.leg.attachment = None
        self.leg.connection_generation += 1
        if self.leg.control is not None:
            self.leg.control.changed()
        return True

    def restore_previous(self, previous: AudioAttachment | None) -> bool:
        if not self.current:
            return False
        if previous is not None and previous.leg is not self.leg:
            raise ValueError("A rollback cannot attach a different audio leg")
        self.leg.attachment = previous
        self.leg.connection_generation += 1
        if previous is not None and previous.restored is not None:
            previous.restored.set()
        return True


@dataclass(slots=True)
class PreparedAudioAttachment:
    leg: AudioMediaLeg
    previous: AudioAttachment | None
    generation: int
    media_generation: int
    attachment: AudioAttachment
    committed: bool = False
    media_update: PreparedAudioRevision | None = None
    previous_tx_converter: PcmFrameConverter | None = None
    previous_tx_frames: deque[bytes] = field(default_factory=deque)
    previous_tx_inputs: deque[tuple[bytearray, AudioFormat]] = field(default_factory=deque)
    previous_tx_duration: Fraction = Fraction(0)
    rollback_converter: PcmFrameConverter | None = None

    def validate(self) -> None:
        self.leg.stream.validate_binding()
        if (self.committed or self.leg.closed or self.leg.stream.quiesced
                or self.leg.attachment is not self.previous
                or self.leg.connection_generation != self.generation
                or self.leg.media_generation != self.media_generation):
            raise StaleMediaConnection("Audio connection changed during preparation")
        if self.media_update is not None:
            self.media_update.validate()

    @property
    def stream(self) -> AudioMediaLeg:
        return self.leg

    def commit(self, *, flush: bool = True) -> AudioAttachment:
        from ...core.transactions import on_rollback

        self.validate()
        self.previous_tx_converter = self.leg.tx_converter
        self.previous_tx_frames = self.leg.tx_frames
        self.previous_tx_inputs = self.leg.tx_inputs
        self.previous_tx_duration = self.leg.tx_native_duration
        if self.media_update is not None:
            self.media_update.publish_attachment(self.attachment, self.attachment.converter)
        self.leg.attachment = self.attachment
        self.leg.connection_generation += 1
        self.leg.reset_pcm_input()
        self.committed = True
        on_rollback(self.restore_previous)
        if self.leg.control is not None:
            self.leg.control.changed()
        if flush:
            self.finish()
            self.leg.flush_pending()
        return self.attachment

    @property
    def reversible(self) -> bool:
        return self.media_update is not None and self.media_update.reversible

    def finish(self) -> None:
        if self.media_update is not None:
            self.media_update.finish()

    def restore_previous(self) -> bool:
        if not self.attachment.restore_previous(self.previous):
            return False
        self.committed = False
        if self.media_update is None or self.media_update.reversible:
            self.leg.tx_converter = self.previous_tx_converter
            self.leg.tx_frames = self.previous_tx_frames
            self.leg.tx_inputs = self.previous_tx_inputs
            self.leg.tx_native_duration = self.previous_tx_duration
        elif self.previous is not None:
            # A SIP-accepted contract survives a route rollback. Its previous
            # consumer therefore resumes with the already staged new format.
            self.previous.converter = self.rollback_converter
            self.previous.native_pending.clear()
            if self.previous.native_pcm:
                self.previous.pcm_format = self.leg.receiver.output_pcm
            self.leg.reset_pcm_input()
        return True


class PreparedAudioRevision(Protocol):
    """Complete technical revision consumed by one prepared audio attachment."""

    @property
    def leg(self) -> AudioMediaLeg:
        """The exact physical audio owner."""
        ...

    @property
    def receiver(self) -> RtpAudioReceiver:
        """The staged receive codec and its actual PCM format."""
        ...

    @property
    def reversible(self) -> bool:
        """Whether publication is an untransmitted proposal."""
        ...

    def validate(self) -> None:
        """Check the exact previous permanent port and contract."""
        ...

    def publish_attachment(
        self, attachment: AudioAttachment | None, converter: PcmFrameConverter | None,
    ) -> None:
        """Apply the full staged contract to the selected consumer."""
        ...

    def finish(self) -> None:
        """Finish the attachment without selecting another media contract."""
        ...


def _allows_send(contract: LocalAudioContract) -> bool:
    return (contract.local_audio_direction in {"sendrecv", "sendonly"}
        and not contract.remote_audio_connection_held)


def _new_encoder(contract: LocalAudioContract, stream: MediaStream) -> RtpPayloadEncoder:
    return RtpPayloadEncoder(contract.send_format, send_formats=contract.send_formats,
        match_received_codec=contract.match_received_codec, enabled=_allows_send(contract),
        owns_codec=stream.engine is None)


def _attachment_converter(receiver: RtpAudioReceiver, attachment: AudioAttachment | None) -> PcmFrameConverter | None:
    if (attachment is None or attachment.on_pcm is None or attachment.native_pcm
            or attachment.leg.stream.engine is not None):
        return None
    return _consumer_converter(receiver.output_pcm, attachment.pcm_format)


class PreparedAudioUpdate:
    """All fallible codec work precedes publication of an accepted revision."""

    def __init__(
        self, leg: AudioMediaLeg, negotiated: SipAudioContractInput, *,
        reversible: bool = False, defer_retirement: bool = False,
    ) -> None:
        contract = audio_contract_from_negotiated(negotiated)
        leg.validate_internal_contract(contract)
        self.leg, self.previous, self.contract = leg, leg.contract, contract
        self.generation = leg.media_generation
        self.reversible = reversible
        self.defer_retirement = defer_retirement
        self._retiring_receiver: RtpAudioReceiver | None = None
        self._retiring_encoder: RtpPayloadEncoder | None = None
        self._retired = False
        self.applied = False
        self.discarded = False
        self.notified = False
        receive_same = (contract.recv_format == leg.contract.recv_format
            and contract.recv_formats == leg.contract.recv_formats)
        self.receiver = leg.receiver if receive_same else RtpAudioReceiver(contract.recv_format,
            contract.recv_formats, previous=leg.receiver,
            receive_state=leg.receiver.receive_state)
        encoder: RtpPayloadEncoder | None = None
        try:
            send_same = (_allows_send(contract) == _allows_send(leg.contract)
                and contract.send_format == leg.contract.send_format
                and contract.send_formats == leg.contract.send_formats
                and contract.match_received_codec == leg.contract.match_received_codec)
            encoder = leg.encoder if send_same else _new_encoder(contract, leg.stream)
            self.encoder = encoder
            self.dtmf = (leg.dtmf_decoder if receive_same
                and contract.receive_events() == leg.contract.receive_events()
                else leg._new_dtmf(contract, self.receiver))
            self.rtcp = leg._prepare_rtcp(contract)
            attachment = leg.attachment
            self.connection = attachment
            self.converter = _attachment_converter(self.receiver, attachment)
        except BaseException:
            if self.receiver is not leg.receiver:
                self.receiver.close()
            if encoder is not None and encoder is not leg.encoder:
                encoder.close()
            raise

    def validate(self) -> None:
        self.leg.stream.validate_binding()
        if (self.discarded or self.applied or self.leg.closed
                or self.leg.media_generation != self.generation
                or self.leg.contract is not self.previous):
            raise StaleMediaConnection("The accepted audio revision became stale")
        attachment = self.leg.attachment
        if attachment is not self.connection:
            # A SIP revision belongs to its leg, even when PBX policy selected
            # another consumer during preparation. Stage that consumer's
            # conversion before any signaling or media publication begins.
            converter = _attachment_converter(self.receiver, attachment)
            self.connection, self.converter = attachment, converter

    def __call__(self) -> None:
        self.commit()

    def guarded[Result](
        self, publish: Callable[[], Awaitable[Result]],
    ) -> Callable[[], Awaitable[Result]]:
        """Fence accepted publication behind the leg's in-flight DTMF event.

        The callback revalidates its signaling and connection ownership after
        acquiring the same lock used through the event's terminal repeats.
        """
        async def commit_guarded() -> Result:
            async with self.leg._dtmf_lock:
                self.validate()
                return await publish()
        return commit_guarded

    async def async_commit(self) -> None:
        async def publish() -> None:
            self.commit()
        await self.guarded(publish)()

    def commit(self, *, notify: bool = True) -> None:
        self.validate()
        self.publish_attachment(self.connection, self.converter)
        if notify:
            self.finish()

    def publish_attachment(
        self, attachment: AudioAttachment | None, converter: PcmFrameConverter | None,
    ) -> None:
        """Publish a fully staged contract without calling a consumer."""
        leg = self.leg
        previous_receiver, previous_encoder = leg.receiver, leg.encoder
        previous_dtmf = leg.dtmf_decoder
        if self.reversible:
            from ...core.transactions import current_journal, on_rollback, preserve
            if current_journal() is None:
                raise RuntimeError("An untransmitted audio proposal requires a publication journal")
            preserve(self, "applied", "notified")
            preserve(leg, "contract", "receiver", "encoder", "dtmf_decoder", "media_generation",
                "remote_host", "remote_port", "_learning", "tx_converter", "tx_frames", "tx_inputs", "tx_native_duration",
                "_initial_receive", "_initial_packets", "_initial_packet_bytes", "_initial_packet_ms")
            preserve(leg.stream, "media_generation")
            preserve(leg.sender, "sequence", "timestamp", "ssrc", "clock_rate")
            leg._initial_packets = deque(leg._initial_packets)

            def discard_proposal() -> None:
                if self.receiver is not previous_receiver:
                    self.receiver.close()
                if self.encoder is not previous_encoder:
                    self.encoder.close()
                self.discarded = True

            on_rollback(discard_proposal)
        reset_peer = (leg.contract.remote_rtp_host != self.contract.remote_rtp_host
            or leg.contract.remote_rtp_port != self.contract.remote_rtp_port
            or leg.contract.audio_source_hint != self.contract.audio_source_hint)
        leg.contract = self.contract
        leg.receiver, leg.encoder, leg.dtmf_decoder = self.receiver, self.encoder, self.dtmf
        if (reset_peer or previous_receiver is not self.receiver or previous_dtmf is not self.dtmf
                or not leg.can_receive):
            leg._clear_initial_receive()
        leg.media_generation += 1
        leg.stream.media_generation = leg.media_generation
        if reset_peer:
            leg._learning = _SymmetricAudioSource() if self.contract.audio_source_hint else None
            leg.remote_host, leg.remote_port = self.contract.remote_rtp_host, int(self.contract.remote_rtp_port)
        if attachment is not None:
            attachment.converter = converter
            attachment.native_pending.clear()
            if attachment.native_pcm:
                attachment.pcm_format = self.receiver.output_pcm
        leg.reset_pcm_input()
        leg._bind_receiver()
        leg.sender.use_clock_rate(leg.encoder.fmt.rtp_clock_rate)
        self._retiring_receiver = previous_receiver if previous_receiver is not self.receiver else None
        self._retiring_encoder = previous_encoder if previous_encoder is not self.encoder else None
        if self._retiring_receiver is not None and not self.reversible:
            # The accepted receiver owns every subsequent delivery, including
            # shared recording taps. Drain predecessor codecs after the PBX
            # commit, but revoke its queued reorder callback synchronously.
            self._retiring_receiver.quiesce()

        def finish_contract() -> None:
            leg._update_rtcp(self.rtcp)
            if leg.control is not None:
                leg.control.changed()
            if not self.defer_retirement:
                self.retire()

        if self.reversible:
            from ...core.transactions import after_commit
            after_commit(finish_contract)
        else:
            finish_contract()
        self.applied = True

    def retire(self) -> None:
        """Close only this revision's captured predecessors, at most once."""
        if self._retired:
            return
        self._retired = True
        failures = []
        for resource in (self._retiring_receiver, self._retiring_encoder):
            if resource is not None:
                try:
                    resource.close()
                except BaseException as error:
                    failures.append(error)
        if failures:
            raise BaseExceptionGroup("Accepted audio codec retirement failed", failures)

    def finish(self) -> None:
        """Notify only after every connection token has become current."""
        if not self.applied or self.notified:
            return
        self.notified = True
        if self.reversible:
            from ...core.transactions import after_commit
            after_commit(self._notify_revision)
        else:
            self._notify_revision()

    def _notify_revision(self) -> None:
        leg = self.leg
        if leg.contract is not self.contract:
            return
        leg._discontinuity(reset_converter=False)
        for callback in tuple(leg._revision_listeners):
            try:
                callback()
            except Exception:
                _LOGGER.debug("Accepted audio revision observer failed", exc_info=True)

    def discard(self) -> None:
        if self.applied and self.defer_retirement:
            # A failed owner publication cannot restore a peer-accepted SDP.
            # It still owes drain of the codecs replaced by that answer.
            self.retire()
        if not self.discarded and not self.applied:
            if self.receiver is not self.leg.receiver:
                self.receiver.close()
            if self.encoder is not self.leg.encoder:
                self.encoder.close()
        self.discarded = True


@dataclass(slots=True)
class _SymmetricAudioSource:
    """Learn a missing IPv4 tuple only from a contiguous negotiated RTP stream."""

    candidate: tuple[str, int, int] | None = None
    sequence: int = 0
    timestamp: int = 0
    count: int = 0
    locked: tuple[str, int] | None = None

    def observe(self, addr, packet, rate):
        candidate = (addr[0], addr[1], packet.ssrc)
        if (self.candidate == candidate and packet.sequence == (self.sequence + 1) & 0xFFFF
                and 0 < (packet.timestamp - self.timestamp) & 0xFFFFFFFF <= rate):
            self.count += 1
        else:
            self.candidate, self.count = candidate, 1
        self.sequence, self.timestamp = packet.sequence, packet.timestamp
        return self.count >= 3


class AudioMediaLeg:
    """An audio transport whose lifetime is exactly its signaling leg."""

    native_media = PortMedia.RTP
    burst_capture = False
    paced_output = True

    def __init__(
        self, negotiated: SipAudioContractInput, stream: MediaStream, *,
        sender: rtp.AudioRtpSenderState | None = None,
        internal_peer: tuple[str, int] | None = None,
    ) -> None:
        contract = audio_contract_from_negotiated(negotiated)
        if "audio_leg" in stream.state:
            raise RuntimeError("The stream already owns an audio leg")
        self.control = None
        self.nat_traversal = False
        self.contract, self.stream = contract, stream
        # Local adapters have a known permanent counterpart. External SIP legs
        # intentionally retain symmetric RTP, even when their address is local.
        self.internal_peer = ((str(internal_peer[0]), int(internal_peer[1]))
            if internal_peer is not None else None)
        self.validate_internal_contract(contract)
        self.sender = sender or rtp.AudioRtpSenderState.create()
        self.receiver = RtpAudioReceiver(contract.recv_format,
            contract.recv_formats)
        encoder: RtpPayloadEncoder | None = None
        try:
            encoder = _new_encoder(contract, stream)
            self.encoder = encoder
            self.dtmf_decoder = self._new_dtmf(contract, self.receiver)
        except BaseException:
            self.receiver.close()
            if encoder is not None:
                encoder.close()
            raise
        self._learning = _SymmetricAudioSource() if contract.audio_source_hint else None
        self.remote_host, self.remote_port = contract.remote_rtp_host, int(contract.remote_rtp_port)
        self.attachment: AudioAttachment | None = None
        self.signaling: LegMediaSignaling | None = None
        self.connection_generation = self.media_generation = 0
        self.discontinuity_generation = 0
        self.tx_converter: PcmFrameConverter | None = None
        self.tx_frames: deque[bytes] = deque()
        self.tx_inputs: deque[tuple[bytearray, AudioFormat]] = deque()
        self.reset_pcm_input()
        self._dtmf_source: rtp.AudioRtpSenderState | None = None
        self._dtmf_lock = asyncio.Lock()
        self._dtmf_tasks: set[asyncio.Task[bool]] = set()
        self._revision_listeners: set[Callable[[], None]] = set()
        self._decode_error_listeners: set[Callable[[str], None]] = set()
        self.rtcp: AudioRtcpSession | None = None
        self.last_peer_media = 0.0
        self._reports_started = False
        self._wire_attachment: MediaAttachment | None = None
        self._initial_receive = True
        self._initial_packets = deque()
        self._initial_packet_bytes = 0
        self._initial_packet_ms = 0.0
        self.counters = dict(rtp_rx=0, rtp_tx=0, rtp_rx_bytes=0, rtp_tx_bytes=0,
            drop_addr=0, drop_rtcp_addr=0, drop_payload=0, drop_payload_size=0,
            drop_sequence=0, drop_direction=0, dtmf_rx=0, decode_error=0,
            tx_suppressed=0, tx_error=0)
        self._bind_receiver()
        stream.state["audio_leg"] = self
        stream.add_resource("audio-codecs", self, self._close_codecs)

    def validate_internal_contract(self, contract: LocalAudioContract) -> None:
        if self.internal_peer is None:
            return
        host, port = self.internal_peer
        if ((contract.remote_rtp_host, int(contract.remote_rtp_port)) != (host, port)
                or (contract.remote_audio_rtcp_host or host,
                    int(contract.remote_audio_rtcp_port or port + 1)) != (host, port + 1)):
            raise ValueError("An internal media adapter cannot change its permanent peer")

    @property
    def local_port(self) -> int:
        return self.stream.local_port

    @property
    def transport(self):
        return self.stream.rtp_transport

    @property
    def closed(self) -> bool:
        return self.stream.closed

    @property
    def can_receive(self) -> bool:
        return (not self.closed and not self.stream.quiesced
            and self.contract.local_audio_direction in {"sendrecv", "recvonly"})

    @property
    def can_send(self) -> bool:
        return not self.closed and not self.stream.quiesced and _allows_send(self.contract)

    @property
    def rx_packets(self):
        return self.counters["rtp_rx"]

    @property
    def tx_packets(self):
        return self.counters["rtp_tx"]

    @property
    def rx_suppressed(self):
        return self.counters["drop_direction"]

    @property
    def connection_held(self):
        return self.contract.remote_audio_connection_held

    @staticmethod
    def _new_dtmf(contract: LocalAudioContract, receiver: RtpAudioReceiver) -> RtpDtmfDecoder | None:
        from ...core.dtmf import RtpDtmfDecoder
        formats = contract.receive_events()
        return RtpDtmfDecoder(formats, audio_receiver=receiver) if formats else None

    def _bind_receiver(self) -> None:
        self.receiver.set_reorder_callback(self._deferred_pcm, self._decode_error)

    def _decode_error(self, _error: Exception) -> None:
        self.counters["decode_error"] += 1
        for callback in tuple(self._decode_error_listeners):
            try:
                callback("decode_error")
            except Exception:
                _LOGGER.debug("Audio error observer failed", exc_info=True)

    def observe_pcm(
        self, callback: Callable[[bytes, AudioFormat], None],
        on_error: Callable[[str], None] | None = None,
    ) -> Callable[[], None]:
        """Tap the permanent native decoder, including delayed decode errors."""
        enable = not self.receiver.has_pcm_observers

        def deliver(pcm, fmt):
            try:
                callback(pcm, fmt)
            except Exception:
                # The receiver removes failed taps locally. The remote decoder
                # must also stop producing PCM when the last recorder fails.
                remove()
                raise

        remove_pcm = self.receiver.add_pcm_observer(deliver if self.stream.engine is not None else callback)
        if enable and self.control is not None:
            self.control.post("observe", True)
        if on_error is not None:
            self._decode_error_listeners.add(on_error)

        def remove() -> None:
            nonlocal remove_pcm
            if remove_pcm is None:
                return
            remove_pcm()
            remove_pcm = None
            if self.control is not None and not self.receiver.has_pcm_observers:
                self.control.post("observe", False)
            if on_error is not None:
                self._decode_error_listeners.discard(on_error)
        return remove

    async def start(self, *, reporting: bool = True) -> None:
        enable = reporting and not self._reports_started
        self._reports_started = self._reports_started or reporting
        await self.stream.start()
        if self.control is not None:
            if enable:
                self.control.post("reports")
            return
        if self._wire_attachment is None:
            self._wire_attachment = self.stream.prepare_consumer(
                self, self.receive_rtp, self.receive_rtcp).commit()
        self._update_rtcp()

    def enable_reports(self) -> None:
        self._reports_started = True
        if self.control is not None:
            self.control.post("reports")
            return
        self._update_rtcp()

    def _prepare_rtcp(self, contract: LocalAudioContract) -> AudioRtcpSession | None:
        if self.stream.engine is not None:
            return None
        interval = contract.audio_rtcp_min_interval
        if self.rtcp is None and interval > 0:
            from .audio_rtcp import AudioRtcpSession
            return AudioRtcpSession(local_port=self.local_port + 1,
                remote_host=contract.remote_audio_rtcp_host or contract.remote_rtp_host,
                remote_port=contract.remote_audio_rtcp_port or int(contract.remote_rtp_port) + 1,
                local_ssrc=self.sender.ssrc, clock_rate=contract.send_format.rtp_clock_rate,
                minimum_interval=interval)
        return None

    def _update_rtcp(self, prepared: AudioRtcpSession | None = None) -> None:
        contract = self.contract
        interval = contract.audio_rtcp_min_interval
        allowed = bool(self._reports_started and contract.audio_rtcp_allowed and interval > 0)
        if self.rtcp is None:
            self.rtcp = prepared or self._prepare_rtcp(contract)
        if self.rtcp is not None:
            self.rtcp.transport = self.stream.rtcp_transport
            self.rtcp.bound_socket = self.stream.rtcp_socket
            self.stream.add_resource("audio-rtcp", self.rtcp, self.rtcp.close)
            # Retain a confirmed NAT path across a refresh of the same pair.
            # A new RTP address or port resets the leg to its advertised tuple.
            if not (contract.symmetric_rtcp and self.rtcp.remote_host == self.remote_host == contract.source_host):
                self.rtcp.remote_host = contract.remote_audio_rtcp_host or self.remote_host
                self.rtcp.remote_port = contract.remote_audio_rtcp_port or self.remote_port + 1
            if interval > 0:
                self.rtcp.minimum_interval = interval
            self.rtcp.update_sender(self.sender.ssrc, self.encoder.fmt.rtp_clock_rate)
            if self._learning is not None:
                allowed = allowed and self._learning.locked is not None
                if self._learning.locked is not None:
                    self.rtcp.remote_host = self._learning.locked[0]
                    self.rtcp.remote_port = min(self._learning.locked[1] + 1, 65535)
            self.rtcp.set_reporting_allowed(allowed)

    def _use_audio_clock(self, clock_rate):
        changed = self.sender.use_clock_rate(clock_rate)
        if self.rtcp is not None:
            self.rtcp.update_sender(self.sender.ssrc, clock_rate)
        return changed

    def prepare_consumer(self, owner, *, on_pcm=None, pcm_format=None,
                         on_packet=None, on_dtmf=None, on_discontinuity=None,
                         native_pcm=False, media_update=None, variable_pcm=False, restored=None):
        if self.closed or self.stream.quiesced:
            raise StaleMediaConnection("The audio leg has ended")
        receiver = self.receiver
        if media_update is not None:
            if media_update.leg is not self:
                raise ValueError("An accepted revision belongs to another audio leg")
            media_update.validate()
            receiver = media_update.receiver
        selected = pcm_format or receiver.output_pcm
        attachment = AudioAttachment(self, owner, self.connection_generation + 1,
            selected, on_pcm=on_pcm, on_packet=on_packet, on_dtmf=on_dtmf,
            on_discontinuity=on_discontinuity,
            native_pcm=native_pcm, variable_pcm=variable_pcm, restored=restored)
        attachment.converter = _attachment_converter(receiver, attachment)
        if self.signaling is not None:
            attachment.signaling = self.signaling.initial
        previous = self.attachment
        rollback_converter = _attachment_converter(receiver, previous) if media_update is not None else None
        return PreparedAudioAttachment(self, previous,
            self.connection_generation, self.media_generation, attachment,
            media_update=media_update, rollback_converter=rollback_converter)

    def application_source_revision(
        self, source: SipInvite | LocalAudioContract, previous: LocalAudioContract | None,
    ) -> tuple[SipInvite | LocalAudioContract, LocalAudioContract]:
        """Overlay only this leg's installed audio on the application's retained source."""
        accepted = self.contract
        if accepted is previous:
            return source, accepted
        if isinstance(source, SipInvite):
            return invite_with_audio(source, accepted), accepted
        if isinstance(source, LocalAudioContract):
            return source.with_audio(accepted, call_id=source.call_id), accepted
        raise TypeError("An application needs its accepted SIP or physical source contract")

    def prepare_application_consumer(self, owner, *, make_signaling: Callable[[], object], **kwargs):
        """Install the application's offer policy on the same token that receives PCM."""
        from .dialog_signaling import MediaStrategy
        strategy = make_signaling()
        if not isinstance(strategy, MediaStrategy):
            raise TypeError("An application on a SIP audio leg requires a media strategy")
        prepared = self.prepare_consumer(owner, **kwargs)
        prepared.attachment.signaling = strategy
        return prepared

    @property
    def output_format(self):
        """PCM quantum accepted by the permanent port's outgoing encoder."""
        return self.encoder.input_format

    def connect_pcm(self, owner, on_pcm, pcm_format=None, on_dtmf=None, on_discontinuity=None):
        """Connect a PCM consumer; callbacks receive (bytes, AudioFormat)."""
        return self.prepare_consumer(owner, on_pcm=on_pcm, pcm_format=pcm_format,
            on_dtmf=on_dtmf, on_discontinuity=on_discontinuity).commit()

    def flush_pending(self) -> None:
        """Deliver admitted startup media after every connection token is live.

        Admission, source learning, RTCP and event decoding have already run.
        The first consumer gets these packets once; a later disconnected leg
        never records a conversation to replay into a new route.
        """
        attachment = self.attachment
        if (not self._initial_receive or attachment is None or not attachment.current
                or attachment.awaiting_consumer):
            return
        self._initial_receive = False
        pending, self._initial_packets = self._initial_packets, deque()
        self._initial_packet_bytes = 0
        self._initial_packet_ms = 0.0
        while pending and attachment.current and self.can_receive:
            kind, value, fmt, changed, _size, _duration = pending.popleft()
            if kind == "dtmf":
                attachment.deliver_dtmf(value)
            else:
                self._deliver_admitted_packet(value, fmt, changed)

    def _clear_initial_receive(self) -> None:
        self._initial_packets.clear()
        self._initial_packet_bytes = 0
        self._initial_packet_ms = 0.0

    def _queue_initial_receive(self, kind, value, fmt=None, changed=False, *, size=0, duration=0):
        self._initial_packets.append((kind, value, fmt, changed, size, duration))
        self._initial_packet_bytes += size
        self._initial_packet_ms += duration
        while (len(self._initial_packets) > _INITIAL_RECEIVE_PACKETS
                or self._initial_packet_bytes > _INITIAL_RECEIVE_BYTES
                or len(self._initial_packets) > 1 and self._initial_packet_ms > _INITIAL_RECEIVE_MS):
            *_, size, duration = self._initial_packets.popleft()
            self._initial_packet_bytes -= size
            self._initial_packet_ms -= duration

    def _discontinuity(self, *, reset_converter: bool = True) -> None:
        self.discontinuity_generation += 1
        attachment = self.attachment
        if attachment is None:
            return
        attachment.native_pending.clear()
        if reset_converter:
            attachment.converter = _attachment_converter(self.receiver, attachment)
        if attachment.on_discontinuity is not None:
            try:
                attachment.on_discontinuity()
            except Exception:
                _LOGGER.debug("Audio discontinuity observer failed", exc_info=True)

    def take_comfort_noise_pcm(self):
        """Continue a SID period in the current consumer's requested format."""
        attachment = self.attachment
        if attachment is None or attachment.on_pcm is None or self.closed:
            return []
        return [pcm for frame in self.receiver.take_comfort_noise(native_frames=True)
                for pcm, _format in self._consumer_pcm(attachment, frame.pcm, frame.format)]

    def tick_pcm(self):
        attachment = self.attachment
        for frame in self.take_comfort_noise_pcm():
            if attachment is not None and attachment.current and attachment.on_pcm is not None:
                attachment.on_pcm(frame, attachment.pcm_format)

    @property
    def input_format(self):
        return self.receiver.output_pcm

    def prepare_media_update(
        self, contract: SipAudioContractInput, *,
        reversible: bool = False, defer_retirement: bool = False,
    ) -> PreparedAudioUpdate:
        if self.closed or self.stream.quiesced:
            raise StaleMediaConnection("The audio leg has ended")
        return PreparedAudioUpdate(self, contract, reversible=reversible,
            defer_retirement=defer_retirement)

    def observe_revision(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._revision_listeners.add(callback)
        return lambda: self._revision_listeners.discard(callback)

    def receive_rtcp(self, data, addr):
        if self.internal_peer is not None:
            host, port = self.internal_peer
            if (str(addr[0]), int(addr[1])) != (host, port + 1):
                self.counters["drop_rtcp_addr"] += 1
                return
        if self.rtcp is not None:
            previous = self.rtcp.reports_received
            if self._learning is None:
                self.rtcp.datagram_received(data, addr, symmetric=(
                    self.contract.symmetric_rtcp and self.rtcp.remote_host == self.contract.source_host))
            elif self._learning.locked is not None and addr[0] == self._learning.locked[0]:
                self.rtcp.datagram_received(data, addr)
                if self.rtcp.reports_received != previous:
                    self.rtcp.remote_port = int(addr[1])
            if self.rtcp.reports_received != previous:
                self.last_peer_media = time.monotonic()

    def receive_rtp(self, data, addr):
        from ...core.sip_stun import is_stun_message
        if is_stun_message(data):
            return
        try:
            self._receive_rtp(data, addr)
        except Exception as error:
            self._decode_error(error)
            _LOGGER.debug("Invalid audio RTP on leg port=%s", self.local_port, exc_info=True)

    def _receive_rtp(self, data, addr):
        if self.closed:
            return
        if self.internal_peer is not None and (str(addr[0]), int(addr[1])) != self.internal_peer:
            self.counters["drop_addr"] += 1
            return
        if not self.can_receive:
            self.counters["drop_direction"] += 1
            return
        contract = self.contract
        learning = self._learning
        if learning is not None:
            allowed = (addr == learning.locked if learning.locked is not None
                       else str(addr[0]) in (contract.audio_source_hint, contract.source_host))
            if not allowed:
                self.counters["drop_addr"] += 1
                return
        elif not rtp.accepts_source_host(str(addr[0]), current_host=self.remote_host,
                advertised_host=contract.remote_rtp_host, signaling_host=contract.source_host):
            self.counters["drop_addr"] += 1
            return
        packet = rtp.parse_packet(data)
        if self.dtmf_decoder is not None and self.dtmf_decoder.accepts(packet.payload_type):
            if learning is not None and learning.locked is None:
                return
            report = self.dtmf_decoder.decode_report(data)
            from ...core.dtmf import observe_validated_event
            observe_validated_event(self.rtcp, self.dtmf_decoder)
            if report is not None:
                self.last_peer_media = time.monotonic()
                if report.shared_audio:
                    if report.source_changed:
                        self._clear_initial_receive()
                        self.receiver.reset_source()
                        self._discontinuity()
                    self.remote_host, self.remote_port = str(addr[0]), int(addr[1])
                if report.first:
                    self.counters["dtmf_rx"] += 1
                attachment = self.attachment
                if report.shared_audio:
                    deliver = None
                    if attachment is not None and attachment.on_packet and not attachment.awaiting_consumer:
                        deliver = partial(attachment.deliver_dtmf, report)
                    if self.receiver.observe_non_audio_sequence(packet.sequence, deliver):
                        return
                if attachment is not None and not attachment.awaiting_consumer:
                    attachment.deliver_dtmf(report)
                elif (attachment is None or attachment.awaiting_consumer) and self._initial_receive:
                    self._queue_initial_receive("dtmf", report, size=len(data))
            return
        fmt = self.receiver.format_for(packet.payload_type)
        if fmt is None:
            self.counters["drop_payload"] += 1
            return
        try:
            packet = rtp.validated_audio_packet(packet, fmt)
        except rtp.RtpError:
            self.counters["drop_payload_size"] += 1
            self.counters["decode_error"] += 1
            return
        if (learning is not None and learning.locked is None
                and not learning.observe(addr, packet, fmt.rtp_clock_rate)):
            return
        state = self.receiver.receive_state
        accepted = state.admit(packet, clock_rate=fmt.rtp_clock_rate)
        if state.last_packet_valid and self.rtcp is not None:
            self.rtcp.observe_receive(packet, clock_rate=fmt.rtp_clock_rate, source=addr)
        if not accepted:
            self.counters["drop_sequence"] += 1
            return
        if learning is not None and learning.locked is None:
            learning.locked = (str(addr[0]), int(addr[1]))
            if self.rtcp is not None:
                self._update_rtcp()
        self.counters["rtp_rx"] += 1
        self.last_peer_media = time.monotonic()
        self.counters["rtp_rx_bytes"] += len(data)
        self.remote_host, self.remote_port = str(addr[0]), int(addr[1])
        if contract.symmetric_rtcp and self.rtcp is not None and self.rtcp.remote_host != self.remote_host:
            # Only admitted audio can move the host. A NAT need not preserve
            # adjacent ports, so keep the SDP port until a matching report.
            self.rtcp.remote_host = self.remote_host
            self.rtcp.remote_port = contract.remote_audio_rtcp_port
        if state.changed:
            self._clear_initial_receive()
            self.receiver.reset_source()
            self._discontinuity()
        if not self._dtmf_lock.locked() and self.encoder.follow_received(fmt, native_input=True):
            self.tx_converter = None
            self.tx_frames.clear()
        if (self.attachment is None or self.attachment.awaiting_consumer) and self._initial_receive:
            self._queue_initial_receive("audio", packet, fmt, state.changed,
                size=len(data), duration=packet.audio_duration_ms(fmt))
            return
        self._deliver_admitted_packet(packet, fmt, state.changed)

    def _deliver_admitted_packet(self, packet, fmt, changed):
        attachment = self.attachment
        if attachment is not None and attachment.awaiting_consumer:
            attachment = None
        copied = (attachment is not None and attachment.on_packet is not None
            and attachment.on_packet(self, packet, fmt, changed))
        if callable(copied):
            frames = self.receiver.decode_native_rtp(packet, admitted=True, consume_ordered=copied)
            self._deferred_pcm(frames)
            return
        if copied or attachment is None:
            if self.receiver.has_pcm_observers:
                self.receiver.decode_rtp(packet, admitted=True, deliver_frames=False)
            elif not self.receiver.has_pending_pcm and not self.receiver.has_pending_media:
                self.receiver.observe_rtp(packet)
            return
        frames = self.receiver.decode_native_rtp(packet, admitted=True)
        self._deferred_pcm(frames)

    def _deferred_pcm(self, frames):
        attachment = self.attachment
        if self.closed or attachment is None or attachment.on_pcm is None:
            return
        if self.receiver.last_gap_ms:
            self._discontinuity()
        for frame in frames:
            for pcm, fmt in self._consumer_pcm(attachment, frame.pcm, frame.format):
                attachment.on_pcm(pcm, fmt)

    def _consumer_pcm(self, attachment, pcm, native_format):
        if attachment.native_pcm:
            return [(pcm, native_format)]
        frames = []
        converter = attachment.converter
        if converter is None or not PcmFrameConverter.same_pcm_format(converter.src, native_format):
            # A payload can change PCM rate without changing the route. Retire
            # its final native fragment into the same target FIFO before
            # starting the new rate, without padding or dropping samples.
            if converter is not None and attachment.native_pending:
                frames.extend(converter.convert(bytes(attachment.native_pending), final_fragment=True))
                attachment.native_pending.clear()
            carry = converter.drain_pending_pcm() if converter is not None else b""
            converter = attachment.converter = _consumer_converter(native_format, attachment.pcm_format)
            if carry:
                converter.prepend_pending_pcm(carry)
        if (attachment.variable_pcm and not converter.has_pending_pcm
                and PcmFrameConverter.same_pcm_format(native_format, attachment.pcm_format)):
            frames.append(pcm)
        elif converter.requires_fixed_input:
            # Reframe at the consumer boundary only when PCM conversion is
            # required. Variable wire packets retain their actual decoded rate;
            # the resampler still receives its stable negotiated quantum.
            pending = attachment.native_pending
            pending.extend(pcm)
            quantum = converter.src.nominal_frame_bytes
            while len(pending) >= quantum:
                frame = bytes(pending[:quantum])
                del pending[:quantum]
                frames.extend(converter.convert(frame))
        else:
            frames.extend(converter.convert(pcm))
        return [(frame, attachment.pcm_format) for frame in frames]

    def send_pcm(self, pcm: bytes, source_format) -> int:
        """Convert and send available quanta immediately for an unpaced source."""
        if self.closed:
            return 0
        self.queue_pcm(pcm, source_format)
        count = 0
        while self.queued_pcm_frames:
            count += self.send_queued_pcm()
        return count

    def reset_pcm_input(self) -> None:
        self.tx_converter = None
        self.tx_frames = deque()
        self.tx_inputs = deque()
        self._native_samples = 0
        self._native_rate = 1

    @property
    def has_pending_pcm(self):
        return bool(self.tx_inputs or self.tx_frames
            or self.tx_converter is not None and self.tx_converter.has_pending_pcm)

    @property
    def pending_native_pcm_bytes(self):
        return sum(len(pcm) for pcm, _format in self.tx_inputs)

    @property
    def tx_native_duration(self) -> Fraction:
        """Expose exact pending source time for handoff and rollback."""
        return Fraction(self._native_samples, self._native_rate)

    @tx_native_duration.setter
    def tx_native_duration(self, duration: Fraction) -> None:
        self._native_samples, self._native_rate = duration.numerator, duration.denominator

    def _change_native_samples(self, samples: int, rate: int) -> None:
        # Keep the steady source clock in samples. Only overlapping input
        # rates need a common denominator before the queue drains.
        if not self._native_samples:
            self._native_rate = rate
        if self._native_rate == rate:
            self._native_samples += samples
        else:
            self.tx_native_duration += Fraction(samples, rate)

    @property
    def queued_pcm_frames(self):
        target = self.encoder.input_format
        # Converter carry is already on the encoder clock. Changing that
        # clock retires the converter, never the unconverted source samples.
        converted = self.tx_converter.pending_samples if self.tx_converter is not None else 0
        samples = self._native_samples * target.sample_rate // self._native_rate
        return len(self.tx_frames) + (samples + converted) // target.nominal_frame_samples

    def queue_pcm(self, pcm: bytes, source_format) -> int:
        """Retain typed source samples until the actual RTP encoding tick.

        A symmetric-codec change can select a wider native encoder before a
        partial quantum is transmitted. No earlier codec rate may have already
        filtered those pending input samples.
        """
        if self.closed:
            return 0
        stride = source_format.container_bytes_per_sample * source_format.channels
        if not pcm or len(pcm) % stride:
            raise ValueError("Outgoing PCM is empty or not sample-aligned")
        self.tx_inputs.append((bytearray(pcm), source_format))
        self._change_native_samples(len(pcm) // stride, source_format.sample_rate)
        return self.queued_pcm_frames

    def _convert_tx_fragment(self, pcm, source_format):
        if (self.tx_converter is None
                or not PcmFrameConverter.same_pcm_format(self.tx_converter.src, source_format)
                or self.tx_converter.dst != self.encoder.input_format):
            carry = (self.tx_converter.drain_pending_pcm() if self.tx_converter is not None
                and self.tx_converter.dst == self.encoder.input_format else b"")
            self.tx_converter = PcmFrameConverter(source_format, self.encoder.input_format)
            if carry:
                self.tx_converter.prepend_pending_pcm(carry)
        frames = self.tx_converter.convert(pcm, variable_input=True)
        self.tx_frames.extend(frames)

    def send_queued_pcm(self) -> int:
        """Send one prepared quantum and advance its negotiated media clock."""
        if self.closed or not self.queued_pcm_frames:
            return 0
        target = self.encoder.input_format
        while not self.tx_frames and self.tx_inputs:
            pending, source_format = self.tx_inputs[0]
            stride = source_format.container_bytes_per_sample * source_format.channels
            converted = self.tx_converter.pending_samples if self.tx_converter is not None else 0
            needed = (target.nominal_frame_samples - converted) * source_format.sample_rate
            source_samples = (needed + target.sample_rate - 1) // target.sample_rate
            samples = min(len(pending) // stride, max(1, source_samples))
            size = samples * stride
            pcm = bytes(pending[:size])
            del pending[:size]
            self._change_native_samples(-samples, source_format.sample_rate)
            if not pending:
                self.tx_inputs.popleft()
            self._convert_tx_fragment(pcm, source_format)
        if not self.tx_frames:
            return 0
        frame = self.tx_frames.popleft()
        if self.control is not None:
            from .audio_wire import pcm_fields
            if not self.control.live or not self.can_send:
                return 0
            self.control.post("pcm", pcm_fields(target), data=frame)
            return 1
        self._use_audio_clock(self.encoder.fmt.rtp_clock_rate)
        try:
            if not self.can_send or self.stream.quiesced:
                self.counters["tx_suppressed"] += 1
                return 0
            payload = self.encoder.encode(frame)
            return int(bool(payload) and self._send_payload(payload, self.encoder.fmt))
        except Exception:
            self.counters["tx_error"] += 1
            return 0
        finally:
            self.sender.timestamp = rtp.next_timestamp(self.sender.timestamp,
                self.encoder.fmt.rtp_timestamp_step)

    def send_payload(self, payload: bytes, fmt, *, timestamp=None, sequence=None, marker=False) -> bool:
        if self.closed:
            return False
        self._use_audio_clock(fmt.rtp_clock_rate)
        stamp = self.sender.timestamp if timestamp is None else int(timestamp)
        advances = sequence is None or ((int(sequence) - self.sender.sequence) & 65535) < 32768
        try:
            return self._send_payload(payload, fmt, timestamp=stamp, sequence=sequence, marker=marker)
        finally:
            if advances:
                self.sender.timestamp = rtp.next_timestamp(stamp,
                    round(rtp.audio_payload_duration_ms(payload, fmt) * fmt.rtp_clock_rate / 1000))

    def _send_payload(self, payload, fmt, *, timestamp=None, sequence=None, marker=False):
        if not self.can_send or self.stream.quiesced or (self._learning and not self._learning.locked):
            self.counters["tx_suppressed"] += 1
            return False
        seq = self.sender.sequence if sequence is None else int(sequence)
        stamp = self.sender.timestamp if timestamp is None else int(timestamp)
        packet = rtp.RtpPacket(payload_type=fmt.payload_type, sequence=seq,
            timestamp=stamp, ssrc=self.sender.ssrc, payload=payload, marker=marker)
        raw = rtp.build_packet(packet)
        if not self.stream.send_rtp(raw, (self.remote_host, self.remote_port)):
            return False
        advanced = (seq - self.sender.sequence) & 65535
        if advanced < 32768:
            self.sender.sequence = rtp.next_sequence(seq)
        if self.rtcp is not None:
            self.rtcp.observe_send(packet, clock_rate=fmt.rtp_clock_rate)
        self.counters["rtp_tx"] += 1
        self.counters["rtp_tx_bytes"] += len(raw)
        return True

    def outgoing_dtmf_format(self):
        direction = getattr(self.contract, "dtmf_direction", None)
        if direction is not None:
            return direction.send
        formats = getattr(self.contract, "send_dtmf_formats", ())
        if formats:
            return formats[0]
        from ...core.sdp_types import RtpDtmfFormat
        payload = getattr(self.contract, "send_dtmf_payload_type", None)
        if payload is None:
            payload = getattr(self.contract, "dtmf_payload_type", None)
        if payload is None:
            return None
        return RtpDtmfFormat(payload,
            getattr(self.contract, "send_dtmf_clock_rate", None) or self.contract.dtmf_clock_rate,
            getattr(self.contract, "send_dtmf_events", None) or self.contract.dtmf_events)

    def event_sender(self, clock_rate):
        self._use_audio_clock(self.encoder.fmt.rtp_clock_rate)
        if clock_rate == self.encoder.fmt.rtp_clock_rate:
            return self.sender
        if self._dtmf_source is None:
            self._dtmf_source = rtp.AudioRtpSenderState.create()
            if self._dtmf_source.ssrc == self.sender.ssrc:
                self._dtmf_source.ssrc = (self.sender.ssrc ^ 0x80000000) or 1
        self._dtmf_source.use_clock_rate(clock_rate)
        return self._dtmf_source

    def send_event_packet(self, packet, clock_rate):
        if self.closed or not self.can_send or (self._learning and not self._learning.locked):
            return False
        raw = rtp.build_packet(packet)
        if not self.stream.send_rtp(raw, (self.remote_host, self.remote_port)):
            return False
        if self.rtcp is not None:
            if packet.ssrc == self.sender.ssrc:
                self.rtcp.observe_send(packet, clock_rate=clock_rate)
            else:
                self.rtcp.observe_auxiliary_send(packet, clock_rate=clock_rate)
        self.counters["rtp_tx"] += 1
        self.counters["rtp_tx_bytes"] += len(raw)
        return True

    def schedule_dtmf(self, digit: str, *, duration_ms: int = 160, connection=None,
                      fallback=None, maximum_duration_ms=5000):
        """Generate events on the leg sender, fenced to its accepted contract."""
        from ...core.dtmf import build_telephone_event_payload, send_rtp_dtmf_event, telephone_event_code
        if self.control is not None:
            if self.closed or not self.can_send or telephone_event_code(digit) is None:
                return None
            task = self.control.schedule_digit(digit, duration_ms, connection, fallback, maximum_duration_ms)
            self._dtmf_tasks.add(task)
            task.add_done_callback(self._dtmf_tasks.discard)
            return task
        if (self.closed or (connection is not None and not connection.current) or not self.can_send or self.transport is None
                or (self._learning and not self._learning.locked)
                or self.transport.is_closing() or telephone_event_code(digit) is None):
            return None
        selected = self.outgoing_dtmf_format()
        if (selected is None or telephone_event_code(digit) not in selected.events) and fallback is None:
            return None
        duration_ms = max(40, int(duration_ms))
        if maximum_duration_ms is not None:
            duration_ms = min(int(maximum_duration_ms), duration_ms)
        contract = self.contract
        transport = self.transport

        async def send() -> bool:
            async with self._dtmf_lock:
                if (self.closed or (connection is not None and not connection.current) or self.contract is not contract or not self.can_send
                        or self.transport is not transport or transport.is_closing()):
                    return False
                selected = self.outgoing_dtmf_format()
                if selected is None or telephone_event_code(digit) not in selected.events:
                    callback = fallback
                    return bool(callback is not None and await callback(digit, duration_ms=duration_ms))

                # An event with the audio clock shares sequence/SSRC with that
                # sender. A different clock needs its own RTP source state,
                # still owned and transmitted by this same socket/transport.
                audio_rate = self.encoder.fmt.rtp_clock_rate
                self._use_audio_clock(audio_rate)
                shared = selected.sample_rate == audio_rate
                if not shared and self._dtmf_source is None:
                    self._dtmf_source = rtp.AudioRtpSenderState.create()
                    if self._dtmf_source.ssrc == self.sender.ssrc:
                        self._dtmf_source.ssrc = (self.sender.ssrc ^ 0x80000000) or 1
                source = self.sender if shared else self._dtmf_source
                assert source is not None
                source.use_clock_rate(selected.sample_rate)
                timestamp, ssrc = source.timestamp, source.ssrc

                async def emit(duration, marker, end, offset):
                    if (self.closed or (connection is not None and not connection.current) or self.contract is not contract or not self.can_send
                            or self.transport is not transport or transport.is_closing()
                            or source.ssrc != ssrc
                            or (shared and self.encoder.fmt.rtp_clock_rate != audio_rate)):
                        return False
                    packet = rtp.build_packet(rtp.RtpPacket(
                        payload_type=selected.payload_type, sequence=source.sequence,
                        timestamp=rtp.next_timestamp(timestamp, offset), ssrc=ssrc,
                        payload=build_telephone_event_payload(digit, duration=duration, end=end),
                        marker=marker))
                    transport.sendto(packet, (self.remote_host, self.remote_port))
                    if self.rtcp is not None:
                        if shared:
                            self.rtcp.observe_send(packet, clock_rate=audio_rate)
                        else:
                            self.rtcp.observe_auxiliary_send(packet, clock_rate=selected.sample_rate)
                    source.sequence = rtp.next_sequence(source.sequence)
                    self.counters["rtp_tx"] += 1
                    self.counters["rtp_tx_bytes"] += len(packet)
                    return True

                try:
                    return await send_rtp_dtmf_event(digit, clock_rate=selected.sample_rate,
                        duration_ms=duration_ms, emit=emit, maximum_duration_ms=maximum_duration_ms)
                finally:
                    if not shared:
                        # Also retire the timestamp of an interrupted press so
                        # a later identical digit cannot be mistaken for it.
                        source.timestamp = rtp.next_timestamp(timestamp,
                            round(duration_ms * selected.sample_rate / 1000)
                            + selected.sample_rate // 20)

        task = create_deferred_task(send(), name=f"voip-local-dtmf-{contract.call_id}-{digit}")
        self._dtmf_tasks.add(task)
        task.add_done_callback(self._dtmf_tasks.discard)
        return task

    async def _close_codecs(self) -> None:
        counters = self.counters
        _LOGGER.debug("SIP audio retired call_id=%s port=%d rtp_rx=%d rtp_rx_bytes=%d "
            "rtp_tx=%d drop_size=%d drop_error=%d", self.contract.call_id, self.local_port,
            counters["rtp_rx"], counters["rtp_rx_bytes"], counters["rtp_tx"],
            counters["drop_payload_size"], counters["decode_error"] - counters["drop_payload_size"])
        self.attachment = None
        self._initial_receive = False
        self._clear_initial_receive()
        self.reset_pcm_input()
        digits = tuple(self._dtmf_tasks)
        for task in digits:
            task.cancel()
        if digits:
            await asyncio.gather(*digits, return_exceptions=True)
        self.receiver.close()
        self.encoder.close()
        self._revision_listeners.clear()
        self._decode_error_listeners.clear()

    async def close(self, _reason: str = "") -> None:
        await self.stream.close()

    def quiesce(self) -> None:
        if self.control is not None:
            self.control.post("quiesce")
        self._initial_receive = False
        self._clear_initial_receive()
        if self.attachment is not None:
            self.attachment.detach()
        self.stream.quiesce()
