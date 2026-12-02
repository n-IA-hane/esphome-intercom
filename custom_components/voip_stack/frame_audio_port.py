"""Permanent browser PCM transport with the common media attachment contract.

A CallLeg owns this port. Its mixer/application attachment and its authorized
browser document lease have independent lifetimes: reconnecting the document
never replaces the membership, and removing a membership never closes another
participant's transport. No RTP socket, payload type or SDP is manufactured.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from .core.audio_format import AudioFormat
from .core.audio_pcm import PcmFrameConverter
from .media_leg import MediaAttachment, MediaPort, StaleMediaConnection


@dataclass(eq=False, slots=True)
class FrameAudioAttachment(MediaAttachment):
    pcm_format: AudioFormat | None = None
    converter: PcmFrameConverter | None = None
    on_discontinuity: Callable | None = None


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

    def release(self) -> bool:
        return self.port.release_document(self)


class FrameAudioPort(MediaPort):
    """A PCM adapter for a browser account participation, not for a room."""

    def __init__(self, *, input_format: AudioFormat, output_format: AudioFormat,
                 direction: str = "sendrecv") -> None:
        super().__init__()
        if direction not in {"sendrecv", "sendonly", "recvonly", "inactive"}:
            raise ValueError("Invalid PCM audio direction")
        self.input_format, self.output_format = input_format, output_format
        self.direction = direction
        self.document: FrameAudioLease | None = None
        self._output_converter: PcmFrameConverter | None = None
        self.rx_packets = self.tx_packets = self.rx_suppressed = 0
        self.dropped_frames = self.tx_suppressed = 0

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

    def prepare_consumer(self, owner, *, on_pcm, pcm_format=None, on_discontinuity=None):
        selected = pcm_format or self.input_format
        converter = PcmFrameConverter(self.input_format, selected)

        def receive(pcm, _address):
            for frame in attachment.converter.convert(pcm):
                on_pcm(frame, selected)

        prepared = super().prepare_consumer(owner, receive)
        attachment = FrameAudioAttachment(self, owner, prepared.expected_generation + 1,
            receive, pcm_format=selected, converter=converter, on_discontinuity=on_discontinuity)
        prepared.attachment = attachment
        return prepared

    def prepare_application_consumer(self, owner, *, hass, call_id, **kwargs):
        return self.prepare_consumer(owner, **kwargs)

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

    def _discontinuity(self) -> None:
        self._output_converter = None
        attachment = self.attachment
        if attachment is not None and attachment.current:
            attachment.converter = PcmFrameConverter(self.input_format, attachment.pcm_format)
            if attachment.on_discontinuity is not None:
                attachment.on_discontinuity()

    def release_document(self, lease: FrameAudioLease) -> bool:
        if self.document is not lease:
            return False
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
        self.dispatch(bytes(pcm), None)
        return True

    def tick_pcm(self) -> None:
        """Browser frames arrive on the WS; pacing belongs to its PCM consumer."""

    def send_pcm(self, pcm: bytes, source_format: AudioFormat) -> int:
        lease = self.document
        if not self.can_send:
            self.tx_suppressed += 1
            return 0
        if lease is None or not lease.current:
            return 0
        converter = self._output_converter
        if converter is None or converter.src != source_format:
            converter = self._output_converter = PcmFrameConverter(source_format, self.output_format)
        count = 0
        for frame in converter.convert(pcm):
            if lease.frames.full():
                lease.frames.get_nowait()
                self.dropped_frames += 1
            lease.frames.put_nowait((self.attachment, frame))
            count += 1
        self.tx_packets += count
        return count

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
