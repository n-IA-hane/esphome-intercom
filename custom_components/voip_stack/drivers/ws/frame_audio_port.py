# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Permanent browser PCM transport with the common media attachment contract.

A CallLeg owns this port. Its mixer/application attachment and its authorized
browser document lease have independent lifetimes: reconnecting the document
never replaces the membership, and removing a membership never closes another
participant's transport. No RTP socket, payload type or SDP is manufactured.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

from ...core.media.connection import PortMedia
from ...core.audio_format import AudioFormat
from ...core.audio_pcm import PcmFrameConverter
from ...pbx.bridge.media_leg import MediaAttachment, MediaPort, StaleMediaConnection
from ...pbx.call.dtmf import DTMF_DIGITS

_LOGGER = logging.getLogger(__name__)


def _observer_ended(callback, reason):
    if callback is not None:
        try:
            callback(reason)
        except Exception:
            _LOGGER.exception("Frame audio observer cleanup failed")


class _FrameCounters(Mapping):
    """A live diagnostic view; applications may retain this mapping."""

    _names = ("rx_packets", "tx_packets", "rx_suppressed", "tx_suppressed", "tx_error", "dropped_frames")

    def __init__(self, port):
        self.port = port

    def __getitem__(self, name):
        if name not in self._names:
            raise KeyError(name)
        return getattr(self.port, name)

    def __iter__(self):
        return iter(self._names)

    def __len__(self):
        return len(self._names)


@dataclass(eq=False, slots=True)
class FrameAudioAttachment(MediaAttachment[None, bytes]):
    def detach(self):
        if not MediaAttachment.detach(self):
            return False
        self.stream.flush_pending()
        return True

    pcm_format: AudioFormat | None = None
    converter: PcmFrameConverter | None = None
    on_discontinuity: Callable | None = None
    on_dtmf: Callable | None = None


@dataclass(frozen=True, slots=True)
class FrameDtmfReport:
    """One admitted keypad press, without synthetic RTP packet identity."""

    digit: str
    duration_ms: int
    transport = "browser"
    first = True


@dataclass(eq=False, slots=True)
class FrameAudioLease:
    """One already-authorized WebSocket token on a permanent participant."""

    port: FrameAudioPort
    owner: object
    is_current: Callable[[], bool]
    frames: asyncio.Queue[tuple[MediaAttachment | None, bytes] | None] = field(
        default_factory=lambda: asyncio.Queue(maxsize=8))
    released: asyncio.Event = field(default_factory=asyncio.Event)
    owner_token: object = field(init=False)
    direct: object | None = None

    def __post_init__(self):
        self.owner_token = self.owner.token

    @property
    def current(self) -> bool:
        return (self.port.document is self and not self.port.closed and not self.port.quiesced
            and not self.released.is_set() and not self.owner.handoff_requested.is_set()
            and self.owner.token is self.owner_token
            and self.is_current())

    async def receive(self) -> bytes:
        while self.current:
            frame = await self.frames.get()
            if frame is None or not self.current:
                break
            attachment, pcm = frame
            if attachment is self.port.attachment:
                return pcm
            # A committed route change retires even output queued before the
            # consumer swap. Rollback restores the exact former attachment.
            self.port.dropped_frames += 1
        raise StaleMediaConnection("The browser document no longer owns this audio port")

    def send(self, pcm: bytes) -> bool:
        return self.port.receive_pcm(self, pcm)

    def send_dtmf(self, digit: str, *, duration_ms=160) -> bool:
        return self.port.receive_dtmf(self, digit, duration_ms=duration_ms)

    def release(self) -> bool:
        return self.port.release_document(self)


class FrameAudioPort(MediaPort[None, bytes]):
    """A PCM adapter for a browser account participation, not for a room."""

    native_media = PortMedia.DOCUMENT
    burst_capture = True

    def __init__(self, *, input_format: AudioFormat, output_format: AudioFormat,
                 direction: str = "sendrecv") -> None:
        super().__init__()
        if direction not in {"sendrecv", "sendonly", "recvonly", "inactive"}:
            raise ValueError("Invalid PCM audio direction")
        self.input_format, self.output_format = input_format, output_format
        self.direction = direction
        self.audio_key = None
        self.document: FrameAudioLease | None = None
        self._output_converter: PcmFrameConverter | None = None
        self._tx_frames = deque()
        self.rx_packets = self.tx_packets = self.rx_suppressed = 0
        self.dropped_frames = self.tx_suppressed = self.tx_error = 0
        self._counters = _FrameCounters(self)
        self._observers = {}

    @property
    def can_receive(self) -> bool:
        return not self.closed and not self.quiesced and self.direction in {"sendrecv", "recvonly"}

    @property
    def can_send(self) -> bool:
        return not self.closed and not self.quiesced and self.direction in {"sendrecv", "sendonly"}

    @property
    def document_direction(self) -> str:
        """The browser's microphone/speaker view of this port's direction."""
        return {"sendonly": "recvonly", "recvonly": "sendonly"}.get(self.direction, self.direction)

    @property
    def connection_held(self) -> bool:
        return False

    def prepare_consumer(self, owner, *, on_pcm, pcm_format=None, on_discontinuity=None,
                         on_dtmf=None, native_pcm=False, restored=None):
        selected = self.input_format if native_pcm else pcm_format or self.input_format
        converter = None if native_pcm else PcmFrameConverter(self.input_format, selected)

        def receive(pcm, _address):
            if attachment.converter is None:
                on_pcm(pcm, self.input_format)
                return
            for frame in attachment.converter.convert(pcm):
                on_pcm(frame, selected)

        prepared = super().prepare_consumer(owner, receive)
        attachment = FrameAudioAttachment(self, owner, prepared.expected_generation + 1,
            receive, pcm_format=selected, converter=converter, on_discontinuity=on_discontinuity,
            on_dtmf=on_dtmf, restored=restored)
        prepared.attachment = attachment
        return prepared

    def prepare_application_consumer(self, owner, *, make_signaling, on_dtmf=None, **kwargs):
        prepared = self.prepare_consumer(owner, **kwargs)
        prepared.attachment.on_dtmf = on_dtmf
        return prepared

    async def start(self) -> None:
        """The document owns its socket; admission only validates this port."""
        self.validate_binding()

    @property
    def counters(self) -> Mapping:
        return self._counters

    def observe_pcm(self, callback, on_error=None):
        """Tap input without acquiring or replacing its exclusive consumer."""
        self.validate_binding()
        token = object()
        self._observers[token] = callback, on_error

        def remove():
            self._observers.pop(token, None)

        return remove

    def prepare_disconnect(self, owner):
        return self.prepare_consumer(owner, on_pcm=lambda _pcm, _format: None)

    def acquire_document(self, owner, *, is_current: Callable[[], bool]) -> FrameAudioLease:
        """Bind only a token admitted by the shared WebSocket ownership layer."""
        self.validate_binding()
        if not owner.client_id or owner.handoff_requested.is_set() or not is_current():
            raise StaleMediaConnection("The browser document admission is stale")
        if self.document is not None:
            self.release_document(self.document)
        lease = FrameAudioLease(self, owner, is_current)
        self.document = lease
        self._discontinuity()
        return lease

    def set_hold_direction(self, direction: str) -> None:
        """Gate both PCM paths without closing the browser lease or changing the mixer."""
        self.direction = direction
        self.media_generation += 1
        if self.document is not None:
            while not self.document.frames.empty():
                self.document.frames.get_nowait()
        self._discontinuity()

    def _discontinuity(self) -> None:
        self.sync_direct()
        self.reset_pcm_input()
        attachment = self.attachment
        if attachment is not None and attachment.current:
            if attachment.converter is not None:
                attachment.converter = PcmFrameConverter(self.input_format, attachment.pcm_format)
            if attachment.on_discontinuity is not None:
                attachment.on_discontinuity()

    def flush_pending(self):
        from ...core.transactions import after_commit
        after_commit(self.sync_direct)

    def sync_direct(self):
        if self.document is not None and self.document.direct is not None:
            self.document.direct.sync()

    def release_document(self, lease: FrameAudioLease) -> bool:
        if self.document is not lease:
            return False
        if lease.direct is not None:
            lease.direct.revoke()
        self.document = None
        lease.released.set()
        while not lease.frames.empty():
            lease.frames.get_nowait()
        lease.frames.put_nowait(None)
        self._discontinuity()
        return True

    def receive_pcm(self, lease: FrameAudioLease, pcm: bytes) -> bool:
        if not lease.current:
            return False
        if len(pcm) != self.input_format.nominal_frame_bytes:
            raise ValueError("Browser PCM does not match the admitted input quantum")
        if not self.can_receive:
            self.rx_suppressed += 1
            return False
        self.rx_packets += 1
        for token, (callback, on_error) in tuple(self._observers.items()):
            try:
                callback(bytes(pcm), self.input_format)
            except Exception:
                self._observers.pop(token, None)
                _observer_ended(on_error, "observer_failed")
        self.dispatch(bytes(pcm), None)
        return True

    def receive_dtmf(self, lease: FrameAudioLease, digit: str, *, duration_ms=160) -> bool:
        if not lease.current:
            return False
        digit = str(digit).strip().upper()
        if len(digit) != 1 or digit not in DTMF_DIGITS:
            raise ValueError("Unsupported browser DTMF digit")
        report = FrameDtmfReport(digit, max(40, min(5000, int(duration_ms))))
        attachment = self.attachment
        if attachment is None or not attachment.current or attachment.on_dtmf is None:
            return False
        attachment.on_dtmf(report)
        return True

    def tick_pcm(self) -> None:
        """Browser frames arrive on the WS; pacing belongs to its PCM consumer."""

    def send_pcm(self, pcm: bytes, source_format: AudioFormat) -> int:
        self.queue_pcm(pcm, source_format)
        count = 0
        while self.queued_pcm_frames:
            count += self.send_queued_pcm()
        return count

    @property
    def queued_pcm_frames(self):
        return len(self._tx_frames)

    def reset_pcm_input(self):
        from ...core.transactions import preserve

        # A tentative handoff must be able to return the preceding caller's
        # complete frames and any unconsumed microphone fragment together.
        preserve(self, "_output_converter", "_tx_frames")
        self._output_converter = None
        self._tx_frames = deque()

    def queue_pcm(self, pcm: bytes, source_format: AudioFormat) -> int:
        if self.closed or self.quiesced:
            return 0
        converter = self._output_converter
        if converter is None or converter.src != source_format:
            converter = self._output_converter = PcmFrameConverter(source_format, self.output_format)
        try:
            frames = converter.convert(pcm, variable_input=True)
        except Exception:
            self.tx_error += 1
            raise
        for frame in frames:
            if len(self._tx_frames) >= 50:
                self._tx_frames.popleft()
                self.dropped_frames += 1
            self._tx_frames.append(frame)
        return len(self._tx_frames)

    def send_queued_pcm(self) -> int:
        if not self._tx_frames:
            return 0
        return self._send_frame(self._tx_frames.popleft())

    def send_waiting_frame(self, frame: bytes, fmt: AudioFormat) -> int:
        """Play an already-clocked frame without replacing the live speech converter."""
        if self._tx_frames:
            return self.send_queued_pcm()
        if fmt != self.output_format or len(frame) != fmt.nominal_frame_bytes:
            return 0
        return self._send_frame(frame)

    def _send_frame(self, frame: bytes) -> int:
        lease = self.document
        if not self.can_send:
            self.tx_suppressed += 1
            return 0
        if lease is None or not lease.current:
            return 0
        if lease.frames.full():
            lease.frames.get_nowait()
            self.dropped_frames += 1
        lease.frames.put_nowait((self.attachment, frame))
        self.tx_packets += 1
        return 1

    def quiesce(self) -> None:
        try:
            if self.document is not None:
                self.release_document(self.document)
        finally:
            super().quiesce()

    async def close(self) -> None:
        try:
            self.quiesce()
        finally:
            self.closed = True
            observers, self._observers = self._observers, {}
            for _callback, on_error in observers.values():
                _observer_ended(on_error, "media_ended")
