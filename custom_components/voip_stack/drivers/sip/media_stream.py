# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""RTP and RTCP sockets retained for the lifetime of one permanent SIP media leg."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
import inspect
import logging
import socket
from typing import TYPE_CHECKING, Any

from ...core.media import sockets as media_sockets
from ...core.task_runtime import create_deferred_task
from ...pbx.bridge.media_leg import MediaPort, StaleMediaConnection

if TYPE_CHECKING:
    from ...core.media.rtp_peer import VideoRtpPeer
    from .video_media_leg import VideoMediaLeg


_LOGGER = logging.getLogger(__name__)


class _MediaProtocol(asyncio.DatagramProtocol):
    """The protocol is installed once and never replaced by a PBX feature."""

    def __init__(self, stream: MediaStream, *, control: bool) -> None:
        self.stream, self.control = stream, control

    def datagram_received(self, data: bytes, addr) -> None:
        self.stream.receive(data, media_sockets.media_source(addr), control=self.control)


class MediaStream(MediaPort[tuple[str, int], bytes]):
    """Permanent RTP/RTCP transport and resources for one leg's media kind."""

    def __init__(self, local_port: int, *, lease=None, rtp_socket=None,
                 rtcp_socket=None, bind_audio_socket: Callable[[int], socket.socket] | None = None) -> None:
        if not 0 < int(local_port) < 65535:
            raise ValueError("Invalid RTP/RTCP port pair")
        super().__init__()
        self.local_port = int(local_port)
        self.lease = lease
        self._bind_audio_socket = bind_audio_socket
        self.rtp_socket, self.rtcp_socket = rtp_socket, rtcp_socket
        self._socket_bindings = {}
        for name, sock in (("rtp", rtp_socket), ("rtcp", rtcp_socket)):
            if sock is not None:
                self._socket_bindings[name] = (sock, sock.fileno(), sock.getsockname())
        self.rtp_transport = self.rtcp_transport = None
        self.local_address = ""
        self.engine = None
        self.inbound_media = None
        self.state: dict[str, Any] = {}
        self.resources: dict[str, tuple[Any, Callable]] = {}
        self.dropped_unconnected = 0
        self.consumer_errors = 0
        self._pending: deque = deque(maxlen=32)
        self._start_task = self._close_task = None

    def video_leg(self, peer: VideoRtpPeer | None = None) -> VideoMediaLeg:
        """Expose the permanent video owner of this already borrowed RTP stream."""
        from .video_media_leg import video_leg
        return video_leg(self, peer)

    def validate_binding(self, *, require_bound=False) -> None:
        """Reject a stale descriptor or lease without repairing its binding."""
        if self.closed or self.quiesced or self.lease is not None and self.lease.released:
            raise StaleMediaConnection("The media leg binding has ended")
        audio = self.state.get("audio_leg")
        if audio is not None and audio.control is not None:
            if not audio.control.live:
                raise StaleMediaConnection("The audio worker released this stream")
            return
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
            self._start_task = create_deferred_task(self._start(),
                name=f"voip-media-stream-start-{self.local_port}")
        await asyncio.shield(self._start_task)

    async def _start(self) -> None:
        loop = asyncio.get_running_loop()
        audio = self.state.get("audio_leg")
        try:
            for control, port, name in ((False, self.local_port, "rtp"),
                                        (True, self.local_port + 1, "rtcp")):
                if self.closed:
                    raise RuntimeError("The media leg ended while binding")
                sock = getattr(self, name + "_socket")
                if sock is None:
                    sock = (self._bind_audio_socket or media_sockets.bind_sip_audio_socket)(port)
                    setattr(self, name + "_socket", sock)
                    self._socket_bindings[name] = (sock, sock.fileno(), sock.getsockname())
                if not control:
                    self.local_address = sock.getsockname()[0]
            if self.inbound_media is not None:
                report_socket = self.rtcp_socket
                if audio is not None and (not audio.contract.audio_rtcp_allowed
                                          or audio.contract.audio_rtcp_min_interval <= 0):
                    report_socket = None
                await self.inbound_media.prepare("audio" if audio is not None else "video",
                                                 self.rtp_socket, report_socket)
                if self.closed:
                    raise RuntimeError("The media leg ended during address discovery")
            if audio is not None and self.engine is not None:
                await self.engine.open(audio)
                # The worker now owns both descriptors. Keep only the address
                # and the logical port lease through teardown.
                self.rtp_socket.close()
                self.rtcp_socket.close()
                self.rtp_socket = self.rtcp_socket = None
                self._socket_bindings.clear()
                return
            for control, name, sock in ((False, "rtp", self.rtp_socket), (True, "rtcp", self.rtcp_socket)):
                transport, _ = await loop.create_datagram_endpoint(
                    lambda control=control: _MediaProtocol(self, control=control), sock=sock)
                if sock.family == socket.AF_INET6:
                    transport = media_sockets.DualStackTransport(transport)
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
            if control:
                self.dispatch_control(data, addr)
            else:
                self.dispatch(data, addr)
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
            self._close_task = create_deferred_task(self._close(),
                name=f"voip-media-stream-close-{self.local_port}")
        from ...core.task_cleanup import async_wait_for_cleanup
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
