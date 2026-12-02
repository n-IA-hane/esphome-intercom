"""Media owned by a signaling leg, independently of its current connection.

A stream binds its RTP/RTCP pair once. Connections install consumers; they do
not acquire its sockets or its codec resources. A prepared connection checks
the exact attachment it observed, so a failed or stale operation cannot undo a
later destination. Only closing the signaling leg closes the stream.
"""

from __future__ import annotations

import asyncio
from builtins import BaseExceptionGroup
from collections import deque
from dataclasses import dataclass
import inspect
import logging
from typing import TYPE_CHECKING, Any, Callable, Protocol

if TYPE_CHECKING:
    from .core.audio_format import AudioFormat

_LOGGER = logging.getLogger(__name__)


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

    def prepare_application_consumer(self, owner, *, hass, call_id,
            on_pcm: Callable[[bytes, AudioFormat], None], pcm_format: AudioFormat,
            on_discontinuity: Callable[[], None]): ...
    def tick_pcm(self) -> None: ...
    def send_pcm(self, pcm: bytes, source_format: AudioFormat) -> int: ...


class StaleMediaConnection(RuntimeError):
    """The leg ended or its connection changed during preparation."""


@dataclass(eq=False, slots=True)
class MediaAttachment:
    stream: MediaPort
    owner: object
    generation: int
    on_rtp: Callable
    on_rtcp: Callable | None = None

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

    def restore_previous(self, previous) -> bool:
        """Roll back only while this exact committed connection is current."""
        if not self.current:
            return False
        if previous is not None and previous.stream is not self.stream:
            raise ValueError("A rollback cannot attach a different media leg")
        self.stream.attachment = previous
        self.stream.connection_generation += 1
        return True


@dataclass(slots=True)
class PreparedMediaAttachment:
    stream: MediaPort
    previous: MediaAttachment | None
    expected_generation: int
    expected_media_generation: int
    owner: object
    on_rtp: Callable
    on_rtcp: Callable | None
    attachment: MediaAttachment
    committed: MediaAttachment | None = None

    def validate(self) -> None:
        self.stream.validate_binding()
        if (self.stream.closed or self.stream.quiesced or self.committed is not None
                or self.stream.connection_generation != self.expected_generation
                or self.stream.media_generation != self.expected_media_generation
                or self.stream.attachment is not self.previous):
            raise StaleMediaConnection("Media connection changed during preparation")

    def commit(self, *, flush: bool = True) -> MediaAttachment:
        self.validate()
        self.stream.connection_generation += 1
        attachment = self.attachment
        self.stream.attachment = self.committed = attachment
        if flush:
            self.stream.flush_pending()
        return attachment


class MediaConnection:
    """Replace all participating consumers in one event-loop turn."""

    def __init__(self, *prepared: PreparedMediaAttachment) -> None:
        if len({id(item.stream) for item in prepared}) != len(prepared):
            raise ValueError("A connection cannot replace the same stream twice")
        self.prepared = prepared
        self.attachments: tuple[MediaAttachment, ...] = ()

    def validate(self) -> None:
        if self.attachments:
            raise StaleMediaConnection("The connection was already committed")
        for item in self.prepared:
            item.validate()

    def commit(self, *, flush=True) -> tuple[MediaAttachment, ...]:
        """No await or consumer callback runs between the validated swaps."""
        self.validate()
        # All consumers become visible before any buffered packet is delivered.
        committed = []
        try:
            for item in self.prepared:
                committed.append(item.commit(flush=False))
            self.attachments = tuple(committed)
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
            finish = getattr(item, "finish", None)
            if finish is not None:
                finish()
            item.stream.flush_pending()

    def detach(self) -> None:
        for attachment in self.attachments:
            attachment.detach()

    def rollback(self) -> bool:
        if not self.attachments or not all(item.current for item in self.attachments):
            return False
        for prepared, attachment in zip(self.prepared[:len(self.attachments)], self.attachments, strict=True):
            restore = getattr(prepared, "restore_previous", None)
            if restore is not None:
                restore()
            else:
                attachment.restore_previous(prepared.previous)
        return True


class _MediaProtocol(asyncio.DatagramProtocol):
    """The protocol is installed once and never replaced by a PBX feature."""

    def __init__(self, stream: MediaStream, *, control: bool) -> None:
        self.stream, self.control = stream, control

    def datagram_received(self, data: bytes, addr) -> None:
        self.stream.receive(data, addr, control=self.control)


class MediaPort:
    """One permanent transport boundary with an exact, replaceable consumer.

    RTP streams and browser frame adapters use this same attachment protocol.
    Socket allocation, codecs and buffering remain in their transport owner.
    """

    def __init__(self) -> None:
        self.attachment: MediaAttachment | None = None
        self.connection_generation = 0
        self.media_generation = 0
        self.closed = False
        self.quiesced = False

    def validate_binding(self, *, require_bound=False) -> None:
        if self.closed or self.quiesced:
            raise StaleMediaConnection("The media leg binding has ended")

    def prepare_consumer(self, owner: object, on_rtp: Callable,
                         on_rtcp: Callable | None = None) -> PreparedMediaAttachment:
        self.validate_binding()
        if not callable(on_rtp) or (on_rtcp is not None and not callable(on_rtcp)):
            raise TypeError("Media consumers must be synchronous packet callbacks")
        return PreparedMediaAttachment(self, self.attachment,
            self.connection_generation, self.media_generation, owner, on_rtp, on_rtcp,
            MediaAttachment(self, owner, self.connection_generation + 1, on_rtp, on_rtcp))

    def prepare_disconnect(self, owner: object) -> PreparedMediaAttachment:
        """Stage an inactive route with the same exact-token rollback contract."""
        return self.prepare_consumer(owner, lambda _data, _address: None)

    def dispatch(self, data: bytes, address, *, control=False):
        attachment = self.attachment
        if self.closed or self.quiesced or attachment is None:
            return None
        callback = attachment.on_rtcp if control else attachment.on_rtp
        return callback(data, address) if callback is not None else None

    def flush_pending(self) -> None:
        """A transport without ingress buffering has nothing to flush."""

    def quiesce(self) -> None:
        self.quiesced = True
        self.connection_generation += 1
        self.attachment = None


class MediaStream(MediaPort):
    """Permanent RTP/RTCP transport and resources for one leg's media kind."""

    def __init__(self, local_port: int, *, lease=None, rtp_socket=None,
                 rtcp_socket=None) -> None:
        if not 0 < int(local_port) < 65535:
            raise ValueError("Invalid RTP/RTCP port pair")
        super().__init__()
        self.local_port = int(local_port)
        self.lease = lease
        self.rtp_socket, self.rtcp_socket = rtp_socket, rtcp_socket
        self._socket_bindings = {}
        for name, sock in (("rtp", rtp_socket), ("rtcp", rtcp_socket)):
            if sock is not None:
                self._socket_bindings[name] = (sock, sock.fileno(), sock.getsockname())
        self.rtp_transport = self.rtcp_transport = None
        self.state: dict[str, Any] = {}
        self.resources: dict[str, tuple[Any, Callable]] = {}
        self.dropped_unconnected = 0
        self.consumer_errors = 0
        self._pending: deque = deque(maxlen=32)
        self._start_task = self._close_task = None

    def validate_binding(self, *, require_bound=False) -> None:
        """Reject a stale descriptor or lease without repairing its binding."""
        if self.closed or self.quiesced or self.lease is not None and self.lease.released:
            raise StaleMediaConnection("The media leg binding has ended")
        for name in ("rtp", "rtcp"):
            sock = getattr(self, name + "_socket")
            transport = getattr(self, name + "_transport")
            expected = self._socket_bindings.get(name)
            if expected is not None:
                original, descriptor, address = expected
                if (sock is not original or descriptor < 0 or sock.fileno() != descriptor
                        or sock.getsockname() != address):
                    raise StaleMediaConnection("The permanent media descriptor changed")
            elif sock is not None:
                raise StaleMediaConnection("The media socket was replaced outside its leg")
            if transport is not None and transport.is_closing():
                raise StaleMediaConnection("The permanent media transport is closing")
            if require_bound and sock is None and transport is None:
                raise StaleMediaConnection("The accepted media leg has no bound transport")

    async def start(self) -> None:
        if self.closed:
            raise RuntimeError("The media leg has ended")
        if self._start_task is None:
            self._start_task = asyncio.create_task(self._start(),
                name=f"voip-media-stream-start-{self.local_port}")
        await asyncio.shield(self._start_task)

    async def _start(self) -> None:
        from .media_ports import bind_sip_audio_socket

        loop = asyncio.get_running_loop()
        try:
            for control, port, name in ((False, self.local_port, "rtp"),
                                        (True, self.local_port + 1, "rtcp")):
                if self.closed:
                    raise RuntimeError("The media leg ended while binding")
                sock = getattr(self, name + "_socket")
                if sock is None:
                    sock = bind_sip_audio_socket(port)
                    setattr(self, name + "_socket", sock)
                    self._socket_bindings[name] = (sock, sock.fileno(), sock.getsockname())
                transport, _ = await loop.create_datagram_endpoint(
                    lambda control=control: _MediaProtocol(self, control=control), sock=sock)
                setattr(self, name + "_transport", transport)
                if self.closed:
                    transport.close()
                    raise RuntimeError("The media leg ended while binding")
        except BaseException:
            self._close_transports()
            raise

    def receive(self, data: bytes, addr, *, control: bool = False) -> None:
        if self.closed or self.quiesced:
            return
        attachment = self.attachment
        if attachment is None:
            if len(self._pending) == self._pending.maxlen:
                self.dropped_unconnected += 1
            self._pending.append((data, addr, control))
            return
        try:
            self.dispatch(data, addr, control=control)
        except Exception:
            self.consumer_errors += 1
            _LOGGER.debug("Media consumer failed port=%s control=%s",
                self.local_port, control, exc_info=True)

    def flush_pending(self) -> None:
        while self._pending and self.attachment is not None and not self.closed:
            data, addr, control = self._pending.popleft()
            self.receive(data, addr, control=control)

    def send_rtp(self, data: bytes, addr) -> bool:
        if self.closed or self.quiesced or self.rtp_transport is None or self.rtp_transport.is_closing():
            return False
        self.rtp_transport.sendto(data, addr)
        return True

    def send_rtcp(self, data: bytes, addr) -> bool:
        if self.closed or self.rtcp_transport is None or self.rtcp_transport.is_closing():
            return False
        self.rtcp_transport.sendto(data, addr)
        return True

    def add_resource(self, name: str, resource: Any, closer: Callable) -> None:
        if self.closed:
            raise RuntimeError("The media leg has ended")
        previous = self.resources.get(name)
        if previous is not None and previous[0] is not resource:
            raise RuntimeError(f"Media resource {name!r} already has an owner")
        self.resources[name] = (resource, closer)

    def quiesce(self) -> None:
        """Stop user media while SIP shutdown still owns its reserved ports."""
        super().quiesce()
        self._pending.clear()

    def discard_unstarted(self) -> None:
        """Release an unpublished allocation synchronously on factory failure."""
        if self.closed:
            return
        if self._start_task is not None or self.attachment is not None or self.state:
            raise RuntimeError("An acquired media leg requires asynchronous close")
        if set(self.resources) - {"registry"}:
            raise RuntimeError("An acquired media resource requires asynchronous close")
        self.closed = True
        self._close_transports()
        if self.lease is not None:
            self.lease.release()
        resource = self.resources.pop("registry", None)
        if resource is not None:
            resource[1]()

    def _close_transports(self) -> None:
        for name in ("rtp", "rtcp"):
            transport = getattr(self, name + "_transport")
            if transport is not None:
                transport.close()
                setattr(self, name + "_transport", None)
            else:
                sock = getattr(self, name + "_socket")
                if sock is not None:
                    sock.close()

    async def close(self) -> None:
        if self._close_task is None:
            self.closed = True
            self.connection_generation += 1
            self.attachment = None
            self._pending.clear()
            self._close_task = asyncio.create_task(self._close(),
                name=f"voip-media-stream-close-{self.local_port}")
        from .session_cleanup import async_wait_for_cleanup
        await async_wait_for_cleanup(self._close_task)

    async def _close(self) -> None:
        start = self._start_task
        if start is not None and not start.done():
            start.cancel()
            await asyncio.gather(start, return_exceptions=True)
        errors = []
        try:
            resources, self.resources = tuple(self.resources.values()), {}
            for _value, closer in reversed(resources):
                try:
                    result = closer()
                    if inspect.isawaitable(result):
                        await result
                except BaseException as error:
                    errors.append(error)
        finally:
            self._close_transports()
            if self.lease is not None:
                self.lease.release()
            self.state.clear()
        if errors:
            raise BaseExceptionGroup("Media leg cleanup failed", errors)


class MediaLeg:
    """One permanent media owner attached to a CallLeg, never to its route."""

    def __init__(self, identity: object, *, on_close=None) -> None:
        self.identity = identity
        self.on_close = on_close
        self.audio = self.video = None
        self.closed = False
        self._close_task = None

    def attach_stream(self, kind: str, stream: Any) -> None:
        if self.closed or kind not in {"audio", "video"}:
            raise RuntimeError("The media leg cannot acquire this stream")
        current = getattr(self, kind)
        if current is not None and current is not stream:
            raise RuntimeError("A live media leg cannot replace its transport")
        setattr(self, kind, stream)

    def quiesce(self) -> None:
        for stream in (self.audio, self.video):
            if stream is not None:
                stream.quiesce()

    async def close(self, _reason: str = "") -> None:
        if self._close_task is None:
            self.closed = True
            self._close_task = asyncio.create_task(self._close(),
                name="voip-media-leg-close")
        from .session_cleanup import async_wait_for_cleanup
        await async_wait_for_cleanup(self._close_task)

    async def _close(self) -> None:
        results = await asyncio.gather(*(stream.close() for stream in (self.audio, self.video)
            if stream is not None), return_exceptions=True)
        if self.on_close is not None:
            self.on_close(self)
        errors = [value for value in results if isinstance(value, BaseException)]
        if errors:
            raise BaseExceptionGroup("Media leg cleanup failed", errors)
