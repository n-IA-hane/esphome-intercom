# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Own TCP connections and tasks independently of the SIP request protocol.

The endpoint factory is supplied by composition. This module never imports the
listener protocol at runtime and creates one endpoint for the whole listener,
not one dialog owner per TCP connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import socket
from typing import TYPE_CHECKING, Any, Callable

from ...core import sip
from .sip_listener_bind import optional_ipv6_bind
from ...core.task_runtime import create_deferred_task
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.audio_format import AudioFormat
from ...core.sip_transport import bind_flow_usage, open_sip_tcp_connection, udp_fallback_allowed_before_send
from ...core.utilities.queue_utils import put_drop_oldest
from .sip_tcp_io import SipTcpWriter, read_sip_stream_message as _read_sip_stream_message

if TYPE_CHECKING:
    from .sip_listener import (
        ApplicationRequestRouter, InfoHandler, InviteAuthorizer, InviteHandler,
        MediaUpdateHandler, OfferlessInviteHandler, ReferHandler, RegisterHandler,
        RequestHandler, SipUdpEndpoint, TcpDialogSender, TerminateHandler,
    )

# Keep the established category for existing per-module logging settings.
_LOGGER = logging.getLogger("custom_components.voip_stack.drivers.sip.sip_listener")


def _monitor_tcp_flow(writer: asyncio.StreamWriter) -> None:
    """Let the kernel detect both idle and unacknowledged dead SIP flows."""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10),
                        ("TCP_KEEPCNT", 3), ("TCP_USER_TIMEOUT", 60_000)):
        option = getattr(socket, name, None)
        if option is not None:
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, option, value)


class SipTcpServer:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        local_ip: str,
        ipv6_host: str = "",
        local_rtp_port: int,
        supported_formats: list[AudioFormat],
        supported_send_formats: list[AudioFormat] | None = None,
        supported_recv_formats: list[AudioFormat] | None = None,
        on_invite: InviteHandler,
        on_offerless_invite: OfferlessInviteHandler | None = None,
        on_media_rejected: Callable[[str, str], None] | None = None,
        codec_policy_resolver=None,
        codec_policy=None,
        invite_identity_resolver=None,
        invite_authorizer: InviteAuthorizer | None = None,
        advertised_ip: Callable[[str, str], str] | None = None,
        on_terminated: TerminateHandler | None = None,
        on_register: RegisterHandler | None = None,
        on_info: InfoHandler | None = None,
        on_media_update: MediaUpdateHandler | None = None,
        on_refer: ReferHandler | None = None,
        on_request: RequestHandler | None = None,
        request_router: ApplicationRequestRouter | None = None,
        on_flow_closed: Callable[[str, int, str], None] | None = None,
        enable_video: bool = False,
        enable_video_transcoding: bool = False,
        prefer_browser_video_send: bool = False,
        max_connections: int = 128,
        max_connections_per_host: int = 16,
        initial_message_timeout: float = 15.0,
        frame_timeout: float = 10.0,
        endpoint_factory: Callable[..., Any],
    ) -> None:
        self._endpoint_factory = endpoint_factory
        self.host = host
        self.port = port
        self.local_ip = local_ip
        self.ipv6_host = ipv6_host
        self.local_rtp_port = local_rtp_port
        self.supported_formats = supported_formats
        self.supported_send_formats = supported_send_formats
        self.supported_recv_formats = supported_recv_formats
        self.on_invite = on_invite
        self.on_offerless_invite = on_offerless_invite
        self.on_media_rejected = on_media_rejected
        self.codec_policy_resolver = codec_policy_resolver
        self.codec_policy = codec_policy
        self.invite_identity_resolver = invite_identity_resolver
        self.invite_authorizer = invite_authorizer
        self.advertised_ip = advertised_ip
        self.on_terminated = on_terminated
        self.on_register = on_register
        self.on_info = on_info
        self.on_media_update = on_media_update
        self.on_refer = on_refer
        self.on_request = on_request
        self.request_router = request_router
        self.on_flow_closed = on_flow_closed
        self.enable_video = bool(enable_video)
        self.enable_video_transcoding = bool(enable_video_transcoding)
        self.prefer_browser_video_send = bool(prefer_browser_video_send)
        self.max_connections = max(1, int(max_connections))
        self.max_connections_per_host = max(1, int(max_connections_per_host))
        self.initial_message_timeout = max(0.1, float(initial_message_timeout))
        self.frame_timeout = max(0.1, float(frame_timeout))
        self.server: asyncio.AbstractServer | None = None
        self._ipv6_server: asyncio.AbstractServer | None = None
        self.endpoint: SipUdpEndpoint | None = None
        self.endpoints: set[SipUdpEndpoint] = set()
        self._writers: dict[tuple[str, int], asyncio.StreamWriter] = {}
        self._tcp_writers: dict[tuple[str, int], SipTcpWriter] = {}
        self._dialog_queues: dict[tuple[tuple[str, int], str], asyncio.Queue[bytes]] = {}
        self._client_tasks: dict[asyncio.Task[None], str] = {}
        self._stop_task: asyncio.Task[None] | None = None

    @property
    def ipv6_ready(self) -> bool:
        return self._ipv6_server is not None and self._ipv6_server.is_serving()

    async def start(self) -> bool:
        if self._stop_task is not None:
            await async_wait_for_cleanup(self._stop_task)
            self._stop_task = None
        if self.server is not None:
            return True
        try:
            self.server = await asyncio.start_server(self._start_flow, self.host, self.port, start_serving=False)
            if self.ipv6_host:
                if not self.port:
                    self.port = self.server.sockets[0].getsockname()[1]
                with optional_ipv6_bind(_LOGGER, "TCP", self.ipv6_host, self.port):
                    # asyncio masks EADDRNOTAVAIL when every candidate fails.
                    # Bind the numeric address first so port conflicts stay fatal.
                    sock = socket.create_server((self.ipv6_host, self.port), family=socket.AF_INET6)
                    try:
                        self._ipv6_server = await asyncio.start_server(
                            self._start_flow, sock=sock, start_serving=False)
                    except BaseException:
                        sock.close()
                        raise
        except OSError as err:
            _LOGGER.error("Failed to bind SIP TCP listener: %s", err)
            await self.stop()
            return False
        # A SIP dialog belongs to the listening user agent, not to one TCP
        # connection.  RFC 3261 explicitly allows subsequent in-dialog
        # requests to arrive over a different connection.  Keep one logical
        # endpoint for the whole TCP listener and select the current writer by
        # the source address of each request.
        def _send(data: bytes, addr: tuple[str, int]) -> bool:
            tx = self._tcp_writers.get((str(addr[0]), int(addr[1])))
            return tx is not None and tx.send_nowait(data)

        self.endpoint = self._endpoint_factory(
            local_ip=self.local_ip,
            ipv6_host=self.ipv6_host,
            local_sip_port=self.port,
            local_rtp_port=self.local_rtp_port,
            supported_formats=self.supported_formats,
            supported_send_formats=self.supported_send_formats,
            supported_recv_formats=self.supported_recv_formats,
            on_invite=self.on_invite,
            on_offerless_invite=self.on_offerless_invite,
            on_media_rejected=self.on_media_rejected,
            codec_policy_resolver=self.codec_policy_resolver,
            codec_policy=self.codec_policy,
            invite_identity_resolver=self.invite_identity_resolver,
            invite_authorizer=self.invite_authorizer,
            advertised_ip=self.advertised_ip,
            on_terminated=self.on_terminated,
            on_register=self._register if self.on_register is not None else None,
            on_info=self.on_info,
            on_media_update=self.on_media_update,
            on_refer=self.on_refer,
            on_request=self.on_request,
            request_router=self.request_router,
            send_override=_send,
            request_route=self._request_route,
            transaction_flow=lambda addr: self._writers.get(addr),
            signaling_transport="TCP",
            enable_video=self.enable_video,
            enable_video_transcoding=self.enable_video_transcoding,
            prefer_browser_video_send=self.prefer_browser_video_send,
        )
        self.endpoints.add(self.endpoint)
        await self.server.start_serving()
        if self._ipv6_server is not None:
            await self._ipv6_server.start_serving()
        _LOGGER.info("SIP TCP listener ready on %s:%s", self.host, self.port)
        return True

    async def _request_route(self, target: sip.SipUri, source: tuple[str, int]) -> tuple[str, int]:
        from ...core.sip_resolution import SipServerResolver

        deadline = asyncio.get_running_loop().time() + 8.0
        listener = self.server
        if listener is None:
            raise ConnectionError("SIP TCP listener is stopped")
        async with asyncio.timeout_at(deadline):
            candidates = await SipServerResolver().resolve(target, transport="TCP")
        connection_errors = []
        for candidate in candidates:
            for host, port, transport in candidate.endpoints():
                if transport != "TCP":
                    continue
                address = (host, port)
                tx = self._tcp_writers.get(address)
                if tx is not None and tx.is_writable():
                    return address
                if len(self._client_tasks) >= self.max_connections:
                    raise ConnectionError("SIP TCP connection budget exhausted")
                try:
                    reader, writer = await open_sip_tcp_connection(host, port, deadline=deadline)
                except OSError as err:
                    connection_errors.append(err)
                    continue
                ready = asyncio.get_running_loop().create_future()
                if self.server is not listener:
                    writer.close()
                    await writer.wait_closed()
                    raise ConnectionError("The SIP TCP listener changed before flow admission")
                task = self._start_flow(reader, writer, ready)
                if task is None:
                    await writer.wait_closed()
                    raise ConnectionError("The SIP TCP flow was not admitted")
                try:
                    async with asyncio.timeout_at(deadline):
                        published = await ready
                        if not published:
                            await asyncio.gather(task, return_exceptions=True)
                except BaseException:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    raise
                if published:
                    return published
        if connection_errors and all(udp_fallback_allowed_before_send(error) for error in connection_errors):
            raise connection_errors[-1]
        raise ConnectionError("SIP subscription next hop is unreachable")

    def owns_flow(self, addr: tuple[str, int]) -> bool:
        """Whether this listener still reports the closing of that connection."""
        return (str(addr[0]), int(addr[1])) in self._writers

    async def _register(self, request, addr, transport):
        result = await self.on_register(request, addr, transport)
        # A queued REGISTER can run after its connection closed. Its Contact
        # would then have no owner left to remove it.
        if not self.owns_flow(addr) and self.on_flow_closed is not None:
            self.on_flow_closed(addr[0], addr[1], "TCP")
        return result

    def _start_flow(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                    ready: asyncio.Future | None = None) -> asyncio.Task[None] | None:
        """Reserve the socket and its per-host slot before the reader can execute."""
        peer = writer.get_extra_info("peername") or ("0.0.0.0", 0)
        addr = (str(peer[0]), int(peer[1]))
        endpoint = self.endpoint
        active_for_host = sum(host == addr[0] for host in self._client_tasks.values())
        if (self.server is None or endpoint is None or len(self._client_tasks) >= self.max_connections
                or active_for_host >= self.max_connections_per_host):
            if ready is not None and not ready.done():
                ready.set_result(None)
            writer.close()
            return None

        def finished(task: asyncio.Task[None]) -> None:
            writer.close()
            self._client_tasks.pop(task, None)
            if ready is not None and not ready.done():
                ready.set_result(None)
            if not task.cancelled() and (error := task.exception()) is not None:
                _LOGGER.error("SIP TCP flow failed", exc_info=(type(error), error, error.__traceback__))

        task = create_deferred_task(self._handle_client(endpoint, reader, writer, addr, ready),
                                    name="voip-sip-tcp-flow")
        self._client_tasks[task] = addr[0]
        task.add_done_callback(finished)
        return task

    async def _handle_client(self, endpoint: SipUdpEndpoint, reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter, addr: tuple[str, int], ready) -> None:
        if self.server is None or self.endpoint is not endpoint:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            return
        _monitor_tcp_flow(writer)
        self._writers[addr] = writer
        tx = SipTcpWriter(writer, label=f"listener {addr[0]}:{addr[1]}", reader=reader)
        tx.task.add_done_callback(lambda _task: writer.close())
        self._tcp_writers[addr] = tx
        if ready is not None and not ready.done():
            ready.set_result(addr)

        first_message = True
        keepalive_half = False
        flow_error = None
        try:
            while not reader.at_eof():
                raw = await _read_sip_stream_message(
                    reader,
                    writer=writer,
                    first_byte_timeout=(
                        self.initial_message_timeout if first_message else None
                    ),
                    frame_timeout=self.frame_timeout,
                )
                if raw is None:
                    break
                if raw == b"\r\n":
                    if keepalive_half:
                        tx.send_nowait(b"\r\n")
                    keepalive_half = not keepalive_half
                    continue
                keepalive_half = False
                try:
                    msg = sip.parse_message(raw)
                except sip.SipError:
                    # Framing is complete; a bad request need not retire the flow.
                    envelope = sip.oversized_request_envelope(raw, 400)
                    if envelope is not None:
                        request, status = envelope
                        await tx.send(sip.build_uas_response(request, status, "Bad Request"))
                    continue
                first_message = False
                if msg is not None:
                    queue = self._dialog_queues.get((addr, msg.header("Call-ID")))
                    if queue is not None:
                        if put_drop_oldest(queue, raw):
                            _LOGGER.debug("SIP TCP dialog queue full for %s; dropped oldest message", addr)
                        continue
                endpoint.submit_datagram(raw, addr, parsed=msg)
        except sip.SipMessageTooLarge as err:
            oversized = sip.oversized_request_envelope(err.headers, err.status)
            if oversized is not None:
                request, status = oversized
                response = sip.build_uas_response(request, status,
                    "Request Entity Too Large" if status == 413 else "Message Too Large")
                await tx.send(response)
        except OSError as err:
            # A socket that loses its route fails both the reader and wait_closed().
            # Keep unrelated I/O errors visible to the flow owner.
            if not isinstance(err, ConnectionError) and (
                err.errno != errno.EHOSTUNREACH or reader.exception() is not err
            ):
                raise
            flow_error = err
            _LOGGER.debug("SIP TCP peer disconnected %s:%s: %s", addr[0], addr[1], err)
        finally:
            # Closing one TCP connection must not destroy dialogs owned by
            # the listener; the peer may already have opened the replacement
            # connection used for a re-INVITE, ACK or BYE.
            # A reconnect can reuse the same advertised/source address before
            # this connection's cleanup callback runs.  Never let the stale
            # connection remove the replacement writer or its dialog queues.
            if self._writers.get(addr) is writer:
                self._writers.pop(addr, None)
                self._tcp_writers.pop(addr, None)
                for key in [key for key in self._dialog_queues if key[0] == addr]:
                    self._dialog_queues.pop(key, None)
                if self.on_flow_closed is not None:
                    try:
                        self.on_flow_closed(addr[0], addr[1], "TCP")
                    except Exception:
                        _LOGGER.exception(
                            "SIP TCP flow-close observer failed for %s:%s",
                            addr[0],
                            addr[1],
                        )
            if flow_error is None and (reader.at_eof() or writer.is_closing()):
                flow_error = ConnectionError("SIP TCP flow closed while a transaction was pending")
            endpoint.close_transaction_flow(writer, flow_error)
            await tx.close()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    def open_reused_dialog(
        self,
        addr: tuple[str, int],
        call_id: str,
    ) -> tuple[TcpDialogSender, asyncio.Queue[bytes]] | None:
        writer = self._writers.get(addr)
        tx = self._tcp_writers.get(addr)
        if writer is None or writer.is_closing() or tx is None:
            return None
        queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=64)
        key = (addr, call_id)
        self._dialog_queues[key] = queue

        def _send(data: bytes) -> bool:
            return tx.send_nowait(data)

        return _send, queue

    def bind_reused_usage(self, addr: tuple[str, int], call_id: str, usage_id: str) -> Callable[[], None]:
        """Attach a subscription dialog to the existing registered TCP flow."""
        return bind_flow_usage(self._dialog_queues, (addr, call_id), (addr, usage_id))

    def close_reused_dialog(self, addr: tuple[str, int], call_id: str) -> None:
        self._dialog_queues.pop((addr, call_id), None)

    def send_final_response(
        self,
        call_id: str,
        status: int,
        reason: str,
        *,
        answer_sdp: str = "",
        decline_reason: str = "",
        connected_identity_name: str = "",
        connected_identity_user: str = "",
        media_contract=None,
    ) -> bool:
        for endpoint in tuple(self.endpoints):
            if endpoint.send_final_response(
                call_id,
                status,
                reason,
                answer_sdp=answer_sdp,
                decline_reason=decline_reason,
                connected_identity_name=connected_identity_name,
                connected_identity_user=connected_identity_user,
                media_contract=media_contract,
            ):
                return True
        return False

    def send_bye(self, call_id: str = "") -> bool:
        for endpoint in tuple(self.endpoints):
            if endpoint.send_bye(call_id):
                return True
        return False

    async def async_send_bye(self, call_id: str = "") -> bool:
        for endpoint in tuple(self.endpoints):
            if await endpoint.async_send_bye(call_id):
                return True
        return False

    async def stop(self) -> None:
        if self._stop_task is None:
            server = self.server
            self.server = None
            self._stop_task = create_deferred_task(self._stop(server), name="voip-sip-tcp-listener-close")
        if asyncio.current_task() not in self._client_tasks:
            await async_wait_for_cleanup(self._stop_task)

    async def _stop(self, server: asyncio.AbstractServer | None) -> None:
        servers = [item for item in (server, self._ipv6_server) if item is not None]
        self._ipv6_server = None
        for listener in servers:
            listener.close()
        for tx in tuple(self._tcp_writers.values()):
            await tx.close()
        for writer in tuple(self._writers.values()):
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        current = asyncio.current_task()
        client_tasks = tuple(task for task in self._client_tasks if task is not current)
        if client_tasks:
            await asyncio.gather(*client_tasks, return_exceptions=True)
        for listener in servers:
            await listener.wait_closed()
        endpoint = self.endpoint
        self.endpoint = None
        if endpoint is not None:
            disconnected_calls = set(endpoint.pending_invites) | set(endpoint.active_dialogs)
            endpoint.cancel_request_tasks()
            await endpoint.wait_closed()
            if endpoint.on_terminated is not None:
                for call_id in disconnected_calls:
                    with contextlib.suppress(Exception):
                        await endpoint.on_terminated(call_id, "transport_closed")
            endpoint.pending_invites.clear()
            endpoint.completed_invites.clear()
            endpoint.active_dialogs.clear()
            endpoint.completed_byes.clear()
            endpoint.completed_infos.clear()
        self.endpoints.clear()
        self._writers.clear()
        self._tcp_writers.clear()
        self._dialog_queues.clear()
        self._client_tasks.clear()
