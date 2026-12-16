# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Media owned by a signaling leg, independently of its current connection.

A stream binds its RTP/RTCP pair once. Connections install consumers; they do
not acquire its sockets or its codec resources. A prepared connection checks
the exact attachment it observed, so a failed or stale operation cannot undo a
later destination. Only closing the signaling leg closes the stream.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from collections.abc import Callable
from typing import TYPE_CHECKING, Protocol
from ...core.transactions import on_rollback

if TYPE_CHECKING:
    from ...core.audio_format import AudioFormat


from ..call.connection_ports import CurrentAttachment, PreparedConnectionPort


class ReceivedDigit(Protocol):
    @property
    def digit(self) -> str: ...
    @property
    def duration_ms(self) -> int: ...
    @property
    def first(self) -> bool: ...
    @property
    def transport(self) -> str: ...


class PcmAudioPort(Protocol):
    """The mixer-facing contract; packet and document transports stay in adapters."""

    @property
    def can_receive(self) -> bool: ...
    @property
    def can_send(self) -> bool: ...
    @property
    def connection_held(self) -> bool: ...
    @property
    def rx_packets(self) -> int: ...
    @property
    def tx_packets(self) -> int: ...
    @property
    def rx_suppressed(self) -> int: ...

    def prepare_application_consumer(self, owner: object, *, make_signaling: Callable[[], object],
            on_pcm: Callable[[bytes, AudioFormat], None], pcm_format: AudioFormat,
            on_discontinuity: Callable[[], None],
            on_dtmf: Callable[[ReceivedDigit], None] | None = None) -> PreparedConnectionPort: ...
    def tick_pcm(self) -> None: ...
    def send_pcm(self, pcm: bytes, source_format: AudioFormat) -> int: ...


class StaleMediaConnection(RuntimeError):
    """The leg ended or its connection changed during preparation."""


@dataclass(eq=False, slots=True)
class MediaAttachment[Context = object, Control = bytes]:
    stream: MediaPort[Context, Control]
    owner: object
    generation: int
    on_data: Callable[[bytes, Context], object]
    on_control: Callable[[Control, Context], object] | None = None
    restored: asyncio.Event | None = field(default=None, kw_only=True, repr=False)

    @property
    def current(self) -> bool:
        return not self.stream.closed and self.stream.attachment is self

    def detach(self) -> bool:
        """Remove this consumer only; a successor and the leg remain live."""
        if not self.current:
            return False
        self.stream.attachment = None
        self.stream.connection_generation += 1
        return True

    def restore_previous(self, previous: MediaAttachment[Context, Control] | None) -> bool:
        """Roll back only while this exact committed connection is current."""
        if not self.current:
            return False
        if previous is not None and previous.stream is not self.stream:
            raise ValueError("A rollback cannot attach a different media leg")
        self.stream.attachment = previous
        self.stream.connection_generation += 1
        if previous is not None and previous.restored is not None:
            previous.restored.set()
        return True


@dataclass(slots=True)
class PreparedMediaAttachment[Context = object, Control = bytes]:
    stream: MediaPort[Context, Control]
    previous: MediaAttachment[Context, Control] | None
    expected_generation: int
    expected_media_generation: int
    owner: object
    attachment: MediaAttachment[Context, Control]
    committed: MediaAttachment[Context, Control] | None = None

    @property
    def reversible(self) -> bool:
        return False

    def finish(self) -> None:
        """A packet port installs its complete revision during commit."""

    def restore_previous(self) -> bool:
        if self.committed is None or not self.attachment.restore_previous(self.previous):
            return False
        self.committed = None
        return True

    def validate(self) -> None:
        self.stream.validate_binding()
        if (self.stream.closed or self.stream.quiesced or self.committed is not None
                or self.stream.connection_generation != self.expected_generation
                or self.stream.media_generation != self.expected_media_generation
                or self.stream.attachment is not self.previous):
            raise StaleMediaConnection("Media connection changed during preparation")

    def commit(self, *, flush: bool = True) -> MediaAttachment[Context, Control]:
        self.validate()
        self.stream.connection_generation += 1
        attachment = self.attachment
        self.stream.attachment = self.committed = attachment
        on_rollback(self.restore_previous)
        if flush:
            self.stream.flush_pending()
        return attachment


class MediaConnection:
    """Replace all participating consumers in one event-loop turn."""

    def __init__(self, *prepared: PreparedConnectionPort) -> None:
        if len({id(item.stream) for item in prepared}) != len(prepared):
            raise ValueError("A connection cannot replace the same stream twice")
        self.prepared = prepared
        self.attachments: tuple[CurrentAttachment, ...] = ()

    def validate(self) -> None:
        if self.attachments:
            raise StaleMediaConnection("The connection was already committed")
        for item in self.prepared:
            item.validate()

    def commit(self, *, flush: bool = True) -> tuple[CurrentAttachment, ...]:
        """No await or consumer callback runs between the validated swaps."""
        self.validate()
        # All consumers become visible before any buffered packet is delivered.
        committed = []
        try:
            for item in self.prepared:
                committed.append(item.commit(flush=False))
            self.attachments = tuple(committed)
            on_rollback(self.rollback)
            if flush:
                self.flush()
        except BaseException:
            # Even an unexpected failure during a later swap must leave the
            # already published prefix reachable by the common rollback.
            self.attachments = tuple(committed)
            self.rollback()
            raise
        return self.attachments

    def flush(self) -> None:
        for item in self.prepared:
            item.finish()
        if any(item.reversible for item in self.prepared):
            from ...core.transactions import after_commit
            after_commit(self._flush_pending)
        else:
            self._flush_pending()

    def _flush_pending(self) -> None:
        if not self.attachments or not all(item.current for item in self.attachments):
            return
        for item in self.prepared:
            item.stream.flush_pending()

    def detach(self) -> None:
        for attachment in self.attachments:
            attachment.detach()

    def rollback(self) -> bool:
        if not self.attachments or not all(item.current for item in self.attachments):
            return False
        for prepared in self.prepared[:len(self.attachments)]:
            prepared.restore_previous()
        self.attachments = ()
        return True


class MediaPort[Context = object, Control = bytes]:
    """One permanent transport boundary with an exact, replaceable consumer.

    RTP streams and browser frame adapters use this same attachment protocol.
    Socket allocation, codecs and buffering remain in their transport owner.
    """

    burst_capture = False
    paced_output = False

    def __init__(self) -> None:
        self.attachment: MediaAttachment[Context, Control] | None = None
        self.connection_generation = 0
        self.media_generation = 0
        self.closed = False
        self.quiesced = False

    def validate_binding(self, *, require_bound: bool = False) -> None:
        if self.closed or self.quiesced:
            raise StaleMediaConnection("The media leg binding has ended")

    def prepare_consumer(
        self, owner: object, on_data: Callable[[bytes, Context], object],
        on_control: Callable[[Control, Context], object] | None = None,
    ) -> PreparedMediaAttachment[Context, Control]:
        self.validate_binding()
        if not callable(on_data) or (on_control is not None and not callable(on_control)):
            raise TypeError("Media consumers must be synchronous packet callbacks")
        return PreparedMediaAttachment(self, self.attachment,
            self.connection_generation, self.media_generation, owner,
            MediaAttachment(self, owner, self.connection_generation + 1, on_data, on_control))

    def prepare_disconnect(self, owner: object) -> PreparedMediaAttachment[Context, Control]:
        """Stage an inactive route with the same exact-token rollback contract."""
        return self.prepare_consumer(owner, lambda _data, _address: None)

    def dispatch(self, data: bytes, address: Context) -> object:
        attachment = self.attachment
        if self.closed or self.quiesced or attachment is None:
            return None
        return attachment.on_data(data, address)

    def dispatch_control(self, data: Control, address: Context) -> object:
        attachment = self.attachment
        if self.closed or self.quiesced or attachment is None or attachment.on_control is None:
            return None
        return attachment.on_control(data, address)

    def flush_pending(self) -> None:
        """A transport without ingress buffering has nothing to flush."""

    def quiesce(self) -> None:
        self.quiesced = True
        self.connection_generation += 1
        self.attachment = None
