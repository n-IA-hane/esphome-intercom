# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Connections between permanent SIP audio legs."""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
import logging
from math import gcd
from pathlib import Path
import socket as socket
from typing import Any, Awaitable as Awaitable, Callable
import wave

from ...core import rtp
from ...pbx.bridge.conversation_wait import ConversationWait
from ...core.media.waiting_output import WaitingOutput
from ...core.audio_format import MAX_FRAME_MS
from ...core.g711 import LAW_TRANSLATIONS
from ...core.task_runtime import create_deferred_task
from ...core.media.connection import ConnectionMediaPlan, PortMedia
from ...core.sip_stun import is_stun_message as is_stun_message
from ...core.audio_pcm import PcmFrameConverter as PcmFrameConverter
from ...core.media.bridge import AudioOperation, payload_relay_compatible, plan_audio_flow
from ...core.media.repacketizer import EncodedPacketizer, packet_shape
from ...core.utilities.debug_capture import (
    capture_temp_path,
    capture_session_name,
    commit_capture_file,
    debug_capture_transaction,
    prune_debug_captures,
    release_debug_capture_write,
    try_reserve_debug_capture_write,
    wav_pcm_payload,
)
from ...core.dtmf import (
    RtpDtmfDecoder as RtpDtmfDecoder,
    RtpDtmfReport,
    build_telephone_event_payload,
    send_rtp_dtmf_event as send_rtp_dtmf_event,
    telephone_event_code,
    telephone_event_segments,
)
from ...core.sdp import RtpDtmfFormat, RtpPcmFormat
from ...core.media.rtp_peer import RtpPeer
from ...core.task_cleanup import async_wait_for_cleanup
from ...pbx.bridge.video import ConnectionVideoUpgrade
from ...pbx.bridge.media_leg import MediaConnection, StaleMediaConnection

_LOGGER = logging.getLogger(__name__)
_DEBUG_CAPTURE_SECONDS = 8
_DTMF_REPORT_IDLE_SECONDS = 0.25


@dataclass(slots=True)
class PreparedRtpPeerUpdate:
    """Own a candidate's codecs until one commit or explicit discard."""

    apply: Callable[[], None]
    release: Callable[[], None]
    check: Callable[[], None]
    settled: bool = False
    apply_deferred: Callable[[], None] | None = None
    notify: Callable[[], None] | None = None

    def validate(self) -> None:
        if self.settled:
            raise RuntimeError("RTP relay preparation has already settled")
        self.check()

    def __call__(self) -> None:
        try:
            self.validate()
            self.apply()
        finally:
            self.discard()

    def publish(self) -> None:
        """Publish the contract inside a larger AV transaction, without callbacks."""
        try:
            self.validate()
            if self.apply_deferred is None:
                raise RuntimeError("The prepared RTP update has no deferred publication")
            self.apply_deferred()
        finally:
            self.discard()

    def finish(self) -> None:
        if self.notify is not None:
            self.notify()

    def discard(self) -> None:
        if not self.settled:
            self.settled = True
            self.release()


def discard_peer_reconfiguration(update) -> None:
    """Retire owned candidates while accepting legacy callable adapters."""
    discard = getattr(update, "discard", None)
    if discard is not None:
        discard()


@dataclass(slots=True)
class _DtmfFallbackPress:
    report: RtpDtmfReport
    source: RtpPeer
    destination: RtpPeer
    updated: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task | None = None
    completed: bool = False


@dataclass(slots=True)
class _PayloadRelayClock:
    source_base: int | None = None
    destination_base: int = 0
    source_format: RtpPcmFormat | None = None
    source_sequence: int | None = None
    destination_sequence: int = 0
    source_ssrc: int | None = None
    highest_sequence: int | None = None
    insertions: list = field(default_factory=list)
    packetizer: EncodedPacketizer | None = None
    binding: tuple | None = None
    encoded_operation: str | None = None
    ready: deque[tuple[bytes, int, bool]] = field(default_factory=deque)
    timer: asyncio.TimerHandle | None = None
    deadline: float | None = None

    def cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        self.deadline = None

    def reset(self):
        self.cancel_timer()
        self.ready.clear()
        self.packetizer = self.binding = self.encoded_operation = None
        self.source_base = self.source_sequence = None
        self.highest_sequence = None
        self.insertions.clear()

    def observe_format(self, fmt: RtpPcmFormat) -> None:
        """Preserve the source timeline while its RTP clock remains unchanged."""
        if self.source_format is None or fmt.rtp_clock_rate != self.source_format.rtp_clock_rate:
            self.source_base = None
        self.source_format = fmt

    def map(self, source_timestamp: int, destination_timestamp: int) -> int:
        if self.source_base is None:
            self.source_base = int(source_timestamp)
            self.destination_base = int(destination_timestamp)
        return (
            self.destination_base + (int(source_timestamp) - self.source_base)
        ) & 0xFFFFFFFF

    def map_sequence(self, packet, destination_sequence):
        """Preserve loss and reordering with one ingress-to-egress offset."""
        if self.source_ssrc != packet.ssrc or self.source_sequence is None:
            self.source_ssrc = packet.ssrc
            self.source_sequence = packet.sequence
            self.destination_sequence = destination_sequence
            self.source_base = None
            self.insertions.clear()
            self.highest_sequence = packet.sequence
        extended = self.highest_sequence + (
            (packet.sequence - self.highest_sequence + 32768) % 65536 - 32768)
        self.highest_sequence = max(extended, self.highest_sequence)
        while self.insertions and self.insertions[0][0] <= self.highest_sequence - 128:
            _boundary, count = self.insertions.pop(0)
            self.destination_sequence += count
        added = sum(count for boundary, count in self.insertions
            if extended >= boundary)
        return (self.destination_sequence + extended - self.source_sequence + added) & 65535

    def inserted_after(self, sequence, count=1):
        """Keep audio mapping stable when this source also carries local events."""
        if self.source_sequence is None or not count:
            return
        boundary = self.highest_sequence + (
            (sequence - self.highest_sequence + 32768) % 65536 - 32768) + 1
        if self.insertions and self.insertions[-1][0] == boundary:
            previous = self.insertions[-1]
            self.insertions[-1] = (boundary, previous[1] + count)
        else:
            self.insertions.append((boundary, count))
        if len(self.insertions) > 128:
            _boundary, count = self.insertions.pop(0)
            self.destination_sequence = (self.destination_sequence + count) & 65535

def peer_audio_contract(peer, previous=None, *, call_id=""):
    """Project a negotiated peer onto the complete per-leg audio contract."""
    from ...core.media.audio_contract import LocalAudioContract
    from ...core.sdp_types import RtpDtmfDirection
    incoming = tuple(peer.inbound_dtmf_formats)
    outgoing = tuple(peer.outbound_dtmf_formats)
    if not incoming and peer.dtmf_payload_type is not None:
        incoming = (RtpDtmfFormat(peer.dtmf_payload_type, peer.dtmf_clock_rate, peer.dtmf_events),)
    if not outgoing and peer.outbound_dtmf_payload_type is not None:
        outgoing = (RtpDtmfFormat(peer.outbound_dtmf_payload_type, peer.outbound_dtmf_clock_rate,
            peer.outbound_dtmf_events),)
    direction = ("sendrecv" if peer.can_send and peer.can_receive else
        "recvonly" if peer.can_send else "sendonly" if peer.can_receive else "inactive")
    fields = dict(remote_rtp_host=peer.advertised_host or peer.host, remote_rtp_port=int(peer.port),
        source_host=peer.signaling_host, audio_source_hint=peer.audio_source_hint, recv_format=peer.inbound_rtp_format,
        send_format=peer.outbound_rtp_format, recv_formats=peer.inbound_rtp_formats,
        send_formats=peer.outbound_rtp_formats, match_received_codec=peer.match_received_codec,
        local_audio_direction=direction, remote_audio_connection_held=peer.connection_held,
        recv_dtmf_formats=incoming, send_dtmf_formats=outgoing,
        dtmf_payload_type=peer.dtmf_payload_type, dtmf_clock_rate=peer.dtmf_clock_rate,
        dtmf_events=peer.dtmf_events, dtmf_direction=RtpDtmfDirection(
            recv=incoming[0] if incoming else None, send=outgoing[0] if outgoing else None),
        remote_audio_rtcp_host=peer.rtcp_host, remote_audio_rtcp_port=peer.rtcp_port,
        symmetric_rtcp=peer.symmetric_rtcp,
        audio_rtcp_min_interval=peer.rtcp_minimum_interval, audio_rtcp_allowed=peer.audio_rtcp_allowed)
    return replace(previous, **fields) if previous is not None else LocalAudioContract(call_id=call_id, **fields)


def audio_media_peer(media):
    contract = media.contract
    received = tuple(getattr(contract, "recv_dtmf_formats", ()))
    sent = tuple(getattr(contract, "send_dtmf_formats", ()))
    direction = getattr(contract, "dtmf_direction", None)
    receive = direction.recv if direction is not None else (received[0] if received else None)
    send = direction.send if direction is not None else (sent[0] if sent else None)
    return RtpPeer(host=media.remote_host, port=media.remote_port,
        advertised_host=contract.remote_rtp_host, signaling_host=contract.source_host,
        audio_source_hint=contract.audio_source_hint,
        symmetric_rtcp=contract.symmetric_rtcp,
        payload_type=contract.recv_format.payload_type, audio_format=contract.recv_format.audio_format,
        rtp_format=contract.recv_format, inbound_rtp_formats=tuple(contract.recv_formats),
        send_payload_type=contract.send_format.payload_type, send_audio_format=contract.send_format.audio_format,
        send_rtp_format=contract.send_format, outbound_rtp_formats=tuple(contract.send_formats),
        match_received_codec=bool(getattr(contract, "match_received_codec", False)),
        inbound_dtmf_formats=received, outbound_dtmf_formats=sent,
        dtmf_payload_type=receive.payload_type if receive else None,
        dtmf_clock_rate=receive.sample_rate if receive else 8000,
        dtmf_events=receive.events if receive else frozenset(),
        send_dtmf_payload_type=send.payload_type if send else None,
        send_dtmf_clock_rate=send.sample_rate if send else 8000,
        send_dtmf_events=send.events if send else frozenset(),
        can_send=media.can_receive, can_receive=media.can_send,
        connection_held=contract.remote_audio_connection_held,
        rtcp_host=contract.remote_audio_rtcp_host, rtcp_port=contract.remote_audio_rtcp_port,
        rtcp_minimum_interval=contract.audio_rtcp_min_interval,
        audio_rtcp_allowed=contract.audio_rtcp_allowed)


@asynccontextmanager
async def audio_reconfiguration_guard(*owners, deadline=None):
    """Serialize accepted revisions with the actual leg's in-flight event."""
    legs = {}
    for owner in owners:
        for leg in ((owner.left_media, owner.right_media) if isinstance(owner, SipRtpRelay) else (owner,)):
            if hasattr(leg, "_dtmf_lock"):
                legs[id(leg)] = leg
    acquired = []
    try:
        async with asyncio.timeout_at(deadline):
            for leg in sorted(legs.values(), key=id):
                await leg._dtmf_lock.acquire()
                acquired.append(leg._dtmf_lock)
                if leg.closed or leg.stream.quiesced:
                    raise RuntimeError("The signaling leg ended during media preparation")
            yield
    finally:
        for lock in reversed(acquired):
            lock.release()


class SipRtpRelay:
    """An encoded/PCM connection; UDP, codecs and clocks remain on the legs."""

    media_plan = ConnectionMediaPlan(PortMedia.RTP, PortMedia.RTP)

    def __init__(self, *, left_media, right_media, debug=False, debug_capture=False,
                 capture_directory=None, capture_name="", on_dtmf=None,
                 on_dtmf_fallback=None, on_info_dtmf=None,
                 on_media_route_changed=None, on_media_processing_changed=None):
        if left_media is right_media:
            raise ValueError("An audio connection needs two different legs")
        self.left_media, self.right_media = left_media, right_media
        self.waiting = ConversationWait(left_media, right_media, self.select_wait, self._feed_progress)
        self.wait_output = WaitingOutput()
        self._peers = {"left": audio_media_peer(left_media), "right": audio_media_peer(right_media)}
        self._contracts = {"left": left_media.contract, "right": right_media.contract}
        self.debug, self.capture_directory = bool(debug), capture_directory
        self.debug_capture = bool(debug_capture and capture_directory is not None)
        if debug_capture and capture_directory is None:
            _LOGGER.warning("SIP audio capture disabled: no Home Assistant media directory")
        self.on_dtmf, self.on_dtmf_fallback = on_dtmf, on_dtmf_fallback
        self.on_info_dtmf = on_info_dtmf
        self.on_media_route_changed, self.on_media_processing_changed = on_media_route_changed, on_media_processing_changed
        self._stop_requested = self._released = False
        self._connection = None
        self._prepare_signaling: Callable[[SipRtpRelay], None] | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._stop_task = None
        self.video_upgrade = ConnectionVideoUpgrade()
        self._stop_signal = asyncio.Event()
        self._dtmf_tasks, self._dtmf_report_maps, self._dtmf_fallback_presses = set(), {}, {}
        self._nat_starters = {}
        self._cn_timers = {}
        self._cn_generations = {"left": 0, "right": 0}
        self._audio_observers = {}
        self.video_relay = None
        # Outcome of optional video preparation belongs to this connection;
        # it is independent of the two accepted wire contracts.
        self.video_failure_reason = ""
        self.video_holds = ()
        self.left_to_right_clock, self.right_to_left_clock = _PayloadRelayClock(), _PayloadRelayClock()
        self.left_to_right_passthrough = (not self.debug_capture and payload_relay_compatible(
            left_media.receiver.selected_format, right_media.encoder.fmt))
        self.right_to_left_passthrough = (not self.debug_capture and payload_relay_compatible(
            right_media.receiver.selected_format, left_media.encoder.fmt))
        self.forwarded = self.dropped = self.drop_connection_hold = self.debug_capture_dropped_writes = 0
        for side in ("left", "right"):
            for suffix in ("rx_packets", "rx_bytes", "tx_packets", "tx_bytes", "dtmf_tx_events"):
                setattr(self, f"{side}_{suffix}", 0)
        self._capture_buffers, self._capture_paths, self._capture_formats = {}, {}, {}
        self._capture_frames, self._capture_snapshot = {"left": 0, "right": 0}, {}
        if self.debug_capture:
            self._prepare_debug_capture(capture_name)

    def select_wait(self, target, kind, country):
        # The referring phone can send BYE immediately after REFER. Only
        # the listener's captured attachment must remain current to play.
        if self._stop_requested:
            return
        selected = next((token for token in self.prepared_attachments[:2]
            if token.attachment.current and (target is None or token.stream is target)), None)
        if selected is None:
            return
        if selected.stream.control is not None:
            selected.stream.control.post("waiting", False, kind, country)
            return
        previous = self.wait_output.target
        self.wait_output.stop()
        for side, port, clock in (
                ("left", self.right_media, self.left_to_right_clock),
                ("right", self.left_media, self.right_to_left_clock)):
            if port is previous or port is target:
                # Resume direct forwarding relative to the sender's advanced
                # sequence/timestamp, never the offset before hold.
                self._cancel_comfort_noise(side)
                clock.reset()
                port.reset_pcm_input()
        if target is not None and target.can_send:
            self.wait_output.start(target, kind, country,
                current=lambda: selected.attachment.current and not self._stop_requested,
                output_format=lambda: target.output_format, send=target.send_pcm)

    def _feed_progress(self, target, pcm):
        if self._stop_requested or target.attachment is None or target.attachment.owner is not self:
            return
        if target.control is not None:
            target.control.post("waiting_pcm", data=pcm)
        elif self.wait_output.target is target:
            self.wait_output.feed(pcm)

    def _peer(self, side):
        media = getattr(self, side + "_media")
        if self._contracts[side] is not media.contract:
            self._peers[side], self._contracts[side] = audio_media_peer(media), media.contract
        peer = self._peers[side]
        peer.host, peer.port, peer.rx_ssrc = media.remote_host, media.remote_port, media.receiver.source_ssrc
        peer.sequence, peer.timestamp, peer.ssrc = media.sender.sequence, media.sender.timestamp, media.sender.ssrc
        return peer

    @property
    def left(self):
        return self._peer("left")

    @property
    def right(self):
        return self._peer("right")

    @property
    def left_port(self):
        return self.left_media.local_port

    @property
    def right_port(self):
        return self.right_media.local_port

    @property
    def left_transport(self):
        return self.left_media.transport

    @property
    def right_transport(self):
        return self.right_media.transport

    @property
    def left_decoder(self):
        return self.left_media.receiver

    @property
    def right_decoder(self):
        return self.right_media.receiver

    @property
    def left_encoder(self):
        return self.left_media.encoder

    @property
    def right_encoder(self):
        return self.right_media.encoder

    @property
    def audio_rtcp(self):
        return {side: leg.rtcp for side, leg in (("left", self.left_media), ("right", self.right_media)) if leg.rtcp}

    def _prepare_connections(self, *, left_update=None, right_update=None):
        updates = {"left": left_update, "right": right_update}
        return MediaConnection(*(getattr(self, side + "_media").prepare_consumer(self,
            on_packet=lambda leg, packet, fmt, changed, side=side: self._packet(side, leg, packet, fmt, changed),
            on_pcm=lambda pcm, fmt, side=side: self._pcm(side, pcm, fmt),
            native_pcm=True,
            media_update=updates[side],
            on_dtmf=lambda report, side=side: self._dtmf(side, report),
            on_discontinuity=lambda side=side: self._discontinuity(side)) for side in ("left", "right")))

    async def prepare(self, *, left_update=None, right_update=None):
        if self._stop_requested:
            raise RuntimeError("The audio connection has ended")
        await asyncio.gather(self.left_media.start(), self.right_media.start())
        if self._stop_requested:
            raise RuntimeError("The audio connection ended while preparing")
        self._connection = self._prepare_connections(left_update=left_update, right_update=right_update)
        if self._prepare_signaling is not None:
            self._prepare_signaling(self)
        return self

    def prepare_signaling(self, prepare: Callable[[SipRtpRelay], None]) -> None:
        if self._connection is not None:
            raise RuntimeError("The signaling strategy must precede connection preparation")
        self._prepare_signaling = prepare

    def validate(self):
        if self._stop_requested or self._connection is None:
            raise RuntimeError("The audio connection is not prepared")
        self._connection.validate()

    @property
    def prepared_attachments(self):
        return self._connection.prepared if self._connection is not None else ()

    def activate(self):
        prepared = self.prepared_attachments
        if not prepared or not all(item.attachment.current for item in prepared):
            raise StaleMediaConnection("The prepared audio connection was not committed")
        self._connection.attachments = tuple(item.attachment for item in prepared)
        self._start_nat()

    def commit(self):
        self.validate()
        self._connection.commit()
        from .dialog_signaling import publish_connection_identity
        publish_connection_identity(self.prepared_attachments)
        self._start_nat()

    async def start(self):
        async with self._lifecycle_lock:
            if self.connected:
                return
            await self.prepare()
            self.commit()
            if self.video_relay is not None:
                await self.video_relay.start()

    @property
    def connected(self):
        return bool(self._connection and self._connection.attachments
                    and all(item.current for item in self._connection.attachments))

    async def stop(self):
        if self._stop_task is None:
            self._stop_requested = self._released = True
            self.wait_output.stop()
            self.video_upgrade.close()
            for starter in self._nat_starters.values():
                starter.cancel()
            self._nat_starters.clear()
            self.left_to_right_clock.reset()
            self.right_to_left_clock.reset()
            self._stop_signal.set()
            if self._connection is not None:
                self._connection.detach()
            for remove, on_end in tuple(self._audio_observers.items()):
                remove()
                if on_end is not None:
                    on_end("media_ended")
            for side in ("left", "right"):
                self._cancel_comfort_noise(side)
            for task in tuple(self._dtmf_tasks):
                task.cancel()
            self._stop_task = create_deferred_task(self._finish_stop(), name="voip-audio-connection-stop")
        await async_wait_for_cleanup(self._stop_task)

    async def _finish_stop(self):
        self.on_media_route_changed = None
        self.on_media_processing_changed = None
        # A sent SIP offer may already have changed the peer's contract. Let
        # its owner settle that result; the stopped-connection guard prevents
        # publication of video. Terminal session cleanup owns cancellation.
        task = self.video_upgrade.task
        if task is not None and task is not asyncio.current_task():
            await asyncio.gather(task, return_exceptions=True)
        await asyncio.gather(*tuple(self._dtmf_tasks), return_exceptions=True)
        await self.wait_output.close()
        children = (*((self.video_relay,) if self.video_relay is not None else ()), *self.video_holds)
        self.video_relay = None
        self.video_holds = ()
        results = await asyncio.gather(*(child.stop() for child in children), return_exceptions=True)
        for error in results:
            if isinstance(error, BaseException):
                _LOGGER.warning("Media consumer cleanup failed: %s", type(error).__name__)
        reserved = False
        try:
            self._detach_debug_capture_snapshot()
            if self._capture_snapshot:
                reserved = try_reserve_debug_capture_write()
                if reserved:
                    await asyncio.to_thread(self._write_debug_capture_files)
                else:
                    self.debug_capture_dropped_writes += 1
        except (Exception, asyncio.CancelledError):
            _LOGGER.warning("Audio debug capture write failed", exc_info=True)
        finally:
            if reserved:
                release_debug_capture_write()
            self._capture_snapshot.clear()

    def prepare_peer_reconfiguration(self, side, peer):
        leg = getattr(self, side + "_media")
        prepared = leg.prepare_media_update(peer_audio_contract(peer, leg.contract))
        def apply(*, notify=True):
            if self._stop_requested:
                raise StaleMediaConnection("The audio connection ended")
            prepared.commit(notify=notify)
            self._peers[side], self._contracts[side] = peer, leg.contract
        return PreparedRtpPeerUpdate(apply, prepared.discard, prepared.validate,
            apply_deferred=lambda: apply(notify=False), notify=prepared.finish)

    def reconfigure_peer(self, side, peer):
        self.prepare_peer_reconfiguration(side, peer)()

    def media_reconfiguration_guard(self, *, deadline=None):
        return audio_reconfiguration_guard(self, deadline=deadline)

    def observe_audio(self, callback, on_error=None):
        def receive(side, pcm, fmt):
            if self.connected and not self._stop_requested:
                callback(side, pcm, fmt)
        def failed(reason):
            if remove in self._audio_observers:
                remove()
                if on_error is not None:
                    on_error(reason)
        removes = [getattr(self, side + "_media").observe_pcm(
            lambda pcm, fmt, side=side: receive(side, pcm, fmt), failed) for side in ("left", "right")]
        def remove():
            self._audio_observers.pop(remove, None)
            for unsubscribe in removes:
                unsubscribe()
        self._audio_observers[remove] = on_error
        return remove

    def _discontinuity(self, side):
        self._cancel_comfort_noise(side)
        clock = self.left_to_right_clock if side == "left" else self.right_to_left_clock
        clock.reset()
        source = getattr(self, side + "_media")
        target = self.right_media if side == "left" else self.left_media
        target.reset_pcm_input()
        if source.receiver.last_gap_ms:
            rtp.use_audio_clock(target.sender, target.encoder.fmt.rtp_clock_rate)
            target.sender.timestamp = rtp.next_timestamp(target.sender.timestamp,
                round(source.receiver.last_gap_ms * target.encoder.fmt.rtp_clock_rate / 1000))

    @staticmethod
    def _pcm_pending(source, target):
        consumer = source.attachment
        return (source.receiver.has_pending_pcm or target.encoder.has_pending_pcm or target.has_pending_pcm
                or consumer is not None and consumer.converter is not None and consumer.converter.has_pending_pcm)

    def _packet(self, side, source, packet, fmt, changed):
        if not self.connected or self._stop_requested:
            return True
        if fmt.encoding != "CN":
            self._cancel_comfort_noise(side)
        target = self.right_media if side == "left" else self.left_media
        if self.wait_output.target is target:
            # Decode until we can distinguish actual remote hold music from
            # silence or comfort noise. Never forward a simultaneous packet.
            return False
        if self.wait_output.held is target and fmt.encoding != "CN":
            self.wait_output.remote_frame()
        outgoing = target.encoder.fmt
        clock = self.left_to_right_clock if side == "left" else self.right_to_left_clock
        setattr(self, side + "_rx_packets", getattr(self, side + "_rx_packets") + 1)
        setattr(self, side + "_rx_bytes", getattr(self, side + "_rx_bytes") + len(packet.payload) + 12)
        binding = (source.media_generation, target.media_generation, outgoing)
        if changed or (clock.binding is not None and binding != clock.binding):
            clock.reset()
        frames = ()
        compatible = not self.debug_capture and not self._pcm_pending(source, target)
        if compatible and fmt.encoding == outgoing.encoding == "G723":
            from ...core.g723_codec import g723_permitted_sizes

            frames = packet.frames
            allowed = g723_permitted_sizes(outgoing.fmtp)
            compatible = all(len(frame) in allowed for frame in frames)
        direct = compatible and payload_relay_compatible(fmt, outgoing,
            payload_size=len(packet.payload), packet_ms=packet.duration_ms if frames else None)
        # A law change is still a codec conversion. Only complete, equally
        # sized G.711 packets can use a byte map instead of the PCM adapter.
        table = LAW_TRANSLATIONS.get((fmt.encoding, outgoing.encoding)) if compatible and not direct else None
        if table and (fmt.sample_rate != 8000 or outgoing.sample_rate != 8000
                or fmt.channels != outgoing.channels or fmt.frame_ms != outgoing.frame_ms
                or fmt.fmtp or outgoing.fmtp or len(packet.payload) != outgoing.rtp_timestamp_step * outgoing.channels):
            table = None
        ordered = clock.packetizer is not None or source.receiver.has_pending_media
        shape = packet_shape(outgoing if table else fmt, outgoing) if compatible and (ordered or not direct) else None
        if ordered or shape:
            # A packet that joins or splits other packets must first pass the
            # leg's existing bounded reorder window. Never queue a second copy.
            def consume():
                if self.wait_output.target is target:
                    return True
                if (self._stop_requested or not self.connected or binding !=
                        (source.media_generation, target.media_generation, target.encoder.fmt)):
                    return None
                pending = self._pcm_pending(source, target) or (table and clock.packetizer and clock.packetizer.tail)
                return self._forward_packet(side, source, target, clock, packet, fmt, False,
                    shape=None if pending else shape, binding=binding, frames=frames, direct_match=direct, table=table)
            return consume
        return self._forward_packet(side, source, target, clock, packet, fmt, direct)

    def _emit_ready(self, side, target, clock):
        if clock.ready:
            self._emit_encoded(side, target, clock.ready.popleft())
            return len(clock.ready)
        self._sent("right" if side == "left" else "left", target.send_queued_pcm())
        return target.queued_pcm_frames

    def _pace(self, side, target, clock, samples, rate):
        """Share one destination cadence across ordered encoded or PCM inputs."""
        if clock.timer is not None:
            return
        outgoing = target.encoder.fmt
        # Compare actual packet durations in integral units of a common clock.
        incoming = samples * outgoing.rtp_clock_rate
        quantum = outgoing.rtp_timestamp_step * rate
        if (clock.deadline is None and quantum % incoming == 0
                and (len(clock.ready) or target.queued_pcm_frames) == 1):
            # One-to-one conversions and exact joins are already paced by the source.
            self._emit_ready(side, target, clock)
            return
        source = self.left_media if side == "left" else self.right_media
        clock.binding = (source.media_generation, target.media_generation, outgoing)
        loop = asyncio.get_running_loop()
        now = loop.time()
        period = outgoing.frame_ms / 1000
        if clock.deadline is None or now - clock.deadline >= period:
            # The earliest uniform start after the first input is B - gcd(A, B).
            # Subtract the whole A intervals already spent filling the first B.
            delay = (quantum % incoming or incoming) - gcd(quantum, incoming)
            clock.deadline = now + delay / (rate * outgoing.rtp_clock_rate)
        capacity = (incoming + quantum - 1) // quantum
        recovering = False

        def tick():
            nonlocal recovering
            clock.timer = None
            if (self._stop_requested or not self.connected or clock.binding !=
                    (source.media_generation, target.media_generation, target.encoder.fmt)):
                clock.reset()
                return
            remaining = self._emit_ready(side, target, clock)
            # One source packet can supply at most capacity outputs. Once
            # there is a backlog, catch up until it clears, otherwise the
            # excess latency of the last buffered packet persists indefinitely.
            recovering = recovering or remaining > capacity
            earliest = loop.time() + period / 2
            clock.deadline = (earliest if recovering else
                              max(clock.deadline + period, earliest))
            if remaining:
                clock.timer = loop.call_at(clock.deadline, tick)
            elif incoming % quantum == 0 and not recovering:
                clock.deadline = None

        if clock.deadline <= now:
            tick()
        else:
            clock.timer = loop.call_at(clock.deadline, tick)

    def _emit_encoded(self, side, target, output):
        payload, stamp, marker = output
        sent = target.send_payload(payload, target.encoder.fmt, timestamp=stamp, marker=marker)
        self._sent("right" if side == "left" else "left", sent, len(payload))

    def _flush_encoded(self, side, target, clock):
        # A codec transition or shared telephone event ends the audio segment.
        clock.cancel_timer()
        for _ in range(len(clock.ready) or target.queued_pcm_frames):
            self._emit_ready(side, target, clock)
        if clock.packetizer and (last := clock.packetizer.flush()):
            self._emit_encoded(side, target, last)

    def _forward_packet(self, side, source, target, clock, packet, fmt, direct, *,
                        shape=None, binding=None, frames=(), direct_match=False, table=None):
        outgoing = target.encoder.fmt
        previous_route, previous_formats = self.media_route, self._audio_diagnostic_formats()
        previous = self.left_to_right_passthrough if side == "left" else self.right_to_left_passthrough
        if rtp.use_audio_clock(target.sender, outgoing.rtp_clock_rate):
            clock.reset()
        # A non-real-time sender cannot grow the queue without limit. Admit
        # up to one maximum input duration of backlog before rejecting more.
        if (clock.timer is not None and
                (len(clock.ready) or target.queued_pcm_frames) * outgoing.frame_ms >= MAX_FRAME_MS):
            self.dropped += 1
            return True
        if direct or shape:
            if not previous and clock.encoded_operation is None:
                target.sender.timestamp = rtp.next_timestamp(target.sender.timestamp,
                    round(source.receiver.unrendered_gap_ms(packet) * outgoing.rtp_clock_rate / 1000))
                clock.reset()
            clock.observe_format(fmt)
            if direct:
                # One-to-one copies preserve sequence holes and late packets.
                sequence = clock.map_sequence(packet, target.sender.sequence)
                stamp = clock.map(packet.timestamp, target.sender.timestamp)
                sent = target.send_payload(packet.payload, outgoing, timestamp=stamp, sequence=sequence, marker=packet.marker)
                self._sent("right" if side == "left" else "left", sent, len(packet.payload))
                clock.encoded_operation = "forwarded"
            else:
                # The sender allocates a sequence per emitted packet. Keep the
                # source timestamp offset, including gaps and telephone events.
                if clock.packetizer is None:
                    clock.packetizer = EncodedPacketizer(shape)
                    clock.binding = binding
                    clock.source_sequence = None
                packer = clock.packetizer
                stamp = clock.map(packet.timestamp, target.sender.timestamp)
                ticks = round(packet.audio_duration_ms(fmt) * fmt.rtp_clock_rate / 1000)
                if (direct_match or table) and not packer.tail:
                    payload = packet.payload.translate(table) if table else packet.payload
                    clock.ready.append((payload, stamp, packet.marker))
                    clock.encoded_operation = "codec_converted" if table else "forwarded"
                else:
                    clock.encoded_operation = ("forwarded" if not packer.tail and ticks == shape.ticks
                                               else "repacketized")
                    clock.ready.extend(packer.push(packet.payload, stamp, ticks, packet.marker, frames))
                if clock.ready:
                    self._pace(side, target, clock, ticks, fmt.rtp_clock_rate)
        else:
            if clock.packetizer is not None:
                self._flush_encoded(side, target, clock)
                clock.reset()
            clock.observe_format(fmt)
            clock.encoded_operation = None
            if previous:
                source.receiver.resume_pcm()
        encoded = direct or shape is not None
        setattr(self, "left_to_right_passthrough" if side == "left" else "right_to_left_passthrough",
                encoded and table is None)
        if self.on_media_route_changed is not None and previous_route != self.media_route:
            self.on_media_route_changed(self.media_route)
        if self.on_media_processing_changed is not None and previous_formats != self._audio_diagnostic_formats():
            self.on_media_processing_changed()
        return encoded

    def _sent(self, side, sent, size=0):
        if sent:
            self.forwarded += int(sent)
            setattr(self, side + "_tx_packets", getattr(self, side + "_tx_packets") + int(sent))
            setattr(self, side + "_tx_bytes", getattr(self, side + "_tx_bytes") + size + 12)
        else:
            self.dropped += 1

    def _pcm(self, side, pcm, fmt):
        if not self.connected or self._stop_requested:
            return
        self._capture_pcm(side, pcm)
        target = self.right_media if side == "left" else self.left_media
        clock = self.left_to_right_clock if side == "left" else self.right_to_left_clock
        if self.wait_output.target is target:
            source = self.left_media if side == "left" else self.right_media
            if self.wait_output.suppress(target, pcm, fmt, comfort=source.receiver.comfort_noise_active):
                return
        if target.queue_pcm(pcm, fmt):
            samples = len(pcm) // (fmt.channels * fmt.container_bytes_per_sample)
            self._pace(side, target, clock, samples, fmt.sample_rate)
        self._arm_comfort_noise(side)

    def _arm_comfort_noise(self, side):
        source = getattr(self, side + "_media")
        if side in self._cn_timers or not source.receiver.comfort_noise_active or not self.connected:
            return
        self._cn_generations[side] += 1
        self._cn_timers[side] = asyncio.get_running_loop().call_later(
            source.receiver.comfort_noise_packet_ms / 1000, self._comfort_noise_tick,
            side, source.receiver, self._cn_generations[side])

    def _cancel_comfort_noise(self, side):
        handle = self._cn_timers.pop(side, None)
        if handle is not None:
            handle.cancel()
        self._cn_generations[side] += 1

    def _comfort_noise_tick(self, side, receiver, generation):
        source = getattr(self, side + "_media")
        if self._cn_generations[side] != generation or source.receiver is not receiver:
            return
        self._cn_timers.pop(side, None)
        if self.connected and not self._stop_requested:
            source.tick_pcm()
            self._arm_comfort_noise(side)

    def _start_nat(self):
        # STUN discovered a public mapping, but a port-restricted router
        # can still drop RTP until this socket sends to the actual peer.
        from ...core.transactions import after_commit
        for side, leg in (("left", self.left_media), ("right", self.right_media)):
            if leg.nat_traversal and leg.control is None:
                after_commit(lambda side=side: self._prime_nat(side, 0))

    def _prime_nat(self, side, sent):
        leg = getattr(self, side + "_media")
        self._nat_starters.pop(side, None)
        # Real traffic in either direction has already established the path.
        if (leg.rx_packets or leg.tx_packets != sent or not leg.can_receive
                or leg.has_pending_pcm or leg.contract.audio_source_hint):
            return
        if not self.prime_silence(side):
            return
        leg.counters["rtp_startup"] = leg.tx_packets
        # Give a lost opener one more packet at the negotiated cadence.
        # Allow a slow answerer to start listening before going idle.
        if sent == 0:
            interval = leg.encoder.fmt.frame_ms / 1000
        elif sent == 1:
            interval = 0.5
        else:
            interval = 15.0  # RFC 6263 section 7, UDP
        self._nat_starters[side] = asyncio.get_running_loop().call_later(
            interval, self._prime_nat, side, leg.tx_packets)

    def prime_silence(self, side):
        leg = getattr(self, side + "_media")
        # A one-shot NAT probe is not an elapsed playout tick. A disabled or
        # superseded consumer must leave the permanent sender clock intact.
        if self._stop_requested or not self.connected or not leg.can_send:
            return False
        fmt = leg.encoder.input_format
        return bool(leg.send_pcm(bytes(fmt.nominal_frame_bytes), fmt))

    def _dtmf(self, side, report):
        if not self.connected or self._stop_requested:
            return
        if report.first and report.shared_audio:
            clock = self.left_to_right_clock if side == "left" else self.right_to_left_clock
            target = self.right_media if side == "left" else self.left_media
            source = self.left_media if side == "left" else self.right_media
            if clock.binding == (source.media_generation, target.media_generation, target.encoder.fmt):
                self._flush_encoded(side, target, clock)
        if report.first and self.on_dtmf is not None:
            self.on_dtmf(side, report.digit, "rtp_event")
        source, target = getattr(self, side), self.right if side == "left" else self.left
        self._relay_dtmf_report(side, source, target, report)

    def _relay_dtmf_report(self, side, source, destination, report):
        destination_side = "right" if side == "left" else "left"
        leg = getattr(self, destination_side + "_media")
        fmt = leg.outgoing_dtmf_format()
        if fmt is None or telephone_event_code(report.digit) not in fmt.events:
            self._collect_dtmf_fallback(side, source, destination, report)
            return
        shared = fmt.sample_rate == leg.encoder.fmt.rtp_clock_rate
        sender = leg.event_sender(fmt.sample_rate)
        key = (side, report.ssrc, report.timestamp, report.digit)
        mapping = self._dtmf_report_maps.get(key)
        if mapping is None:
            mapping = (leg.contract, sender.timestamp, 0, sender.ssrc)
            self._dtmf_report_maps[key] = mapping
            if len(self._dtmf_report_maps) > 256:
                del self._dtmf_report_maps[next(iter(self._dtmf_report_maps))]
        contract, timestamp, previous_segment, ssrc = mapping
        if contract is not leg.contract:
            return
        duration = max(1, round(report.duration * fmt.sample_rate / report.sample_rate))
        sent = 0
        for offset, segment_duration, ended in telephone_event_segments(duration,
                previous_segment=previous_segment, end=report.end):
            packet = rtp.RtpPacket(fmt.payload_type, sender.sequence,
                rtp.next_timestamp(timestamp, offset), ssrc,
                build_telephone_event_payload(report.digit, duration=segment_duration, end=ended, volume=report.volume),
                marker=report.marker and offset == 0)
            if not leg.send_event_packet(packet, fmt.sample_rate):
                return
            sender.sequence = rtp.next_sequence(sender.sequence)
            sent += 1
        self._dtmf_report_maps[key] = (contract, timestamp, (duration - 1) // 65535, ssrc)
        if shared:
            highest = getattr(self, side + "_media").receiver.receive_state.highest
            if highest is not None:
                clock = self.left_to_right_clock if side == "left" else self.right_to_left_clock
                clock.inserted_after(highest, sent - int(report.shared_audio))
        elapsed = (sender.timestamp - timestamp) & 0xFFFFFFFF
        if report.end and elapsed < duration:
            if shared and report.shared_audio:
                receiver = getattr(self, side + "_media").receiver
                receiver.account_rendered_event((duration - elapsed) * 1000 / fmt.sample_rate)
            sender.timestamp = rtp.next_timestamp(timestamp, duration + (0 if shared else fmt.sample_rate // 20))
        if report.first:
            setattr(self, destination_side + "_dtmf_tx_events", getattr(self, destination_side + "_dtmf_tx_events") + 1)

    def relay_dtmf(self, source_side, digit, *, duration_ms=160):
        if source_side not in {"left", "right"}:
            return False
        side = "right" if source_side == "left" else "left"
        selected = getattr(self, side + "_media").outgoing_dtmf_format()
        rtp_event = selected is not None and telephone_event_code(digit) in selected.events
        return self.schedule_dtmf(side, digit, duration_ms=duration_ms) is not None and rtp_event

    def schedule_dtmf(self, destination_side, digit, *, duration_ms=160):
        if not self.connected or destination_side not in {"left", "right"}:
            return None
        leg = getattr(self, destination_side + "_media")
        async def fallback(digit, *, duration_ms):
            return await self._send_dtmf_fallback("right" if destination_side == "left" else "left", digit, duration_ms)
        selected = leg.outgoing_dtmf_format()
        rtp_event = selected is not None and telephone_event_code(digit) in selected.events
        task = leg.schedule_dtmf(digit, duration_ms=duration_ms, connection=leg.attachment,
            fallback=fallback if self.on_dtmf_fallback is not None else None, maximum_duration_ms=None)
        if task is not None:
            self._dtmf_tasks.add(task)
            def completed(task):
                self._dtmf_tasks.discard(task)
                if rtp_event and not task.cancelled() and task.exception() is None and task.result():
                    key = destination_side + "_dtmf_tx_events"
                    setattr(self, key, getattr(self, key) + 1)
            task.add_done_callback(completed)
        return task

    @property
    def media_route(self) -> str:
        """Describe the active audio processing, including capture conversion."""
        video_transcoding = self.video_relay is not None and self.video_relay.transcoding
        return "direct" if self.left_to_right_passthrough and self.right_to_left_passthrough and not video_transcoding else "ha_transcoding"

    def _audio_diagnostic_formats(self):
        """Read the admitted wire aliases and the current output encoders."""
        return (
            self.left_to_right_clock.source_format,
            self.right_encoder.fmt if self.right_encoder is not None else self.right.outbound_rtp_format,
            self.right_to_left_clock.source_format,
            self.left_encoder.fmt if self.left_encoder is not None else self.left.outbound_rtp_format,
            self.left_to_right_clock.encoded_operation,
            self.right_to_left_clock.encoded_operation,
        )

    @property
    def audio_operations(self) -> tuple[str, str]:
        """Describe committed processing from left and right, independently."""
        formats = self._audio_diagnostic_formats()
        result = []
        for source, target, incoming, outgoing, encoded_operation in (
            (self.left, self.right, formats[0], formats[1], formats[4]),
            (self.right, self.left, formats[2], formats[3], formats[5]),
        ):
            if not source.can_send or not target.can_receive or target.connection_held:
                result.append("inactive")
            elif incoming is None:
                result.append("unknown")
            elif encoded_operation is not None:
                result.append(encoded_operation)
            else:
                operations = plan_audio_flow(incoming, outgoing).operations
                resample = AudioOperation.RESAMPLE in operations
                transcode = AudioOperation.TRANSCODE in operations
                result.append(
                    "resampled_codec_converted" if resample and transcode else
                    "resampled" if resample else
                    "codec_converted" if transcode else
                    "repacketized" if AudioOperation.REPACKETIZE in operations else
                    "forwarded"
                )
        return tuple(result)


    def _prepare_debug_capture(self, capture_name: str) -> None:
        safe_name = capture_session_name(capture_name or f"relay_{self.left_port}_{self.right_port}")
        for side, fmt in (("left", self.left.audio_format), ("right", self.right.audio_format)):
            path = self.capture_directory / f"{safe_name}_{side}_rx.wav"
            self._capture_buffers[side] = bytearray()
            self._capture_paths[side] = path
            self._capture_formats[side] = fmt
            _LOGGER.debug("SIP RTP debug capture prepared side=%s path=%s format=%s", side, path, fmt.wire_token())

    def _capture_pcm(self, side: str, pcm: bytes) -> None:
        buffer = self._capture_buffers.get(side)
        if buffer is None:
            return
        fmt = self.left.audio_format if side == "left" else self.right.audio_format
        max_frames = int(fmt.sample_rate * _DEBUG_CAPTURE_SECONDS)
        current = self._capture_frames.get(side, 0)
        if current >= max_frames:
            return
        samples = len(pcm) // max(1, fmt.container_bytes_per_sample * fmt.channels)
        if current + samples > max_frames:
            keep = (max_frames - current) * fmt.container_bytes_per_sample * fmt.channels
            pcm = pcm[:keep]
            samples = max_frames - current
        buffer.extend(pcm)
        self._capture_frames[side] = current + samples

    def _detach_debug_capture_snapshot(self) -> None:
        """Freeze live capture buffers before any asynchronous teardown await."""

        self._capture_snapshot = {
            side: (
                bytes(pcm),
                self._capture_formats[side],
                self._capture_paths[side],
            )
            for side, pcm in list(self._capture_buffers.items())
            if side in self._capture_formats and side in self._capture_paths
        }
        self._capture_buffers.clear()
        self._capture_frames.clear()

    def _write_debug_capture_files(self) -> None:
        snapshot = dict(self._capture_snapshot)
        if not snapshot:
            return
        directory = next(iter(snapshot.values()))[2].parent
        with debug_capture_transaction(directory):
            published: list[Path] = []
            try:
                for side, (pcm, fmt, path) in snapshot.items():
                    temporary = capture_temp_path(path)
                    try:
                        sample_width, wav_payload = wav_pcm_payload(fmt, pcm)
                        with wave.open(str(temporary), "wb") as wav:
                            wav.setnchannels(fmt.channels)
                            wav.setsampwidth(sample_width)
                            wav.setframerate(fmt.sample_rate)
                            wav.writeframes(wav_payload)
                        commit_capture_file(temporary, path)
                        published.append(path)
                    finally:
                        with contextlib.suppress(OSError):
                            temporary.unlink()
                    _LOGGER.debug(
                        "SIP RTP debug capture wrote side=%s path=%s bytes=%d format=%s",
                        side,
                        path,
                        len(pcm),
                        fmt.wire_token(),
                    )
                prune_debug_captures(directory)
            except BaseException:
                for destination in published:
                    with contextlib.suppress(OSError):
                        destination.unlink()
                raise


    def attach_video_relay(self, relay: Any) -> None:
        """Attach one call-owned video relay to the audio relay lifecycle."""

        if self._released or self._stop_requested:
            raise RuntimeError("SIP RTP relay has already been stopped")
        if self.video_relay is not None and self.video_relay is not relay:
            raise RuntimeError("video relay already attached")
        self.video_relay = relay
        self.bind_video_processing_observer()

    def bind_video_processing_observer(self) -> None:
        """Project the current video owner's processing through this relay."""
        video = self.video_relay
        if (video is None or self._stop_requested
                or not hasattr(video, "on_media_processing_changed")):
            return

        def changed():
            if (self.video_relay is not video or self._stop_requested
                    or video.on_media_processing_changed is not changed):
                return
            callback = self.on_media_processing_changed
            if callback is not None:
                callback()

        video.on_media_processing_changed = changed


    def _collect_dtmf_fallback(self, side, source, destination, report) -> None:
        """Complete one decoded press, including segments and a missing final."""
        if self.on_dtmf_fallback is None or self._stop_requested:
            return
        key = (side, report.ssrc, report.timestamp, report.digit)
        press = self._dtmf_fallback_presses.get(key)
        if press is not None:
            if not press.completed:
                press.report = report
                press.updated.set()
            return
        press = _DtmfFallbackPress(report, source, destination)
        self._dtmf_fallback_presses[key] = press
        while len(self._dtmf_fallback_presses) > 256:
            retired = self._dtmf_fallback_presses.pop(next(iter(self._dtmf_fallback_presses)))
            if retired.task is not None and not retired.task.done():
                retired.task.cancel()

        async def complete():
            try:
                while not press.report.end:
                    press.updated.clear()
                    try:
                        async with asyncio.timeout(_DTMF_REPORT_IDLE_SECONDS):
                            await press.updated.wait()
                    except TimeoutError:
                        break
                if (self._stop_requested or source is not (self.left if side == "left" else self.right)
                        or destination is not (self.right if side == "left" else self.left)
                        or not destination.can_receive or destination.connection_held):
                    return
                duration_ms = max(1, round(press.report.duration * 1000 / press.report.sample_rate))
                await self._send_dtmf_fallback(side, press.report.digit, duration_ms)
            finally:
                press.completed = True

        press.task = create_deferred_task(complete(), name=f"voip-dtmf-press-{side}-{report.digit}")
        self._dtmf_tasks.add(press.task)
        press.task.add_done_callback(self._dtmf_tasks.discard)

    async def _send_dtmf_fallback(self, source_side, digit, duration_ms) -> bool:
        callback = self.on_dtmf_fallback
        if callback is None or self._stop_requested:
            return False
        try:
            accepted = bool(await callback(source_side, digit, duration_ms))
            if not accepted:
                _LOGGER.debug("SIP INFO DTMF fallback not accepted source=%s", source_side)
            return accepted
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("SIP INFO DTMF fallback failed source=%s", source_side)
            return False


    def snapshot(self) -> dict[str, Any]:
        snapshot = {
            "left_port": self.left_port,
            "right_port": self.right_port,
            "left_peer": f"{self.left.host}:{self.left.port}",
            "right_peer": f"{self.right.host}:{self.right.port}",
            "forwarded_packets": self.forwarded,
            "dropped_packets": self.dropped,
            "drop_connection_hold": self.drop_connection_hold,
            "debug_capture_dropped_writes": self.debug_capture_dropped_writes,
            "left_rx_packets": self.left_rx_packets,
            "left_rx_bytes": self.left_rx_bytes,
            "left_tx_packets": self.left_tx_packets,
            "left_tx_bytes": self.left_tx_bytes,
            "right_rx_packets": self.right_rx_packets,
            "right_rx_bytes": self.right_rx_bytes,
            "right_tx_packets": self.right_tx_packets,
            "right_tx_bytes": self.right_tx_bytes,
            "left_dtmf_tx_events": self.left_dtmf_tx_events,
            "right_dtmf_tx_events": self.right_dtmf_tx_events,
            "left_rx_format": self.left.audio_format.wire_token(),
            "left_tx_format": self.left.outbound_audio_format.wire_token(),
            "right_rx_format": self.right.audio_format.wire_token(),
            "right_tx_format": self.right.outbound_audio_format.wire_token(),
            "left_direction": self._peer_direction(self.left),
            "right_direction": self._peer_direction(self.right),
            "left_connection_held": self.left.connection_held,
            "right_connection_held": self.right.connection_held,
            "left_to_right_audio_path": (
                "payload_relay" if self.left_to_right_passthrough else "transcode"
            ),
            "right_to_left_audio_path": (
                "payload_relay" if self.right_to_left_passthrough else "transcode"
            ),
        }
        if self.video_relay is not None:
            snapshot["video"] = self.video_relay.snapshot()
        if self.debug:
            needed = []
            for source_name, source, destination in (
                ("left_to_right", self.left, self.right),
                ("right_to_left", self.right, self.left),
            ):
                passthrough = (
                    self.left_to_right_passthrough
                    if source_name == "left_to_right"
                    else self.right_to_left_passthrough
                )
                if not passthrough:
                    incoming = source.inbound_rtp_format
                    outgoing = destination.outbound_rtp_format
                    needed.append(
                        f"{source_name}: {incoming.encoding.upper()}/"
                        f"{incoming.sample_rate}/{incoming.channels}/"
                        f"{incoming.frame_ms} -> {outgoing.encoding.upper()}/"
                        f"{outgoing.sample_rate}/{outgoing.channels}/"
                        f"{outgoing.frame_ms}"
                    )
            if needed:
                snapshot["audio_transcoding"] = needed
        return snapshot

    @staticmethod
    def _peer_direction(peer: RtpPeer) -> str:
        if peer.can_send and peer.can_receive:
            return "sendrecv"
        if peer.can_send:
            return "sendonly"
        if peer.can_receive:
            return "recvonly"
        return "inactive"
