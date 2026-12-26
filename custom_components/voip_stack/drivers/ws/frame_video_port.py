# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Permanent encoded-frame video ports for HA documents.

The WebSocket access-unit envelope carries timestamps and key-frame flags; it
has no RTP endpoint or payload mapping. Audio ownership is independent. A
bounded output drops an incomplete prediction chain until a fresh key frame.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import struct

from ...pbx.bridge.media_leg import MediaConnection, MediaPort, StaleMediaConnection
from ...core.transactions import on_rollback, preserve
from ...core.imageattr import ImageAttributes, constraints_payload
from .video_ws_io import _ByteBudgetQueue

_FRAME_HEADER = struct.Struct("!BBI")
_ACCESS_UNIT = 1
_MAX_FRAME_BYTES = 1024 * 1024
_QUEUE_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class FrameVideoFormat:
    encoding: str = "VP8"
    clock_rate: int = 90000
    codec: str = ""
    max_framerate: float | None = None
    image_attributes: ImageAttributes | None = None

    def __post_init__(self):
        if self.encoding not in {"VP8", "H264", "JPEG"} or self.clock_rate <= 0:
            raise ValueError("Unsupported document video format")

    def wire_token(self):
        return f"{self.encoding}/{self.clock_rate}"

    def payload(self):
        value = {"codec": self.codec or {"VP8": "vp8", "H264": "avc1.42E01F", "JPEG": "jpeg"}[self.encoding],
            "encoding": self.encoding, "clock_rate": self.clock_rate, "max_framerate": self.max_framerate,
            "format": self.wire_token()}
        if self.encoding == "JPEG" and self.image_attributes is not None:
            value["image_attributes"] = constraints_payload(self.image_attributes)
        return value


@dataclass(eq=False, slots=True)
class FrameVideoLease:
    port: FrameVideoPort
    owner: object
    is_current: object
    frames: object = field(default_factory=lambda: _ByteBudgetQueue(
        maxsize=3, max_bytes=_QUEUE_BYTES,
        item_size=lambda item: len(item[1]) if item is not None else 0))
    controls: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=4))
    released: asyncio.Event = field(default_factory=asyncio.Event)
    owner_token: object = field(init=False)

    def __post_init__(self):
        self.owner_token = self.owner.token

    @property
    def current(self):
        return (self.port.document is self and not self.port.closed and not self.port.quiesced
            and not self.released.is_set() and self.owner.token is self.owner_token
            and not self.owner.handoff_requested.is_set() and self.is_current())

    async def receive(self):
        while self.current:
            item = await self.frames.get()
            if item is None or not self.current:
                break
            attachment, frame = item
            if attachment is self.port.attachment:
                return frame
            self.port.dropped_frames += 1
        raise StaleMediaConnection("The document no longer owns this video output")

    async def receive_control(self):
        while self.current:
            message = await self.controls.get()
            if message is None or not self.current:
                break
            return message
        raise StaleMediaConnection("The document no longer owns this video control")

    def send(self, frame):
        return self.port.receive_frame(self, frame)

    def request_key_frame(self):
        return self.send_control("request_key_frame")

    def send_control(self, message):
        return self.port.receive_control(self, message)

    def release(self):
        return self.port.release_document(self)


class FrameVideoPort(MediaPort[None, str]):
    """One leg's frame transport, with a separate authorized document lease."""

    def __init__(self, *, input_format=FrameVideoFormat(), output_format=FrameVideoFormat()):
        super().__init__()
        self.input_format, self.output_format = input_format, output_format
        self.direction = "inactive"
        self.receive_switch_generation = -1
        self.document = None
        self._needs_keyframe = True
        self.rx_frames = self.tx_frames = self.dropped_frames = self.suppressed_frames = 0

    @property
    def document_can_send(self):
        return not self.closed and not self.quiesced and self.direction in {"sendrecv", "sendonly"}

    @property
    def document_can_receive(self):
        return not self.closed and not self.quiesced and self.direction in {"sendrecv", "recvonly"}

    def prepare_consumer(self, owner, on_frame, on_control=None):
        return super().prepare_consumer(owner, on_frame, on_control)

    async def start(self):
        self.validate_binding()

    def configure(self, direction, *, input_format=None, output_format=None):
        if direction not in {"sendrecv", "sendonly", "recvonly", "inactive"}:
            raise ValueError("Invalid document video direction")
        input_format = input_format or self.input_format
        output_format = output_format or self.output_format
        if (self.direction, self.input_format, self.output_format) == (direction, input_format, output_format):
            return
        previous = (self.direction, self.input_format, self.output_format, self.media_generation)
        attachment = self.attachment
        self.direction, self.input_format, self.output_format = direction, input_format, output_format
        self.media_generation += 1
        generation = self.media_generation
        def restore():
            if self.media_generation == generation and self.attachment is attachment and not self.quiesced:
                self.direction, self.input_format, self.output_format, self.media_generation = previous
                self._discontinuity()
                self.notify({"type": "media_update"})
        on_rollback(restore)
        self._discontinuity()
        self.notify({"type": "media_update"})

    def switch_output(self, output_format):
        """Publish a new receive codec in the existing SIP generation."""
        if self.output_format != output_format:
            self.configure(self.direction, output_format=output_format)
            self.receive_switch_generation = self.media_generation

    def acquire_document(self, owner, *, is_current):
        self.validate_binding()
        if not owner.client_id or owner.handoff_requested.is_set() or not is_current():
            raise StaleMediaConnection("The video document admission is stale")
        if self.document is not None:
            self.release_document(self.document)
        lease = self.document = FrameVideoLease(self, owner, is_current)
        self._discontinuity()
        if self.document_can_receive:
            self.receive_control(lease, "request_key_frame")
        return lease

    def release_document(self, lease):
        if self.document is not lease:
            return False
        self.document = None
        lease.released.set()
        self._empty(lease.frames)
        self._empty(lease.controls)
        lease.frames.put_nowait(None)
        lease.controls.put_nowait(None)
        self._needs_keyframe = True
        return True

    @staticmethod
    def _empty(queue):
        while not queue.empty():
            queue.get_nowait()

    def _discontinuity(self):
        self._needs_keyframe = True
        if self.document is not None:
            self._empty(self.document.frames)

    @staticmethod
    def frame_header(frame):
        if not _FRAME_HEADER.size < len(frame) <= _MAX_FRAME_BYTES + _FRAME_HEADER.size:
            raise ValueError("Invalid document video access-unit length")
        kind, flags, timestamp = _FRAME_HEADER.unpack_from(frame)
        if kind != _ACCESS_UNIT or flags & ~1:
            raise ValueError("Invalid document video access-unit header")
        return bool(flags & 1), timestamp

    def receive_frame(self, lease, frame):
        if not lease.current:
            return False
        self.frame_header(frame)
        if not self.document_can_send:
            self.suppressed_frames += 1
            return False
        self.rx_frames += 1
        self.dispatch(bytes(frame), None)
        return True

    def receive_control(self, lease, message):
        if not lease.current or message not in {"request_key_frame", "tx_epoch"}:
            return False
        self.dispatch_control(message, None)
        return True

    def emit(self, frame):
        lease = self.document
        if not self.document_can_receive or lease is None or not lease.current:
            self.suppressed_frames += 1
            return False
        keyframe, _timestamp = self.frame_header(frame)
        if lease.frames.full() or not lease.frames.can_fit((self.attachment, frame)):
            self._empty(lease.frames)
            self._needs_keyframe = True
            self.dispatch_control("request_key_frame", None)
        if self._needs_keyframe and not keyframe:
            self.dropped_frames += 1
            return False
        self._needs_keyframe = False
        lease.frames.put_nowait((self.attachment, bytes(frame)))
        self.tx_frames += 1
        return True

    def notify(self, message):
        lease = self.document
        if lease is None or not lease.current:
            return False
        if lease.controls.full():
            lease.controls.get_nowait()
        lease.controls.put_nowait(message)
        return True

    def quiesce(self):
        if self.document is not None:
            self.release_document(self.document)
        super().quiesce()

    async def close(self):
        self.quiesce()
        self.closed = True


class FrameVideoConnection:
    """A replaceable video relation between two permanent document ports."""

    def __init__(self, left, right, *, left_direction, right_direction, is_current,
                 left_to_right=FrameVideoFormat(), right_to_left=FrameVideoFormat()):
        if left is right:
            raise ValueError("Document video requires two different permanent ports")
        self.left, self.right = left, right
        self.left_direction, self.right_direction = left_direction, right_direction
        self.is_current = is_current
        self.left_to_right, self.right_to_left = left_to_right, right_to_left
        self._connection = None
        self._committed = self._stopped = False
        self._previous_contracts = tuple((port.direction, port.input_format, port.output_format)
            for port in (left, right))

    @property
    def connected(self):
        return (self._committed and not self._stopped and self._connection is not None
            and all(item.current for item in self._connection.attachments) and self.is_current())

    @property
    def prepared_attachments(self):
        return self._connection.prepared if self._connection is not None else ()

    def _frame(self, target, frame):
        if self.connected:
            target.emit(frame)

    def _control(self, target, message):
        if self.connected and message == "request_key_frame" and target.document_can_send:
            target.notify({"type": "force_key_frame", "feedback": "document"})

    async def prepare(self):
        if self._stopped:
            raise StaleMediaConnection("The video relation has ended")
        self._connection = MediaConnection(
            self.left.prepare_consumer(self, lambda frame, _addr: self._frame(self.right, frame),
                lambda message, _addr: self._control(self.right, message)),
            self.right.prepare_consumer(self, lambda frame, _addr: self._frame(self.left, frame),
                lambda message, _addr: self._control(self.left, message)))
        self.validate()
        return self

    def validate(self):
        if self._stopped or self._committed or self._connection is None or not self.is_current():
            raise StaleMediaConnection("The video relation lost its audio owner")
        self._connection.validate()

    def activate(self):
        if self._connection is None or self._stopped or not self.is_current():
            raise StaleMediaConnection("The video relation lost its audio owner")
        attachments = tuple(prepared.attachment for prepared in self._connection.prepared)
        if any(not item.current for item in attachments):
            raise StaleMediaConnection("The document video consumers changed")
        preserve(self, "_committed")
        self._connection.attachments = attachments
        self._committed = True
        self.left.configure(self.left_direction, input_format=self.left_to_right, output_format=self.right_to_left)
        self.right.configure(self.right_direction, input_format=self.right_to_left, output_format=self.left_to_right)
        for port in (self.left, self.right):
            if port.document_can_send:
                port.notify({"type": "force_key_frame", "feedback": "document"})

    def commit(self):
        self.validate()
        try:
            self._connection.commit(flush=False)
            self.activate()
            self._connection.flush()
        except BaseException:
            self.rollback_activation()
            raise
        return self

    def set_directions(self, left, right):
        if not self.connected:
            raise StaleMediaConnection("The document video relation changed")
        self.left_direction, self.right_direction = left, right
        self.left.configure(left)
        self.right.configure(right)
        for port in (self.left, self.right):
            if port.document_can_send:
                port.notify({"type": "force_key_frame", "feedback": "document"})

    def rollback_activation(self):
        if self._connection is None or not self._connection.rollback():
            return False
        self._committed = False
        for port, (direction, tx, rx) in zip((self.left, self.right), self._previous_contracts):
            port.configure(direction, input_format=tx, output_format=rx)
        return True

    async def rollback(self):
        self.rollback_activation()
        await self.stop()

    async def stop(self):
        if self._stopped:
            return
        self._stopped = True
        if self._connection is not None:
            # Never change directions/leases after a successor took the port.
            current = tuple(attachment.current for attachment in self._connection.attachments)
            self._connection.detach()
            for port, owned in zip((self.left, self.right), current):
                if owned:
                    port.configure("inactive")
