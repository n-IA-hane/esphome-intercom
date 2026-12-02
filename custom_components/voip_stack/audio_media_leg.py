"""One SIP audio leg's RTP, codec, DTMF and RTCP state.

Connections consume encoded packets or PCM. They never own the socket, codec
objects, receive sequence window or sender clock. PCM keeps the negotiated
leg format; only a consumer which requests another format incurs conversion.
"""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field, replace
from fractions import Fraction
import logging
from math import ceil
from typing import Any

from .core import rtp
from .core.audio_pcm import PcmFrameConverter
from .core.rtp_payload import RtpPayloadEncoder
from .rtp_audio_receiver import RtpAudioReceiver
from .media_leg import MediaStream, StaleMediaConnection

_LOGGER = logging.getLogger(__name__)
_INITIAL_RECEIVE_PACKETS = 32
_INITIAL_RECEIVE_BYTES = 128 * 1024
_INITIAL_RECEIVE_MS = 200


def _consumer_converter(source, target):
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
    on_pcm: Any = None
    on_packet: Any = None
    on_dtmf: Any = None
    on_discontinuity: Any = None
    pcm_format: Any = None
    converter: Any = None
    native_pcm: bool = False
    variable_pcm: bool = False
    native_pending: bytearray = field(default_factory=bytearray)
    signaling: Any = None
    awaiting_consumer: bool = False

    @property
    def current(self):
        return not self.leg.closed and self.leg.attachment is self

    def deliver_dtmf(self, report):
        if not self.current or self.awaiting_consumer:
            return
        handler = self.on_dtmf or getattr(self.signaling, "on_rtp_dtmf", None)
        if handler is not None:
            handler(report)

    def detach(self):
        if not self.current:
            return False
        self.leg.attachment = None
        self.leg.connection_generation += 1
        return True

    def restore_previous(self, previous):
        if not self.current:
            return False
        if previous is not None and previous.leg is not self.leg:
            raise ValueError("A rollback cannot attach a different audio leg")
        self.leg.attachment = previous
        self.leg.connection_generation += 1
        return True


@dataclass(slots=True)
class PreparedAudioAttachment:
    leg: AudioMediaLeg
    previous: AudioAttachment | None
    generation: int
    media_generation: int
    attachment: AudioAttachment
    committed: bool = False
    media_update: PreparedAudioUpdate | None = None
    previous_tx_converter: Any = None
    previous_tx_frames: Any = None
    previous_tx_inputs: Any = None
    previous_tx_duration: Any = None
    rollback_converter: Any = None

    def validate(self):
        self.leg.stream.validate_binding()
        if (self.committed or self.leg.closed or self.leg.stream.quiesced
                or self.leg.attachment is not self.previous
                or self.leg.connection_generation != self.generation
                or self.leg.media_generation != self.media_generation):
            raise StaleMediaConnection("Audio connection changed during preparation")
        if self.media_update is not None:
            self.media_update.validate()

    @property
    def stream(self):
        return self.leg

    def commit(self, *, flush=True):
        self.validate()
        self.previous_tx_converter = self.leg.tx_converter
        self.previous_tx_frames = self.leg.tx_frames
        self.previous_tx_inputs = self.leg.tx_inputs
        self.previous_tx_duration = self.leg.tx_native_duration
        if self.media_update is not None:
            self.media_update._publish(self.attachment, self.attachment.converter)
        self.leg.attachment = self.attachment
        self.leg.connection_generation += 1
        self.leg.reset_pcm_input()
        self.committed = True
        if flush:
            self.finish()
            self.leg.flush_pending()
        return self.attachment

    def finish(self):
        if self.media_update is not None:
            self.media_update.finish()

    def restore_previous(self):
        if not self.attachment.restore_previous(self.previous):
            return False
        if self.media_update is None:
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


class PreparedAudioUpdate:
    """All fallible codec work precedes publication of an accepted revision."""

    def __init__(self, leg, contract):
        from .local_call_media import LocalAudioContract
        contract = LocalAudioContract.from_negotiated(contract)
        leg.validate_internal_contract(contract)
        self.leg, self.previous, self.contract = leg, leg.contract, contract
        self.generation = leg.media_generation
        self.applied = False
        self.discarded = False
        self.notified = False
        receive_same = (contract.recv_format == leg.contract.recv_format
            and tuple(getattr(contract, "recv_formats", ())) == tuple(getattr(leg.contract, "recv_formats", ())))
        self.receiver = leg.receiver if receive_same else RtpAudioReceiver(contract.recv_format,
            tuple(getattr(contract, "recv_formats", ())), previous=leg.receiver,
            receive_state=leg.receiver.receive_state)
        try:
            send_same = (contract.send_format == leg.contract.send_format
                and tuple(getattr(contract, "send_formats", ())) == tuple(getattr(leg.contract, "send_formats", ()))
                and bool(getattr(contract, "match_received_codec", False)) == bool(getattr(leg.contract, "match_received_codec", False)))
            self.encoder = leg.encoder if send_same else RtpPayloadEncoder(contract.send_format,
                send_formats=getattr(contract, "send_formats", ()),
                match_received_codec=getattr(contract, "match_received_codec", False))
            from .local_call_media import source_dtmf_formats
            self.dtmf = (leg.dtmf_decoder if receive_same
                and source_dtmf_formats(contract) == source_dtmf_formats(leg.contract)
                else leg._new_dtmf(contract, self.receiver))
            self.rtcp = leg._prepare_rtcp(contract)
            attachment = leg.attachment
            self.connection = attachment
            self.converter = (_consumer_converter(self.receiver.output_pcm,
                attachment.pcm_format) if attachment is not None and attachment.on_pcm is not None
                and not attachment.native_pcm
                else None)
        except BaseException:
            if self.receiver is not leg.receiver:
                self.receiver.close()
            encoder = getattr(self, "encoder", None)
            if encoder is not None and encoder is not leg.encoder:
                encoder.close()
            raise

    def validate(self):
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
            converter = (_consumer_converter(self.receiver.output_pcm, attachment.pcm_format)
                if attachment is not None and attachment.on_pcm is not None
                and not attachment.native_pcm else None)
            self.connection, self.converter = attachment, converter

    def __call__(self):
        self.commit()

    def guarded(self, publish):
        """Fence accepted publication behind the leg's in-flight DTMF event.

        The callback revalidates its signaling and connection ownership after
        acquiring the same lock used through the event's terminal repeats.
        """
        async def commit_guarded():
            async with self.leg._dtmf_lock:
                self.validate()
                return await publish()
        return commit_guarded

    async def async_commit(self):
        async def publish():
            self.commit()
        await self.guarded(publish)()

    def commit(self, *, notify=True):
        self.validate()
        self._publish(self.connection, self.converter)
        if notify:
            self.finish()

    def _publish(self, attachment, converter):
        """Publish a fully staged contract without calling a consumer."""
        leg = self.leg
        previous_receiver, previous_encoder = leg.receiver, leg.encoder
        previous_dtmf = leg.dtmf_decoder
        reset_peer = (leg.contract.remote_rtp_host != self.contract.remote_rtp_host
            or leg.contract.remote_rtp_port != self.contract.remote_rtp_port)
        leg.contract = self.contract
        leg.receiver, leg.encoder, leg.dtmf_decoder = self.receiver, self.encoder, self.dtmf
        if (reset_peer or previous_receiver is not self.receiver or previous_dtmf is not self.dtmf
                or not leg.can_receive):
            leg._clear_initial_receive()
        leg.media_generation += 1
        leg.stream.media_generation = leg.media_generation
        if reset_peer:
            leg.remote_host, leg.remote_port = self.contract.remote_rtp_host, int(self.contract.remote_rtp_port)
        if attachment is not None:
            attachment.converter = converter
            attachment.native_pending.clear()
            if attachment.native_pcm:
                attachment.pcm_format = self.receiver.output_pcm
        leg.reset_pcm_input()
        leg._bind_receiver()
        leg.sender.use_clock_rate(leg.encoder.fmt.rtp_clock_rate)
        leg._update_rtcp(self.rtcp)
        if previous_receiver is not self.receiver:
            previous_receiver.close()
        if previous_encoder is not self.encoder:
            previous_encoder.close()
        self.applied = True

    def finish(self):
        """Notify only after every connection token has become current."""
        if not self.applied or self.notified:
            return
        self.notified = True
        leg = self.leg
        leg._discontinuity(reset_converter=False)
        for callback in tuple(leg._revision_listeners):
            try:
                callback()
            except Exception:
                _LOGGER.debug("Accepted audio revision observer failed", exc_info=True)

    def discard(self):
        if not self.discarded and not self.applied:
            if self.receiver is not self.leg.receiver:
                self.receiver.close()
            if self.encoder is not self.leg.encoder:
                self.encoder.close()
        self.discarded = True


class AudioMediaLeg:
    """An audio transport whose lifetime is exactly its signaling leg."""

    def __init__(self, contract, stream: MediaStream, *, sender=None, internal_peer=None):
        from .local_call_media import LocalAudioContract
        contract = LocalAudioContract.from_negotiated(contract)
        if "audio_leg" in stream.state:
            raise RuntimeError("The stream already owns an audio leg")
        self.contract, self.stream = contract, stream
        # Local adapters have a known permanent counterpart. External SIP legs
        # intentionally retain symmetric RTP, even when their address is local.
        self.internal_peer = ((str(internal_peer[0]), int(internal_peer[1]))
            if internal_peer is not None else None)
        self.validate_internal_contract(contract)
        self.sender = sender or rtp.AudioRtpSenderState.create()
        self.receiver = RtpAudioReceiver(contract.recv_format,
            tuple(getattr(contract, "recv_formats", ())))
        try:
            self.encoder = RtpPayloadEncoder(contract.send_format,
                send_formats=getattr(contract, "send_formats", ()),
                match_received_codec=getattr(contract, "match_received_codec", False))
            self.dtmf_decoder = self._new_dtmf(contract, self.receiver)
        except BaseException:
            self.receiver.close()
            encoder = getattr(self, "encoder", None)
            if encoder is not None:
                encoder.close()
            raise
        self.remote_host, self.remote_port = contract.remote_rtp_host, int(contract.remote_rtp_port)
        self.attachment: AudioAttachment | None = None
        self.signaling = None
        self.connection_generation = self.media_generation = 0
        self.discontinuity_generation = 0
        self.reset_pcm_input()
        self._dtmf_source = None
        self._dtmf_lock = asyncio.Lock()
        self._dtmf_tasks = set()
        self._revision_listeners = set()
        self._decode_error_listeners = set()
        self.rtcp = None
        self._reports_started = False
        self._wire_attachment = None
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

    def validate_internal_contract(self, contract):
        if self.internal_peer is None:
            return
        host, port = self.internal_peer
        if ((contract.remote_rtp_host, int(contract.remote_rtp_port)) != (host, port)
                or (contract.remote_audio_rtcp_host or host,
                    int(contract.remote_audio_rtcp_port or port + 1)) != (host, port + 1)):
            raise ValueError("An internal media adapter cannot change its permanent peer")

    @property
    def local_port(self):
        return self.stream.local_port

    @property
    def transport(self):
        return self.stream.rtp_transport

    @property
    def closed(self):
        return self.stream.closed

    @property
    def can_receive(self):
        return (not self.closed and not self.stream.quiesced
            and self.contract.local_audio_direction in {"sendrecv", "recvonly"})

    @property
    def can_send(self):
        return (not self.closed and not self.stream.quiesced
            and self.contract.local_audio_direction in {"sendrecv", "sendonly"}
            and not self.contract.remote_audio_connection_held)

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
    def _new_dtmf(contract, receiver):
        from .dtmf import RtpDtmfDecoder
        from .local_call_media import source_dtmf_formats
        formats = source_dtmf_formats(contract)
        return RtpDtmfDecoder(formats, audio_receiver=receiver) if formats else None

    def _bind_receiver(self):
        self.receiver.set_reorder_callback(self._deferred_pcm, self._decode_error)

    def _decode_error(self, _error):
        self.counters["decode_error"] += 1
        for callback in tuple(self._decode_error_listeners):
            try:
                callback("decode_error")
            except Exception:
                _LOGGER.debug("Audio error observer failed", exc_info=True)

    def observe_pcm(self, callback, on_error=None):
        """Tap the permanent native decoder, including delayed decode errors."""
        remove_pcm = self.receiver.add_pcm_observer(callback)
        if on_error is not None:
            self._decode_error_listeners.add(on_error)
        def remove():
            remove_pcm()
            if on_error is not None:
                self._decode_error_listeners.discard(on_error)
        return remove

    async def start(self, *, reporting=True):
        self._reports_started = self._reports_started or reporting
        await self.stream.start()
        if self._wire_attachment is None:
            self._wire_attachment = self.stream.prepare_consumer(
                self, self.receive_rtp, self.receive_rtcp).commit()
        self._update_rtcp()

    def enable_reports(self):
        self._reports_started = True
        self._update_rtcp()

    def _prepare_rtcp(self, contract):
        interval = float(getattr(contract, "audio_rtcp_min_interval", 0))
        if self.rtcp is None and interval > 0:
            from .audio_rtcp import AudioRtcpSession
            return AudioRtcpSession(local_port=self.local_port + 1,
                remote_host=contract.remote_audio_rtcp_host or contract.remote_rtp_host,
                remote_port=contract.remote_audio_rtcp_port or int(contract.remote_rtp_port) + 1,
                local_ssrc=self.sender.ssrc, clock_rate=contract.send_format.rtp_clock_rate,
                minimum_interval=interval)

    def _update_rtcp(self, prepared=None):
        contract = self.contract
        interval = float(getattr(contract, "audio_rtcp_min_interval", 0))
        allowed = bool(self._reports_started and getattr(contract, "audio_rtcp_allowed", True) and interval > 0)
        if self.rtcp is None:
            self.rtcp = prepared or self._prepare_rtcp(contract)
        if self.rtcp is not None:
            self.rtcp.transport = self.stream.rtcp_transport
            self.rtcp.bound_socket = self.stream.rtcp_socket
            self.stream.add_resource("audio-rtcp", self.rtcp, self.rtcp.close)
            self.rtcp.remote_host = contract.remote_audio_rtcp_host or self.remote_host
            self.rtcp.remote_port = contract.remote_audio_rtcp_port or self.remote_port + 1
            if interval > 0:
                self.rtcp.minimum_interval = interval
            self.rtcp.update_sender(self.sender.ssrc, self.encoder.fmt.rtp_clock_rate)
            self.rtcp.set_reporting_allowed(allowed)

    def _use_audio_clock(self, clock_rate):
        changed = self.sender.use_clock_rate(clock_rate)
        if self.rtcp is not None:
            self.rtcp.update_sender(self.sender.ssrc, clock_rate)
        return changed

    def prepare_consumer(self, owner, *, on_pcm=None, pcm_format=None,
                         on_packet=None, on_dtmf=None, on_discontinuity=None,
                         native_pcm=False, media_update=None, variable_pcm=False):
        if self.closed or self.stream.quiesced:
            raise StaleMediaConnection("The audio leg has ended")
        receiver = self.receiver
        if media_update is not None:
            if media_update.leg is not self:
                raise ValueError("An accepted revision belongs to another audio leg")
            media_update.validate()
            receiver = media_update.receiver
        selected = pcm_format or receiver.output_pcm
        converter = (_consumer_converter(receiver.output_pcm, selected)
            if on_pcm is not None and not native_pcm else None)
        attachment = AudioAttachment(self, owner, self.connection_generation + 1,
            on_pcm, on_packet, on_dtmf, on_discontinuity, selected, converter, native_pcm, variable_pcm)
        if self.signaling is not None:
            attachment.signaling = self.signaling.initial
        previous = self.attachment
        rollback_converter = (_consumer_converter(receiver.output_pcm, previous.pcm_format)
            if media_update is not None and previous is not None and previous.on_pcm is not None
            and not previous.native_pcm else None)
        return PreparedAudioAttachment(self, previous,
            self.connection_generation, self.media_generation, attachment,
            media_update=media_update, rollback_converter=rollback_converter)

    def prepare_application_consumer(self, owner, *, hass, call_id, **kwargs):
        """Keep SIP application offer handling inside the RTP audio adapter."""
        from .media_signaling import prepare_application_strategy
        prepared = self.prepare_consumer(owner, **kwargs)
        prepared.attachment.signaling = prepare_application_strategy(hass, call_id, self)
        return prepared

    def connect_pcm(self, owner, on_pcm, pcm_format=None, on_dtmf=None, on_discontinuity=None):
        """Connect a PCM consumer; callbacks receive (bytes, AudioFormat)."""
        return self.prepare_consumer(owner, on_pcm=on_pcm, pcm_format=pcm_format,
            on_dtmf=on_dtmf, on_discontinuity=on_discontinuity).commit()

    def flush_pending(self):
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

    def _clear_initial_receive(self):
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

    def _discontinuity(self, *, reset_converter=True):
        self.discontinuity_generation += 1
        attachment = self.attachment
        if attachment is None:
            return
        attachment.native_pending.clear()
        if reset_converter and attachment.on_pcm is not None and not attachment.native_pcm:
            attachment.converter = _consumer_converter(self.receiver.output_pcm, attachment.pcm_format)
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

    def prepare_media_update(self, contract):
        if self.closed or self.stream.quiesced:
            raise StaleMediaConnection("The audio leg has ended")
        return PreparedAudioUpdate(self, contract)

    def observe_revision(self, callback):
        self._revision_listeners.add(callback)
        return lambda: self._revision_listeners.discard(callback)

    def receive_rtcp(self, data, addr):
        if self.internal_peer is not None:
            host, port = self.internal_peer
            if (str(addr[0]), int(addr[1])) != (host, port + 1):
                self.counters["drop_rtcp_addr"] += 1
                return
        if self.rtcp is not None:
            self.rtcp.datagram_received(data, addr)

    def receive_rtp(self, data, addr):
        from .core.sip_stun import is_stun_message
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
        if not rtp.accepts_source_host(str(addr[0]), current_host=self.remote_host,
                advertised_host=contract.remote_rtp_host, signaling_host=contract.source_host):
            self.counters["drop_addr"] += 1
            return
        packet = rtp.parse_packet(data)
        if self.dtmf_decoder is not None and self.dtmf_decoder.accepts(packet.payload_type):
            report = self.dtmf_decoder.decode_report(data)
            from .audio_rtcp import observe_validated_event
            observe_validated_event(self.rtcp, self.dtmf_decoder)
            if report is not None:
                if report.shared_audio:
                    if report.source_changed:
                        self._clear_initial_receive()
                        self.receiver.reset_source()
                        self._discontinuity()
                    self.receiver.observe_non_audio_sequence(packet.sequence)
                    self.remote_host, self.remote_port = str(addr[0]), int(addr[1])
                if report.first:
                    self.counters["dtmf_rx"] += 1
                attachment = self.attachment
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
            rtp.validate_audio_payload_size(packet.payload, fmt)
        except rtp.RtpError:
            self.counters["drop_payload_size"] += 1
            self.counters["decode_error"] += 1
            return
        state = self.receiver.receive_state
        accepted = state.admit(packet, clock_rate=fmt.rtp_clock_rate)
        if state.last_packet_valid and self.rtcp is not None:
            self.rtcp.observe_receive(packet, clock_rate=fmt.rtp_clock_rate, source=addr)
        if not accepted:
            self.counters["drop_sequence"] += 1
            return
        self.counters["rtp_rx"] += 1
        self.counters["rtp_rx_bytes"] += len(data)
        self.remote_host, self.remote_port = str(addr[0]), int(addr[1])
        if state.changed:
            self._clear_initial_receive()
            self.receiver.reset_source()
            self._discontinuity()
        if not self._dtmf_lock.locked() and self.encoder.follow_received(fmt, native_input=True):
            self.tx_converter = None
            self.tx_frames.clear()
        if (self.attachment is None or self.attachment.awaiting_consumer) and self._initial_receive:
            self._queue_initial_receive("audio", packet, fmt, state.changed,
                size=len(data), duration=rtp.audio_payload_duration_ms(packet.payload, fmt))
            return
        self._deliver_admitted_packet(packet, fmt, state.changed)

    def _deliver_admitted_packet(self, packet, fmt, changed):
        attachment = self.attachment
        if attachment is not None and attachment.awaiting_consumer:
            attachment = None
        copied = (attachment is not None and attachment.on_packet is not None
            and attachment.on_packet(self, packet, fmt, changed))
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

    def reset_pcm_input(self):
        self.tx_converter = None
        self.tx_frames = deque()
        self.tx_inputs = deque()
        self.tx_native_duration = Fraction(0)

    @property
    def has_pending_pcm(self):
        return bool(self.tx_inputs or self.tx_frames
            or self.tx_converter is not None and self.tx_converter.has_pending_pcm)

    @property
    def pending_native_pcm_bytes(self):
        return sum(len(pcm) for pcm, _format in self.tx_inputs)

    def _converted_duration(self):
        return (Fraction(self.tx_converter.pending_samples, self.tx_converter.dst.sample_rate)
            if self.tx_converter is not None else Fraction(0))

    @property
    def queued_pcm_frames(self):
        target = self.encoder.input_format
        quantum = Fraction(target.nominal_frame_samples, target.sample_rate)
        return len(self.tx_frames) + int((self.tx_native_duration + self._converted_duration()) / quantum)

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
        self.tx_native_duration += Fraction(len(pcm) // stride, source_format.sample_rate)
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
        quantum = Fraction(target.nominal_frame_samples, target.sample_rate)
        while not self.tx_frames and self.tx_inputs:
            pending, source_format = self.tx_inputs[0]
            stride = source_format.container_bytes_per_sample * source_format.channels
            needed = quantum - self._converted_duration()
            samples = min(len(pending) // stride, max(1, ceil(needed * source_format.sample_rate)))
            size = samples * stride
            pcm = bytes(pending[:size])
            del pending[:size]
            self.tx_native_duration -= Fraction(samples, source_format.sample_rate)
            if not pending:
                self.tx_inputs.popleft()
            self._convert_tx_fragment(pcm, source_format)
        if not self.tx_frames:
            return 0
        frame = self.tx_frames.popleft()
        rtp.use_audio_clock(self.sender, self.encoder.fmt.rtp_clock_rate)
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
        rtp.use_audio_clock(self.sender, fmt.rtp_clock_rate)
        stamp = self.sender.timestamp if timestamp is None else int(timestamp)
        advances = sequence is None or ((int(sequence) - self.sender.sequence) & 65535) < 32768
        try:
            return self._send_payload(payload, fmt, timestamp=stamp, sequence=sequence, marker=marker)
        finally:
            if advances:
                self.sender.timestamp = rtp.next_timestamp(stamp,
                    round(rtp.audio_payload_duration_ms(payload, fmt) * fmt.rtp_clock_rate / 1000))

    def _send_payload(self, payload, fmt, *, timestamp=None, sequence=None, marker=False):
        if not self.can_send or self.stream.quiesced:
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
        from .core.sdp_types import RtpDtmfFormat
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
        if self.closed or not self.can_send:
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
        from .dtmf import build_telephone_event_payload, send_rtp_dtmf_event, telephone_event_code
        if (self.closed or (connection is not None and not connection.current) or not self.can_send or self.transport is None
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

        task = asyncio.create_task(send(), name=f"voip-local-dtmf-{contract.call_id}-{digit}")
        self._dtmf_tasks.add(task)
        task.add_done_callback(self._dtmf_tasks.discard)
        return task

    def _close_codecs(self):
        self.attachment = None
        self._initial_receive = False
        self._clear_initial_receive()
        self.reset_pcm_input()
        for task in tuple(self._dtmf_tasks):
            task.cancel()
        self.receiver.close()
        self.encoder.close()
        self._revision_listeners.clear()
        self._decode_error_listeners.clear()

    async def close(self, _reason=""):
        await self.stream.close()

    def quiesce(self):
        self._initial_receive = False
        self._clear_initial_receive()
        if self.attachment is not None:
            self.attachment.detach()
        self.stream.quiesce()


def acquire_audio_leg(hass, contract, local_port, *, reservation=None,
                      rtp_socket=None, rtcp_socket=None, sender=None, internal_peer=None):
    """Acquire the one audio owner at the media allocation boundary."""
    from .local_call_media import LocalAudioContract
    contract = LocalAudioContract.from_negotiated(contract)
    from .media_ports import acquire_media_stream
    stream = acquire_media_stream(hass, local_port, reservation=reservation,
        rtp_socket=rtp_socket, rtcp_socket=rtcp_socket)
    current = stream.state.get("audio_leg")
    if current is not None:
        if internal_peer is not None and current.internal_peer != internal_peer:
            raise RuntimeError("The internal adapter names a different permanent peer")
        return current
    try:
        return AudioMediaLeg(contract, stream, sender=sender, internal_peer=internal_peer)
    except BaseException:
        if stream._start_task is None and not stream.state and stream.attachment is None:
            stream.discard_unstarted()
        raise


def acquire_client_audio(hass, client, *, call_id=None, contract=None,
                         local_port=None, reservation=None):
    """Acquire the outgoing dialog's media once at its initial allocation."""
    from .local_call_media import LocalAudioContract
    from .media_ports import attach_leg_media
    from .runtime_data import require_runtime_data
    negotiated = contract or client.dialog
    if negotiated is None:
        raise RuntimeError("The SIP dialog has not accepted an audio contract")
    contract = LocalAudioContract.from_negotiated(negotiated)
    registry = require_runtime_data(hass).sip
    session_id = call_id or client.dialog_ids.call_id
    leg = registry.client_leg_for(client, call_id=session_id)
    if leg is None:
        raise RuntimeError("The SIP client has no current signaling leg")
    leg_id = leg.leg_id
    owner = getattr(client, "audio_media", None)
    registered = registry.get_leg_media(session_id, leg_id)
    if registered is not None and registered.audio is not None:
        if owner is not None and owner is not registered.audio:
            raise RuntimeError("The SIP client names a different permanent audio leg")
        owner = registered.audio
    if owner is not None and owner.closed:
        raise RuntimeError("The SIP audio leg has ended")
    if owner is None:
        owner = acquire_audio_leg(hass, contract, local_port or negotiated.local_rtp_port,
            reservation=reservation or client.media_reservation,
            rtp_socket=client.audio_rtp_socket, rtcp_socket=client.audio_rtcp_socket,
            sender=getattr(client, "audio_rtp_source", None))
        client.audio_rtp_socket = client.audio_rtcp_socket = None
    client.audio_media = owner
    attach_leg_media(hass, session_id, leg_id, "audio", owner)
    from .media_signaling import ensure_leg_signaling
    owner.signaling = ensure_leg_signaling(hass, client)
    return owner
