# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Unified HA SIP endpoint for UDP and TCP signaling."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any, Callable

from ...core import sdp
from ...core.sip_dialog import DialogKey
from ...core.sip_transfer import SipReferTarget, SipTransferResult
from ...core.audio_format import AudioFormat
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from .sip_tcp_server import SipTcpServer
from .sip_listener import (
    InfoHandler,
    ApplicationRequestRouter,
    InviteHandler,
    InviteAuthorizer,
    OfferlessInviteHandler,
    MediaUpdateHandler,
    RequestHandler,
    ReferHandler,
    RegisterHandler,
    SipUdpEndpoint,
    SipInvite,
    SipUdpServer,
    TerminateHandler,
)


_LOGGER = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .sip_client import SipDialog


@dataclass(frozen=True, slots=True)
class SipEndpointSnapshot:
    udp_ready: bool
    tcp_ready: bool
    pending_transactions: int
    active_dialogs: int
    pending_call_ids: tuple[str, ...]
    active_call_ids: tuple[str, ...]
    last_sip_event: str
    last_sip_status_code: int
    last_sip_reason: str

    @property
    def pending_invites(self) -> int:
        return self.pending_transactions


@dataclass(slots=True)
class PreparedEndpointVideoReinvite:
    """Full accepted SDP awaiting its permanent media owner's commit.

    A video intent may also negotiate audio, DTMF and RTCP. Compensation
    therefore returns another complete staged answer for the same owner.
    """

    endpoint: Any
    call_id: str | None
    previous: SipInvite | SipDialog
    candidate: SipInvite | SipDialog
    committed: bool = False
    previous_video_direction: str | None = None
    video_offer_formats_for_restore: (
        Callable[[tuple[sdp.RtpVideoFormat, ...]], tuple[sdp.RtpVideoFormat, ...]] | None
    ) = None
    previous_local_sdp: str = ""

    @property
    def owner_identity(self):
        return (self.endpoint, self.call_id, self.previous.call_id)

    def current_contract(self) -> SipInvite | SipDialog | None:
        """Read the actual revision from the same SIP role and wire participation."""
        if self.call_id is None:
            active = self.endpoint.dialog
            return active if active is not None and active.call_id == self.previous.call_id else None
        incoming = self.endpoint.active_dialogs.get(self.call_id)
        return incoming.invite if incoming is not None else None

    def is_current(self, candidate) -> bool:
        """Fence completion by the exact dialog object."""
        return candidate is not None and self.current_contract() is candidate

    def validate(self) -> None:
        """Require the exact accepted offer, baseline and live signaling owner."""
        expected = self.candidate if self.committed else self.previous
        if not self.is_current(expected):
            raise RuntimeError("The prepared SIP dialog changed before publication")
        if self.call_id is None:
            if self.endpoint._closing:
                raise RuntimeError("The prepared SIP dialog is closing")
            if not self.committed:
                identity = self.endpoint.prepared_reinvite_identity(self.candidate)
                if (identity is None or identity.owner is not self.endpoint
                        or identity.previous is not self.previous
                        or identity.candidate is not self.candidate):
                    raise RuntimeError("The prepared SIP offer was replaced")
        else:
            active = self.endpoint.active_dialogs.get(self.call_id)
            if active is None or active.termination_task is not None:
                raise RuntimeError("The prepared SIP dialog is closing")
            pending = active.prepared_video_reinvite
            if not self.committed and (pending is None or pending[0] is not self.previous
                    or pending[1] is not self.candidate):
                raise RuntimeError("The prepared SIP offer was replaced")

    def abort(self) -> None:
        """Retire only this pending offer; a successor cannot be aborted."""
        if not self.is_current(self.previous):
            return
        if self.call_id is None:
            identity = self.endpoint.prepared_reinvite_identity(self.candidate)
            if (identity is None or identity.previous is not self.previous
                    or identity.candidate is not self.candidate):
                return
            self.endpoint.abort_prepared_reinvite(self.previous, self.candidate)
        else:
            active = self.endpoint.active_dialogs.get(self.call_id)
            pending = active.prepared_video_reinvite if active is not None else None
            if pending is None or pending[0] is not self.previous or pending[1] is not self.candidate:
                return
            self.endpoint.abort_prepared_reinvite(self.call_id, self.previous, self.candidate)

    async def compensate(self, current):
        """Return the actual fresh answer without publishing its media."""
        if not self.is_current(current):
            return None
        if current is self.previous:
            # The peer already accepted candidate. Its signaling owner must
            # adopt that baseline before offering compensation; the data
            # plane remains the responsibility of the permanent media owner.
            if not self.commit():
                return None
            current = self.candidate
        if self.call_id is None:
            local_description = current.local_sdp_body
            kwargs = ({"video_offer_formats": self.video_offer_formats_for_restore}
                if self.video_offer_formats_for_restore is not None else {})
            restored = await self.endpoint.restore_prepared_reinvite(
                self.previous, current, commit=False, **kwargs)
        else:
            active = self.endpoint.active_dialogs.get(self.call_id)
            if active is None or active.invite is not current:
                return None
            local_description = active.local_sdp_body or active.answer_sdp
            restored = await self.endpoint.restore_prepared_reinvite(
                self.call_id, self.previous, current,
                previous_local_sdp=self.previous_local_sdp,
                video_offer_formats=self.video_offer_formats_for_restore,
                commit=False)
        if restored is None or not self.is_current(current):
            return None
        return PreparedEndpointVideoReinvite(
            self.endpoint, self.call_id, current, restored,
            previous_local_sdp=local_description,
            video_offer_formats_for_restore=self.video_offer_formats_for_restore)

    def commit(self) -> bool:
        if self.committed:
            return self.is_current(self.candidate)
        args = (
            (self.previous, self.candidate) if self.call_id is None
            else (self.call_id, self.previous, self.candidate)
        )
        self.committed = self.endpoint.commit_prepared_reinvite(*args)
        return self.committed



def _hold_direction_offer(body, directions):
    """Keep codecs, ports and session attributes, overriding active media directions."""
    streams = dict(zip(("audio", "video"), directions, strict=True))
    lines = []
    direction = None
    for line in body.splitlines():
        if line.startswith("m="):
            if direction:
                lines.append("a=" + direction)
            kind, port, *_ = line[2:].split()
            direction = streams.get(kind) if port != "0" else None
        if direction and line in {"a=inactive", "a=sendrecv", "a=sendonly", "a=recvonly"}:
            continue
        lines.append(line)
    if direction:
        lines.append("a=" + direction)
    return "\r\n".join(lines) + "\r\n"


async def prepare_hold_offer(peer, server, resume):
    """Resolve the current UAC or UAS once, keeping the complete accepted answer."""
    if peer.dialog is not None:
        owner = peer.dialog
        wire_id = None
        previous = owner.dialog
        if previous is None:
            raise RuntimeError("The SIP dialog has ended")
        body = previous.local_sdp_body
    else:
        wire_id = peer.sip_call_id or peer.leg_id
        owner = server.dialog_owner(wire_id) if isinstance(server, SipEndpointManager) else server
        active = owner.active_dialogs.get(wire_id) if owner is not None else None
        if active is None or active.invite is None:
            raise RuntimeError("The SIP dialog has ended")
        previous = active.invite
        body = active.local_sdp_body or active.answer_sdp
    video = sdp.parse_video_sdp(body)
    original = (str(sdp.parse_sdp(body)["direction"]), str(video["direction"]) if video else "inactive")
    # The waiting participant may still receive a PBX cue. Never add a
    # sending direction to a port that could not already send before hold.
    directions = resume or ("sendonly" if original[0] in {"sendrecv", "sendonly"} else "inactive", "inactive")
    template = _hold_direction_offer(body, directions)
    # A mapped SDP port can differ from the permanent local socket.
    video_port = int(video["media_port"]) if video else 0
    if wire_id is None and video_port:
        video_port = previous.local_video_rtp_port
    options = dict(offer_template=template, session_refresh=True, local_hold=resume is None,
        local_video_rtp_port=video_port,
        video_direction=directions[1], video_formats=tuple(sdp.offered_video_formats(template)))
    if wire_id is None:
        result = await owner.async_prepare_local_offer(expected_dialog=previous, **options)
    else:
        result = await owner.async_prepare_local_offer(wire_id, expected_invite=previous, **options)
    if result.candidate is None:
        raise RuntimeError(f"SIP media change declined ({result.sip_status or result.status})")
    return PreparedEndpointVideoReinvite(owner, wire_id, previous, result.candidate,
        previous_video_direction=original[1], previous_local_sdp=body), original


class SipEndpointManager:
    """Own the HA SIP signaling endpoint across UDP and TCP.

    The manager is the integration-facing object. The UDP and TCP server
    classes remain transport-specific adapters, but call control code should
    not pick one blindly.
    """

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
        udp_enabled: bool = True,
        tcp_enabled: bool = True,
        enable_video: bool = False,
        enable_video_transcoding: bool = False,
        prefer_browser_video_send: bool = False,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.local_ip = local_ip
        self.ipv6_host = ipv6_host
        self.local_rtp_port = int(local_rtp_port)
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
        self.udp_enabled = bool(udp_enabled)
        self.tcp_enabled = bool(tcp_enabled)
        self.enable_video = bool(enable_video)
        self.enable_video_transcoding = bool(enable_video_transcoding)
        self.prefer_browser_video_send = bool(prefer_browser_video_send)
        if self.enable_video and not callable(self.on_media_update):
            raise ValueError(
                "video-enabled SIP endpoints require an explicit media-update handler"
            )
        self.udp_server: SipUdpServer | None = None
        self.tcp_server: SipTcpServer | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._start_task: asyncio.Task[bool] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self._messaging: set[tuple] = set()
        self._stopping = False
        self._stopped = False
        self._attached_dialog_endpoints: set[Any] = set()

    async def start(self) -> bool:
        async with self._lifecycle_lock:
            if self._stopping or self._stopped:
                raise RuntimeError("SIP endpoint manager has already been stopped")
            if self._start_task is None:
                self._start_task = create_deferred_task(
                    self._start(),
                    name=f"voip-sip-endpoint-start-{self.port}",
                )
            task = self._start_task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await async_wait_for_cleanup(task)
            raise

    async def _start(self) -> bool:
        if not self.udp_enabled and not self.tcp_enabled:
            _LOGGER.error("Cannot start SIP endpoint manager: no signaling transport is enabled")
            return False
        if (
            (not self.udp_enabled or self.udp_server is not None)
            and (not self.tcp_enabled or self.tcp_server is not None)
        ):
            return True

        udp: SipUdpServer | None = None
        tcp: SipTcpServer | None = None
        published = False
        try:
            if self.udp_enabled:
                udp = SipUdpServer(
                    host=self.host,
                    port=self.port,
                    local_ip=self.local_ip,
                    ipv6_host=self.ipv6_host,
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
                    on_register=self.on_register,
                    on_info=self.on_info,
                    on_media_update=self.on_media_update,
                    on_refer=self.on_refer,
                    on_request=self.on_request,
                    request_router=self.request_router,
                    enable_video=self.enable_video,
                    enable_video_transcoding=self.enable_video_transcoding,
                    prefer_browser_video_send=self.prefer_browser_video_send,
                )
                if not await udp.start():
                    return False
                if self.ipv6_host and not self.port:
                    self.port = udp.port

            if self.tcp_enabled:
                tcp = SipTcpServer(
                    endpoint_factory=SipUdpEndpoint,
                    host=self.host,
                    port=self.port,
                    local_ip=self.local_ip,
                    ipv6_host=self.ipv6_host,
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
                    on_register=self.on_register,
                    on_info=self.on_info,
                    on_media_update=self.on_media_update,
                    on_refer=self.on_refer,
                    on_request=self.on_request,
                    request_router=self.request_router,
                    on_flow_closed=self.on_flow_closed,
                    enable_video=self.enable_video,
                    enable_video_transcoding=self.enable_video_transcoding,
                    prefer_browser_video_send=self.prefer_browser_video_send,
                )
                if not await tcp.start():
                    return False
                if self.ipv6_host and not self.port:
                    self.port = tcp.port

            if self._stopping or self._stopped:
                return False
            self.udp_server = udp
            self.tcp_server = tcp
            if udp is not None and udp.endpoint is not None and tcp is not None:
                udp.endpoint.application_tcp_endpoint = tcp.endpoint
                if tcp.endpoint is not None:
                    tcp.endpoint.application_udp_endpoint = udp.endpoint
            published = True
            transports = "+".join(
                name
                for name, enabled in (
                    ("UDP", self.udp_enabled),
                    ("TCP", self.tcp_enabled),
                )
                if enabled
            )
            _LOGGER.info("SIP endpoint manager ready on %s/%s", transports, self.port)
            return True
        finally:
            if not published:
                cleanup = asyncio.gather(
                    *(server.stop() for server in (udp, tcp) if server is not None),
                    return_exceptions=True,
                )
                with contextlib.suppress(asyncio.CancelledError):
                    await async_wait_for_cleanup(cleanup)

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._stopping = True
            if self._stop_task is None:
                self._stop_task = create_deferred_task(
                    self._stop(),
                    name=f"voip-sip-endpoint-stop-{self.port}",
                )
            task = self._stop_task
        await async_wait_for_cleanup(task)

    async def _stop(self) -> None:
        start_task = self._start_task
        if start_task is not None and not start_task.done():
            start_task.cancel()
            await asyncio.gather(start_task, return_exceptions=True)
        udp = self.udp_server
        tcp = self.tcp_server
        self.udp_server = None
        self.tcp_server = None
        try:
            if udp is not None or tcp is not None:
                results = await asyncio.gather(
                    *(server.stop() for server in (udp, tcp) if server is not None),
                    return_exceptions=True,
                )
                failures = [result for result in results if isinstance(result, BaseException)]
                if failures:
                    raise BaseExceptionGroup("SIP listeners failed to close", failures)
        finally:
            self._stopped = True

    @property
    def ipv6_ready(self) -> bool:
        """All enabled transports must be listening on the configured IPv6 address."""
        return bool(self.ipv6_host and (self.udp_enabled or self.tcp_enabled)
                    and (not self.udp_enabled or self.udp_server and self.udp_server.ipv6_ready)
                    and (not self.tcp_enabled or self.tcp_server and self.tcp_server.ipv6_ready))

    def owns_tcp_flow(self, addr: tuple[str, int]) -> bool:
        return self.tcp_server is not None and self.tcp_server.owns_flow(addr)

    @property
    def servers(self) -> list[object]:
        return [server for server in (self.udp_server, self.tcp_server) if server is not None]

    def _pending_call_ids(self, server: object) -> set[str]:
        endpoint = getattr(server, "endpoint", None)
        pending = getattr(endpoint, "pending_invites", None)
        if isinstance(pending, dict):
            return set(pending)
        ids: set[str] = set()
        endpoints = getattr(server, "endpoints", None)
        if isinstance(endpoints, set):
            for endpoint in endpoints:
                pending = getattr(endpoint, "pending_invites", None)
                if isinstance(pending, dict):
                    ids.update(pending)
        return ids

    def server_for_pending_call(self, call_id: str) -> object | None:
        if not call_id:
            return None
        for server in self.servers:
            if call_id in self._pending_call_ids(server):
                return server
        return None

    def pending_call_ids(self) -> set[str]:
        ids: set[str] = set()
        for server in self.servers:
            ids.update(self._pending_call_ids(server))
        return ids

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
        preferred = self.server_for_pending_call(call_id)
        candidates = [preferred] if preferred is not None else self.servers
        for server in candidates:
            send = getattr(server, "send_final_response", None)
            if callable(send) and send(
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
        for server in self.servers:
            send = getattr(server, "send_bye", None)
            if callable(send) and send(call_id):
                return True
        return False

    async def async_send_bye(self, call_id: str = "") -> bool:
        """Wait for the existing dialog owner's BYE transaction and cleanup."""
        candidates = [endpoint for endpoint in self._dialog_endpoints()
                      if call_id in endpoint.active_dialogs]
        if not call_id:
            candidates = [endpoint for endpoint in self._dialog_endpoints()
                          if endpoint.active_dialogs]
            if sum(len(endpoint.active_dialogs) for endpoint in candidates) != 1:
                return False
        if len(candidates) != 1:
            return False
        return await candidates[0].async_send_bye(call_id)

    def _dialog_endpoints(self) -> Iterator[SipUdpEndpoint]:
        """Yield each dialog owner once, including shared TCP listener owners."""
        seen: set[int] = set()
        for server in self.servers:
            endpoint = getattr(server, "endpoint", None)
            if endpoint is not None and id(endpoint) not in seen:
                seen.add(id(endpoint))
                yield endpoint
            endpoints = getattr(server, "endpoints", None)
            if isinstance(endpoints, set):
                for endpoint in endpoints:
                    if id(endpoint) not in seen:
                        seen.add(id(endpoint))
                        yield endpoint
        for endpoint in tuple(self._attached_dialog_endpoints):
            if id(endpoint) not in seen:
                seen.add(id(endpoint))
                yield endpoint

    def attach_dialog_endpoint(self, endpoint: Any) -> None:
        """Expose a transport-owned endpoint through common dialog control."""

        self._attached_dialog_endpoints.add(endpoint)

    def detach_dialog_endpoint(self, endpoint: Any) -> None:
        """Remove a transport endpoint after its flow is closed."""

        self._attached_dialog_endpoints.discard(endpoint)

    async def async_prepare_video_reinvite(
        self,
        call_id: str,
        **kwargs,
    ) -> PreparedEndpointVideoReinvite | None:
        """Stage a local video offer on the transport owning the dialog."""

        for endpoint in self._dialog_endpoints():
            dialog = endpoint.active_dialogs.get(call_id)
            if dialog is None or dialog.invite is None:
                continue
            previous = dialog.invite
            local_description = (
                getattr(dialog, "local_sdp_body", "")
                or getattr(dialog, "answer_sdp", "")
            )
            local_video = (
                sdp.parse_video_sdp(local_description)
                if previous.video_format is not None and local_description else None
            )
            candidate = await endpoint.async_prepare_video_reinvite(
                call_id, **kwargs
            )
            if candidate is None:
                return None
            return PreparedEndpointVideoReinvite(
                endpoint, call_id, previous, candidate,
                previous_video_direction=(str(local_video["direction"]) if local_video else None),
                previous_local_sdp=local_description,
            )
        return None

    def video_reinvite_result(self, call_id: str) -> tuple[int, str]:
        """Return the last local video offer result from the dialog owner."""

        for endpoint in self._dialog_endpoints():
            dialog = endpoint.active_dialogs.get(call_id)
            if dialog is None:
                continue
            return (
                int(getattr(dialog, "local_video_reinvite_status", 0) or 0),
                str(getattr(dialog, "local_video_reinvite_reason", "") or ""),
            )
        return (0, "")

    async def async_request_video_keyframe(self, call_id: str) -> bool:
        """Ask the transport owning an inbound dialog for a decoder refresh."""

        for endpoint in self._dialog_endpoints():
            if call_id not in endpoint.active_dialogs:
                continue
            request = getattr(endpoint, "request_video_keyframe", None)
            return bool(callable(request) and await request(call_id))
        return False

    def _contact_endpoint(self, transport):
        if transport.upper() not in {"UDP", "TCP"}:
            return None
        server = self.tcp_server if transport.upper() == "TCP" else self.udp_server
        return getattr(server, "endpoint", None)

    async def restore_dialogs(self, rows):
        """Resume datagram subscriptions through the new listener's transaction owner."""
        endpoint = self._contact_endpoint("UDP")
        if endpoint is not None and endpoint.request_router is not None:
            await endpoint.request_router.restore_dialogs(rows, endpoint._send_application_follow_up)

    async def async_options(self, uri: str, addr: tuple[str, int], transport: str, *, timeout: float = 3.0):
        """Use the listener transport, including an already registered TCP flow."""
        endpoint = self._contact_endpoint(transport)
        return await endpoint.async_options(uri, addr, timeout=timeout) if endpoint is not None else None

    async def async_message(self, binding, body: bytes, *, active, timeout=5.0) -> int:
        """Deliver one RFC 3428 request on this registered client's signaling flow."""
        from ...core.sip import SipUri

        endpoint = self._contact_endpoint(binding.transport)
        if endpoint is None or not active():
            return 480
        key = binding.flow_key
        if key in self._messaging:
            return 491
        self._messaging.add(key)
        try:
            response = await endpoint.async_contact_request("MESSAGE", binding.contact_uri,
                (binding.source_host, binding.source_port), headers=(("Content-Type", "text/plain;charset=UTF-8"),),
                timeout=timeout, active=active, body=body,
                recipient_uri=str(SipUri(binding.username, self.local_ip, self.port)))
            return response.status_code if response is not None else 408
        except ValueError:
            return 513
        except (OSError, ConnectionError):
            return 503
        finally:
            self._messaging.discard(key)

    async def async_snom_check_sync(self, uri, addr, transport, *, active, on_sent, timeout=3.0):
        return await self.async_check_sync(uri, addr, transport, active=active, on_sent=on_sent, timeout=timeout)

    async def async_check_sync(self, uri, addr, transport, *, active, on_sent, timeout=3.0):
        """Ask one registered flow to re-read its settings, without requesting a reboot."""
        endpoint = self._contact_endpoint(transport)
        if endpoint is None:
            return None
        return await endpoint.async_contact_request("NOTIFY", uri, addr,
            headers=(("Event", "check-sync;reboot=false"), ("Subscription-State", "terminated")),
            timeout=timeout, active=active, on_sent=on_sent)

    async def send_dtmf_info(self, call_id: str, digit: str, *, duration_ms: int = 160) -> bool:
        """Send DTMF INFO through the transport owning an inbound dialog."""

        for endpoint in self._dialog_endpoints():
            if call_id not in endpoint.active_dialogs:
                continue
            send = getattr(endpoint, "send_dtmf_info", None)
            return bool(callable(send) and await send(call_id, digit, duration_ms=duration_ms))
        return False

    async def async_update_connected_identity(
        self, call_id: str, name: str, uri: str, *, expected_key=None, is_current=None,
    ) -> bool:
        """Use the sole inbound dialog owner for an RFC 4916 UPDATE."""
        owners = [endpoint for endpoint in self._dialog_endpoints()
                  if endpoint.dialog_key(call_id) is not None]
        return bool(len(owners) == 1 and await owners[0].async_update_connected_identity(
            call_id, name, uri, expected_key=expected_key, is_current=is_current))

    async def acquire_replacement_dialog(self, replaces):
        matches = [endpoint for endpoint in self._dialog_endpoints()
                   if endpoint.invite_for_replaces(replaces) is not None]
        return await matches[0].acquire_replacement_dialog(replaces) if len(matches) == 1 else None

    def invite_for_replaces(self, replaces):
        matches = [invite for endpoint in self._dialog_endpoints()
                   if (invite := endpoint.invite_for_replaces(replaces)) is not None]
        return matches[0] if len(matches) == 1 else None

    def invite_for_call(self, call_id: str) -> SipInvite | None:
        matches = [invite for endpoint in self._dialog_endpoints()
                   if (invite := endpoint.invite_for_call(call_id)) is not None]
        return matches[0] if len(matches) == 1 else None

    def dialog_owner(self, call_id: str) -> SipUdpEndpoint | None:
        """Select the sole transport authorized to renegotiate a confirmed dialog."""
        owners = [endpoint for endpoint in self._dialog_endpoints()
                  if endpoint.invite_for_call(call_id) is not None]
        return owners[0] if len(owners) == 1 else None

    def peer_offer_for_call(self, call_id: str) -> bytes | None:
        owner = self.dialog_owner(call_id)
        return owner.peer_offer_for_call(call_id) if owner is not None else None

    def recheck_contact(self, call_id: str) -> None:
        if owner := self.dialog_owner(call_id):
            owner.recheck_contact(call_id)

    def local_sdp_for_call(self, call_id: str) -> str:
        """Read an actually transmitted description from its one SIP owner."""
        dialogs = [dialog for endpoint in self._dialog_endpoints()
                   if (dialog := endpoint.active_dialogs.get(call_id)) is not None]
        if dialogs:
            return (dialogs[0].local_sdp_body or dialogs[0].answer_sdp) if len(dialogs) == 1 else ""
        pending = [offer for endpoint in self._dialog_endpoints()
                   if (offer := endpoint.pending_invites.get(call_id)) is not None]
        return pending[0].sent_sdp if len(pending) == 1 else ""

    def revise_pending_answer(self, call_id, answer_sdp, media_contract):
        owners = [endpoint for endpoint in self._dialog_endpoints() if call_id in endpoint.pending_invites]
        if len(owners) != 1:
            raise RuntimeError("The initial answer has no unique SIP owner")
        owners[0].revise_pending_answer(call_id, answer_sdp, media_contract)

    def dialog_key(self, call_id: str) -> DialogKey | None:
        for endpoint in self._dialog_endpoints():
            if (key := endpoint.dialog_key(call_id)) is not None:
                return key
        return None

    def authenticated_refer_principal(self, call_id, flow):
        """Read one existing UAS owner's authenticated flow principal."""
        owners = [endpoint for endpoint in self._dialog_endpoints()
                  if endpoint.dialog_key(call_id) is not None]
        return owners[0].authenticated_refer_principal(call_id, flow) if len(owners) == 1 else ""

    def refer_operation_for(self, call_id: str) -> asyncio.Task[None] | None:
        return next((task for endpoint in self._dialog_endpoints()
                     if (task := endpoint.refer_operation_for(call_id)) is not None), None)

    def observe_refer_operation(self, call_id, task):
        owners = [endpoint for endpoint in self._dialog_endpoints() if endpoint.dialog_key(call_id) is not None]
        return len(owners) == 1 and owners[0].observe_refer_operation(call_id, task)

    def local_uri_for_call(self, call_id: str) -> str:
        for endpoint in self._dialog_endpoints():
            if uri := endpoint.local_uri_for_call(call_id):
                return uri
        return ""

    def remote_target_for_call(self, call_id: str) -> str:
        for endpoint in self._dialog_endpoints():
            if uri := endpoint.remote_target_for_call(call_id):
                return uri
        return ""

    def remote_uri_for_call(self, call_id: str) -> str:
        for endpoint in self._dialog_endpoints():
            if uri := endpoint.remote_uri_for_call(call_id):
                return uri
        return ""

    async def async_refer(self, call_id: str, target: SipReferTarget) -> SipTransferResult | None:
        """Delegate REFER to the transport which owns the dialog."""
        for endpoint in self._dialog_endpoints():
            if call_id in endpoint.active_dialogs:
                return await endpoint.async_refer(call_id, target)
        return None

    def _active_dialog_count_for(self, server: object) -> int:
        endpoint = getattr(server, "endpoint", None)
        active = getattr(endpoint, "active_dialogs", None)
        count = len(active) if isinstance(active, dict) else 0
        endpoints = getattr(server, "endpoints", None)
        if isinstance(endpoints, set):
            for endpoint in endpoints:
                active = getattr(endpoint, "active_dialogs", None)
                if isinstance(active, dict):
                    count += len(active)
        return count

    def _active_call_ids(self, server: object) -> set[str]:
        endpoint = getattr(server, "endpoint", None)
        active = getattr(endpoint, "active_dialogs", None)
        ids = set(active) if isinstance(active, dict) else set()
        endpoints = getattr(server, "endpoints", None)
        if isinstance(endpoints, set):
            for endpoint in endpoints:
                active = getattr(endpoint, "active_dialogs", None)
                if isinstance(active, dict):
                    ids.update(active)
        return ids

    def _endpoint_snapshots(self) -> list[dict]:
        snapshots: list[dict] = []
        for server in self.servers:
            endpoint = getattr(server, "endpoint", None)
            snap = getattr(endpoint, "snapshot", None)
            if callable(snap):
                snapshots.append(dict(snap()))
            endpoints = getattr(server, "endpoints", None)
            if isinstance(endpoints, set):
                for endpoint in endpoints:
                    snap = getattr(endpoint, "snapshot", None)
                    if callable(snap):
                        snapshots.append(dict(snap()))
        return snapshots

    def active_dialog_count(self) -> int:
        return sum(self._active_dialog_count_for(server) for server in self.servers)

    def snapshot(self) -> SipEndpointSnapshot:
        pending_ids: set[str] = set()
        active_ids: set[str] = set()
        for server in self.servers:
            pending_ids.update(self._pending_call_ids(server))
            active_ids.update(self._active_call_ids(server))
        last_event = ""
        last_status = 0
        last_reason = ""
        for snap in self._endpoint_snapshots():
            if snap.get("last_sip_event"):
                last_event = str(snap.get("last_sip_event") or "")
                last_status = int(snap.get("last_sip_status_code") or 0)
                last_reason = str(snap.get("last_sip_reason") or "")
        return SipEndpointSnapshot(
            udp_ready=self.udp_server is not None,
            tcp_ready=self.tcp_server is not None,
            pending_transactions=len(pending_ids),
            active_dialogs=self.active_dialog_count(),
            pending_call_ids=tuple(sorted(pending_ids)),
            active_call_ids=tuple(sorted(active_ids)),
            last_sip_event=last_event,
            last_sip_status_code=last_status,
            last_sip_reason=last_reason,
        )
