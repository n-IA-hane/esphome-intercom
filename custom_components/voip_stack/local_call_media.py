"""Shared local SIP audio transport for announcements and Assist."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from collections import ChainMap
from collections.abc import AsyncGenerator, Awaitable, Callable
import contextlib
import logging
import socket as socket
from typing import Any, TYPE_CHECKING

from homeassistant.core import HomeAssistant

from .core import rtp as rtp
from .core.audio_format import AudioFormat
from .core.audio_pcm import PcmFrameConverter as PcmFrameConverter
from .dtmf import build_telephone_event_payload as build_telephone_event_payload, send_rtp_dtmf_event as send_rtp_dtmf_event, telephone_event_code as telephone_event_code
from .queue_utils import put_drop_oldest
from .session_cleanup import async_wait_for_cleanup as async_wait_for_cleanup
from .sip_client import RtpPayloadEncoder as RtpPayloadEncoder, SipDialog
from .rtp_audio_receiver import RtpAudioReceiver as RtpAudioReceiver
from .sip_listener import SipInvite

if TYPE_CHECKING:
    from .media_ports import RtpPortReservation as RtpPortReservation

_LOGGER = logging.getLogger(__name__)

LOCAL_PCM_FORMAT = AudioFormat(16000, "s16le", 1, 20)
_RX_QUEUE_FRAMES = 50
_TX_QUEUE_FRAMES = 50
# SIP has no playout-complete acknowledgement. Keep the existing paced RTP
# silence flowing briefly after outgoing announcements so a normal peer jitter
# buffer can render the final speech before BYE. Baresip defaults to 100-200 ms.
_OUTGOING_PLAYOUT_TAIL_SECONDS = 0.2


@dataclass(frozen=True, slots=True)
class LocalAudioContract:
    """Negotiated media for a local application, independent of SIP direction."""

    call_id: str
    remote_rtp_host: str
    remote_rtp_port: int
    send_format: Any
    recv_format: Any
    recv_formats: tuple = ()
    send_formats: tuple = ()
    match_received_codec: bool = False
    local_audio_direction: str = "sendrecv"
    remote_audio_connection_held: bool = False
    remote_sdp: str = ""
    dtmf_payload_type: int | None = None
    dtmf_clock_rate: int = 8000
    dtmf_events: frozenset[int] = frozenset()
    recv_dtmf_formats: tuple = ()
    send_dtmf_formats: tuple = ()
    dtmf_direction: Any = None
    source_host: str = ""
    remote_audio_rtcp_host: str = ""
    remote_audio_rtcp_port: int = 0
    audio_rtcp_min_interval: float = 0
    audio_rtcp_allowed: bool = True

    @classmethod
    def from_dialog(cls, dialog):
        return cls.from_negotiated(dialog)

    @classmethod
    def from_negotiated(cls, source):
        """Project UAS/UAC negotiation into one complete per-leg audio contract."""
        if isinstance(source, cls):
            return source
        fields = {name: getattr(source, name) for name in cls.__dataclass_fields__
            if hasattr(source, name)}
        if "source_host" not in fields:
            fields["source_host"] = source.signaling_host or source.remote_host
        incoming = getattr(source, "recv_dtmf_format", None)
        if incoming is not None:
            fields.update(dtmf_payload_type=incoming.payload_type,
                dtmf_clock_rate=incoming.sample_rate, dtmf_events=incoming.events)
        return cls(**fields)


@dataclass(frozen=True, slots=True)
class ApplicationCallSource(LocalAudioContract):
    """An already established UAC peer retained by a PBX application.

    These are media and routing fields from the actual dialog, not an incoming
    SIP request. The existing client remains responsible for signaling.
    """

    caller: str = ""
    routing_caller: str = ""
    target: str = ""
    source_port: int = 0
    remote_audio_direction: str = "sendrecv"
    video_format: Any = None
    send_video_format: Any = None
    recv_video_format: Any = None
    answer_video_format: Any = None
    remote_video_rtp_host: str = ""
    remote_video_rtp_port: int = 0
    remote_video_rtcp_host: str = ""
    remote_video_rtcp_port: int = 0
    remote_video_rtcp_mux: bool = False
    remote_video_payload_types: tuple[int, ...] = ()
    remote_video_connection_held: bool = False
    peer_profile: str = ""
    received_via_trunk: bool = False
    trunk_id: str = ""
    max_forwards: int | None = None
    outbound_trunk_id: str = ""
    send_dtmf_payload_type: int | None = None
    send_dtmf_clock_rate: int | None = None
    send_dtmf_events: frozenset[int] | None = None

    @classmethod
    def from_client(cls, client, *, call_id, caller, target="", trunk_id="", allow_video=False,
                    outbound_trunk_id=""):
        return cls.from_peer_dialog(client.dialog, call_id=call_id, caller=caller, target=target,
                                    trunk_id=trunk_id, allow_video=allow_video,
                                    max_forwards=client.max_forwards, outbound_trunk_id=outbound_trunk_id)

    @classmethod
    def from_peer_dialog(cls, dialog, *, call_id, caller, target="", trunk_id="", allow_video=False,
                         max_forwards=None, outbound_trunk_id=""):
        from .core.sip import parse_sip_uri

        if dialog is None or (dialog.video_format is not None and not allow_video):
            raise ValueError("Retaining an application caller requires an established audio dialog")
        base = LocalAudioContract.from_dialog(dialog)
        fields = {name: getattr(base, name) for name in LocalAudioContract.__dataclass_fields__}
        fields["call_id"] = call_id
        return cls(**fields, caller=caller, routing_caller=parse_sip_uri(dialog.remote_uri).user,
            target=target, source_port=dialog.remote_sip_port,
            received_via_trunk=bool(trunk_id), trunk_id=trunk_id,
            max_forwards=max_forwards, outbound_trunk_id=outbound_trunk_id,
            remote_audio_direction=dialog.remote_audio_direction,
            video_format=dialog.video_format, send_video_format=dialog.send_video_format,
            recv_video_format=dialog.recv_video_format, answer_video_format=dialog.answer_video_format,
            remote_video_rtp_host=dialog.remote_video_rtp_host, remote_video_rtp_port=dialog.remote_video_rtp_port,
            remote_video_rtcp_host=dialog.remote_video_rtcp_host, remote_video_rtcp_port=dialog.remote_video_rtcp_port,
            remote_video_rtcp_mux=dialog.remote_video_rtcp_mux, remote_video_payload_types=dialog.remote_video_payload_types,
            remote_video_connection_held=dialog.remote_video_connection_held,
            send_dtmf_payload_type=dialog.send_dtmf_payload_type,
            send_dtmf_clock_rate=dialog.send_dtmf_clock_rate,
            send_dtmf_events=dialog.send_dtmf_events)


def source_dtmf_formats(source):
    """Read negotiated events from a dialog contract or an actual SIP offer."""
    from .core.sdp import RtpDtmfFormat, offered_dtmf_formats

    accepted = tuple(getattr(source, "recv_dtmf_formats", ()))
    if accepted:
        primary = getattr(source, "recv_dtmf_format", None)
        payload = primary.payload_type if primary is not None else getattr(source, "dtmf_payload_type", None)
        return tuple(sorted(accepted, key=lambda fmt: fmt.payload_type != payload))
    if isinstance(source, (LocalAudioContract, SipDialog)):
        return (RtpDtmfFormat(source.dtmf_payload_type, source.dtmf_clock_rate, source.dtmf_events),) if source.dtmf_payload_type is not None else ()
    if isinstance(source, SipInvite):
        return (source.recv_dtmf_format,) if source.recv_dtmf_format is not None else ()
    return tuple(offered_dtmf_formats(source.remote_sdp))


class LocalCallMedia:
    """Application PCM attachment to one permanent SIP audio leg."""

    def __init__(self, hass: HomeAssistant, *, invite, local_rtp_port: int,
                 reservation, on_complete, rtp_source=None, rtp_socket=None,
                 rtcp_socket=None, audio_leg=None, owner_leg_id=None, session_call_id=None) -> None:
        from .audio_media_leg import acquire_audio_leg
        from .media_ports import attach_leg_media

        self.hass = hass
        self.owner_leg_id = owner_leg_id or invite.call_id
        self.session_call_id = session_call_id or invite.call_id
        self._source_invite = invite
        self._source_contract = None
        self.reservation = reservation
        self.audio_leg = audio_leg or acquire_audio_leg(hass, invite, local_rtp_port,
            reservation=reservation, rtp_socket=rtp_socket, rtcp_socket=rtcp_socket,
            sender=rtp_source)
        if audio_leg is None:
            attach_leg_media(hass, self.session_call_id, self.owner_leg_id,
                "audio", self.audio_leg)
        if reservation is not None:
            reservation.release()
        self.local_rtp_port = self.audio_leg.local_port
        self.on_complete = on_complete
        self.on_dtmf = self.on_dtmf_fallback = None
        self.video_relay = None
        self.video_hold = None
        self.closed = asyncio.Event()
        self.rx_queue = asyncio.Queue(maxsize=_RX_QUEUE_FRAMES)
        self.tx_queue = asyncio.Queue(maxsize=_TX_QUEUE_FRAMES)
        self._consumer_task = self._tx_task = self._tts_task = None
        self._start_lock, self._stop_lock = asyncio.Lock(), asyncio.Lock()
        self._cleanup_done = asyncio.Event()
        self._completed = self._accepting_input = False
        self._last_output_deadline = 0.0
        self._prepared = self._attachment = None
        self.counters = ChainMap(dict(drop_rx_queue=0, rx_suppressed=0, tx_silence=0,
            pipeline_runs=0, speech_gate_opens=0), self.audio_leg.counters)

    @property
    def invite(self):
        accepted = self.audio_leg.contract
        if self._source_contract is not accepted:
            changes = {name: getattr(accepted, name) for name in LocalAudioContract.__dataclass_fields__
                       if name != "call_id" and name in self._source_invite.__dataclass_fields__}
            self._source_invite = replace(self._source_invite, **changes)
            self._source_contract = accepted
        return self._source_invite

    def update_source(self, invite):
        """Publish routing/video metadata while retaining the leg's audio contract."""
        self._source_invite = invite
        self._source_contract = None

    @property
    def decoder(self):
        return self.audio_leg.receiver

    @property
    def encoder(self):
        return self.audio_leg.encoder

    @property
    def rtp_source(self):
        return self.audio_leg.sender

    @property
    def transport(self):
        return self.audio_leg.transport

    @property
    def rtcp(self):
        return self.audio_leg.rtcp

    @property
    def remote_rtp_host(self):
        return self.audio_leg.remote_host

    @property
    def remote_rtp_port(self):
        return self.audio_leg.remote_port

    @property
    def remote_ssrc(self):
        return self.audio_leg.receiver.source_ssrc

    @property
    def can_receive(self):
        return self.audio_leg.can_receive

    @property
    def can_send(self):
        return self.audio_leg.can_send

    def _receive_pcm(self, frame, _format):
        if self.closed.is_set():
            return
        if not self._accepting_input:
            self.counters["rx_suppressed"] += 1
            return
        if put_drop_oldest(self.rx_queue, frame):
            self.counters["drop_rx_queue"] += 1

    def _receive_dtmf(self, report):
        if report.first and self.on_dtmf is not None:
            self.on_dtmf("left", report.digit, "rtp_event")

    def bind_application(self, application):
        """Connect application events to its prepared PCM consumer."""
        self.on_dtmf = application.handle_dtmf
        self.on_dtmf_fallback = application.send_dtmf_info
        self.private_dtmf = getattr(application, "private_dtmf", False)

    def prepare_media_update(self, updated):
        return self.audio_leg.prepare_media_update(updated)

    async def prepare(self):
        if self.closed.is_set() or self._cleanup_done.is_set():
            raise RuntimeError("The application audio connection has ended")
        await self.audio_leg.start()
        self._prepared = self.audio_leg.prepare_consumer(self,
            on_pcm=self._receive_pcm, pcm_format=LOCAL_PCM_FORMAT,
            on_dtmf=self._receive_dtmf, on_discontinuity=self._drain_rx)
        from .media_signaling import prepare_application_strategy
        self._prepared.attachment.signaling = prepare_application_strategy(
            self.hass, self.session_call_id, self)
        return self

    def validate(self):
        if self.closed.is_set() or self._prepared is None:
            raise RuntimeError("The application audio connection is not prepared")
        self._prepared.validate()

    def commit(self):
        self.validate()
        self._attachment = self._prepared.commit(flush=False)
        self.activate()
        self._prepared.finish()
        self.audio_leg.flush_pending()

    @property
    def prepared_attachments(self):
        return (self._prepared,) if self._prepared is not None else ()

    def activate(self):
        if self._prepared is None or not self._prepared.attachment.current:
            raise RuntimeError("The prepared application connection was not committed")
        self._attachment = self._prepared.attachment
        self._tx_task = self.hass.async_create_task(self._send_loop(), eager_start=False)
        self._start_application()

    async def start(self):
        async with self._start_lock:
            if self._attachment is not None and self._attachment.current:
                return
            await self.prepare()
            self.commit()

    async def stop(self):
        """Detach this app; the signaling leg keeps RTP, codecs and ports."""
        async with self._stop_lock:
            if self._cleanup_done.is_set():
                return
            self.closed.set()
            # A stopped sender cannot finish queued PCM. Wake both drainers
            # and blocked producers without admitting audio after detachment.
            self.tx_queue.shutdown(immediate=True)
            if self._attachment is not None:
                self._attachment.detach()
            current = asyncio.current_task()
            tasks = [task for task in (self._consumer_task, self._tts_task, self._tx_task)
                     if task is not None and task is not current]
            for task in tasks:
                task.cancel()
            try:
                await asyncio.gather(*tasks, return_exceptions=True)
                if self.video_relay is not None:
                    await self.video_relay.stop()
                if self.video_hold is not None:
                    await self.video_hold.stop()
            finally:
                self._cleanup_done.set()

    def schedule_dtmf(self, digit, *, duration_ms=160):
        return self.audio_leg.schedule_dtmf(digit, duration_ms=duration_ms,
            connection=self._attachment, fallback=self.on_dtmf_fallback)

    async def _send_loop(self):
        loop = asyncio.get_running_loop()
        deadline = loop.time()
        while not self.closed.is_set() and self._attachment.current:
            await asyncio.sleep(max(0, deadline - loop.time()))
            if self.closed.is_set() or not self._attachment.current:
                break
            queued = True
            try:
                pcm, fmt = self.tx_queue.get_nowait()
            except asyncio.QueueEmpty:
                fmt = self.audio_leg.encoder.input_format
                pcm = bytes(fmt.nominal_frame_bytes)
                queued = False
                self.counters["tx_silence"] += 1
            try:
                sent = self.audio_leg.send_pcm(pcm, fmt)
                if sent and queued:
                    self._last_output_deadline = loop.time() + fmt.frame_ms / 1000
            finally:
                if queued:
                    self.tx_queue.task_done()
            deadline += fmt.frame_ms / 1000
            if deadline <= loop.time():
                deadline = loop.time() + fmt.frame_ms / 1000

    @staticmethod
    def _tts_audio_output() -> dict[str, Any]:
        from homeassistant.components import tts

        return {
            tts.ATTR_PREFERRED_FORMAT: "s16le",
            tts.ATTR_PREFERRED_SAMPLE_RATE: 16000,
            tts.ATTR_PREFERRED_SAMPLE_CHANNELS: 1,
            tts.ATTR_PREFERRED_SAMPLE_BYTES: 2,
        }

    def _drain_rx(self) -> None:
        while not self.rx_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.rx_queue.get_nowait()

    async def input_pcm_stream(self):
        """Let one application consume the existing bounded decoded input."""
        if self._accepting_input:
            raise RuntimeError("Local call audio already has an input consumer")
        self._drain_rx()
        self._accepting_input = True
        try:
            while not self.closed.is_set():
                yield await self.rx_queue.get()
        finally:
            self._accepting_input = False

    def snapshot(self) -> dict[str, Any]:
        return {
            "call_id": self.invite.call_id,
            "local_rtp_port": self.local_rtp_port,
            "remote_rtp_host": self.invite.remote_rtp_host,
            "remote_rtp_port": self.remote_rtp_port,
            "local_audio_direction": self.invite.local_audio_direction,
            "remote_connection_held": self.invite.remote_audio_connection_held,
            **self.audio_leg.counters,
            **self.counters,
        }

    async def _enqueue_output(self, pcm, source_format) -> None:
        try:
            await self.tx_queue.put((pcm, source_format))
        except asyncio.QueueShutDown as error:
            raise ConnectionError("The call ended while queuing announcement audio") from error

    async def play_pcm_stream(self, chunks: AsyncGenerator[bytes], *, source_format=LOCAL_PCM_FORMAT) -> None:
        """Queue typed native PCM; the permanent leg performs needed conversion."""
        pending = bytearray()
        size = source_format.nominal_frame_bytes
        async for chunk in chunks:
            if self.closed.is_set():
                return
            pending.extend(chunk)
            while len(pending) >= size:
                await self._enqueue_output(bytes(pending[:size]), source_format)
                del pending[:size]
        if pending:
            pending.extend(bytes(size - len(pending)))
            await self._enqueue_output(bytes(pending), source_format)

    def start_consumer(self, consumer: Callable[[], Awaitable[None]]) -> None:
        """Attach one audio consumer without replacing the RTP transport."""
        if self.closed.is_set() or (
            self._consumer_task is not None and not self._consumer_task.done()
        ):
            raise RuntimeError("Local call media already has a consumer or is closed")
        self._consumer_task = self.hass.async_create_task(consumer())

    async def stop_consumer(self):
        """Detach application work while retaining the same RTP transport."""
        tasks = (self._consumer_task, self._tts_task)
        self._consumer_task = self._tts_task = None
        for task in tasks:
            if task is not None and task is not asyncio.current_task():
                task.cancel()
        await asyncio.gather(*(task for task in tasks if task is not None and task is not asyncio.current_task()),
                             return_exceptions=True)
        self._accepting_input = False

    def _start_application(self) -> None:
        """Attach the initial consumer under the transport startup lock."""

    async def drain_output(self) -> None:
        """Drain the last frame and a bounded silent RTP tail for remote playout."""
        await self.tx_queue.join()
        remaining = self._last_output_deadline + _OUTGOING_PLAYOUT_TAIL_SECONDS - asyncio.get_running_loop().time()
        if remaining > 0:
            await asyncio.sleep(remaining)
        if self.closed.is_set() or not self.can_send or self.transport is None:
            raise RuntimeError("The call ended or stopped accepting announcement audio")

    def discard_output(self) -> None:
        """Remove interrupted playback before another application takes over."""
        while not self.tx_queue.empty():
            self.tx_queue.get_nowait()
            self.tx_queue.task_done()
