# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP trunk registration for provider/PBX interop.

The registration TCP flow is replaceable transport state, not dialog state.
Confirmed inbound dialogs remain keyed by Call-ID and tags when a provider
reconnects; only explicit local shutdown, BYE or normal call lifecycle cleanup
may terminate them.  This separation is essential for in-dialog re-INVITE and
BYE requests delivered on a replacement connection.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, replace
import errno
import ipaddress
import logging
import socket
import ssl
import time
import uuid
from typing import Any, Awaitable, Callable

from .trunk_identity import LocalSipPortError, normalized_trunk_local_port, trusted_networks
from .sip_registration_policy import TRUNK_OPTIONS_FIELD
from .sip_capture import send_sip_datagram

from ...core import sip
from ...core.codec_policy import DEFAULT_AUDIO_CODECS
from ...core.sip_transport import bind_flow_usage, default_tls_context
from ...core.sip_invite_size import DigestBudget, InviteSizePolicy
from ...core.sip_auth import DigestChallengeTracker, build_digest_authorization
from ...core.sip_resolution import SipServerResolver, SipServerTarget
from ...core.sip_transaction import SIP_T1, SIP_T2, SIP_TIMER_F, SipClientTransaction, transaction_key
from .sip_udp_io import SipDatagramQueueProtocol
from .sip_tcp_io import SipTcpWriter, read_sip_stream_message as _read_sip_stream_message
from ...core.utilities.queue_utils import put_drop_oldest
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task


_LOGGER = logging.getLogger(__name__)
_MAX_TRUNK_REQUEST_TASKS = 32
_MAX_TRUNK_INVITE_TASKS = 24
_REGISTER_RETRY_INITIAL = 5.0
_REGISTER_RETRY_MAX = 60.0
_UDP_KEEPALIVE_INTERVAL = 25.0

TrunkRequestHandler = Callable[[bytes, tuple[str, int]], Awaitable[None]]


def _registration_contact(message: sip.SipMessage, contact_uri: str) -> dict[str, str | None] | None:
    """Find this line in the registrar's list of current bindings."""
    owned = sip.parse_sip_uri(contact_uri) if contact_uri else None
    contacts = [item for header in message.header_values("Contact")
                for item in sip._split_comma_header_values(header)]
    for contact in contacts:
        head, parameters = sip._split_semicolon_params(contact)
        try:
            target = sip.parse_sip_uri(head)
        except sip.SipError:
            continue
        if owned is not None and (target.user, target.host.casefold(), sip.sip_default_port(target)) != (
                owned.user, owned.host.casefold(), sip.sip_default_port(owned)):
            continue
        if owned is None and len(contacts) != 1:
            continue
        if owned is not None and (line := dict(target.params).get("line")) and line != dict(owned.params).get("line"):
            continue
        return dict(parameters)
    return None


def _registration_expires(message: sip.SipMessage, default: int, contact_uri: str = "") -> int:
    contact = _registration_contact(message, contact_uri)
    for value in ((contact or {}).get("expires"), message.header("Expires")):
        try:
            return max(0, min(86400, int(value)))
        except (TypeError, ValueError):
            continue
    return max(0, int(default))


def _registration_refresh_delay(configured_expires: int, expires_at: float, now: float) -> float:
    """Refresh before the granted expiry, including short PBX bindings."""

    until_expiry = max(1.0, float(expires_at) - float(now) - 10.0)
    return max(1.0, min(float(configured_expires) * 0.8, until_expiry))


@dataclass(frozen=True, slots=True)
class SipTrunkConfig:
    enabled: bool
    transport: str
    server: str
    port: int
    domain: str
    username: str
    auth_username: str
    password: str
    expires: int
    options_interval: int
    outbound_proxy: str = ""
    register: bool = True
    allowed_ips: tuple[str, ...] = ()
    inbound_account: str = ""
    registration_id: int = 1
    audio_codecs: tuple[str, ...] | None = DEFAULT_AUDIO_CODECS
    video_codecs: tuple[str, ...] | None = None
    outbound_media_address: str = ""
    media_nat_mode: str = ""
    allow_large_invite_tcp: bool = False
    path_mtu: int = 0
    fixed_sip_port: int = 0

    def __post_init__(self):
        object.__setattr__(self, "fixed_sip_port", normalized_trunk_local_port(
            self.fixed_sip_port, register=self.register, transport=self.transport, inbound_account=self.inbound_account))
        TRUNK_OPTIONS_FIELD.validate(self.options_interval)
        InviteSizePolicy(allow_large_tcp=self.allow_large_invite_tcp, path_mtu=self.path_mtu)


@dataclass(slots=True)
class _UdpDialogFlow:
    """One dialog's bounded inbox and destinations on the trunk-owned socket."""

    transport: asyncio.DatagramTransport
    registrar: tuple[str, int]
    responses: asyncio.Queue[tuple[bytes, tuple[str, int]]]
    next_hops: set[tuple[str, int]]


@dataclass(frozen=True, slots=True)
class _UdpBinding:
    """The last accepted Contact, including the flow on which it was observed."""

    transport: asyncio.DatagramTransport
    registrar: tuple[str, int]
    uri: str
    mapping: tuple[str, int] | None
    pending: str = ""


class _RegistrationSocket(SipDatagramQueueProtocol):
    """Keep one UDP reader during validation of the same line on its fixed port."""

    def __init__(self, owner: SipTrunkClient) -> None:
        super().__init__(owner.queue)
        self.registrations = {owner.queue: (owner.call_id, owner._keepalive_call_id)}

    def stage(self, candidate: SipTrunkClient) -> None:
        if len(self.registrations) != 1:
            raise LocalSipPortError("in_use")
        self.registrations[candidate.queue] = (candidate.call_id, candidate._keepalive_call_id)

    def release(self, owner: SipTrunkClient) -> None:
        self.registrations.pop(owner.queue, None)
        if not self.registrations:
            if self.transport is not None:
                self.transport.close()
        elif self.queue is owner.queue:
            self.queue = next(iter(self.registrations))

    def destination_queue(self, data: bytes):
        # Only the candidate's own transactions cross the validation boundary.
        # The installed client continues to admit every new request until commit.
        if len(self.registrations) > 1:
            try:
                message = sip.parse_message(data)
            except sip.SipError:
                return self.queue
            if message.is_response:
                call_id = message.header("Call-ID")
                for queue, identities in self.registrations.items():
                    if call_id in identities:
                        return queue
        return self.queue


class SipTrunkClient:
    def __init__(
        self,
        *,
        config: SipTrunkConfig,
        local_ip: str,
        local_sip_port: int,
        local_ipv6: str = "",
        target_resolver: SipServerResolver | None = None,
        tls_context: ssl.SSLContext | None = None,
        trunk_id: str = "",
    ) -> None:
        if not config.register and config.transport.lower() not in {"udp", "tcp"}:
            raise ValueError("Static trunks require UDP or TCP; inbound TLS requires registration")
        self.config = config
        if not 1 <= config.registration_id < 2 ** 31:
            raise ValueError("SIP outbound reg-id must be between 1 and 2147483647")
        self.trunk_id = str(trunk_id)
        self.contact_line = uuid.uuid4().hex if self.trunk_id else ""
        self._registration_attempted = asyncio.Event()
        self.on_state_change: Callable[[], None] | None = None
        self._trusted_networks = (
            trusted_networks(config.allowed_ips) if not config.register and not config.inbound_account else ()
        )
        self.local_ip = local_ip
        self.local_ipv6 = local_ipv6 or (local_ip if ":" in local_ip else "")
        if config.fixed_sip_port and config.fixed_sip_port == int(local_sip_port):
            raise LocalSipPortError("in_use")
        self.local_sip_port = config.fixed_sip_port or int(local_sip_port)
        self.transport_name = (config.transport or "udp").upper()
        self.queue: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue(maxsize=128)
        self.responses: asyncio.Queue[sip.SipMessage] = asyncio.Queue(maxsize=32)
        self.protocol: SipDatagramQueueProtocol | None = None
        self._previous_udp: _RegistrationSocket | None = None
        self.transport: asyncio.DatagramTransport | None = None
        self._udp_local_port: int | None = None
        self._udp_binding: _UdpBinding | None = None
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._tcp_writer: SipTcpWriter | None = None
        self._tcp_connect_lock = asyncio.Lock()
        self._reader_ready = asyncio.Event()
        self._refresh_wakeup = asyncio.Event()
        self._refreshing = False
        self._request_tasks: set[asyncio.Task[None]] = set()
        self._invite_tasks: set[asyncio.Task[None]] = set()
        self.call_id = sip.make_call_id("trunk-register")
        self.local_tag = sip.make_tag()
        self.cseq = 1
        self.registered = False
        self._static_qualified = False
        self.status_code = 0
        self.status_reason = ""
        self.last_sip_event = ""
        self.expires_at = 0.0
        self._minimum_registration_expires = 0
        self._refresh_task: asyncio.Task | None = None
        self._receive_task: asyncio.Task | None = None
        self._stopped = False
        self._lifecycle_lock = asyncio.Lock()
        self._start_task: asyncio.Task[None] | None = None
        self._stop_task: asyncio.Task[None] | None = None
        self.request_handler: TrunkRequestHandler | None = None
        self.inbound_endpoint: Any | None = None
        self._endpoint_manager: Any | None = None
        self._trusted_udp_hosts: frozenset[str] = frozenset()
        self.target_resolver = target_resolver or SipServerResolver()
        self.tls_context = tls_context
        self._registrar_candidate: SipServerTarget | None = None
        self._registrar_candidates: tuple[SipServerTarget, ...] = ()
        self._registrar_candidate_index = -1
        instance_key = f"voip-stack:trunk:{self.trunk_id}" if self.trunk_id else f"{local_ip}:{self.domain}:{config.username}"
        self._instance_id = f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, instance_key)}"
        self.digest_budget: DigestBudget | None = None
        self.public_gruu = ""
        self.temporary_gruu = ""
        self._flow_timer = 0.0
        self._keepalive_task: asyncio.Task[None] | None = None
        self._keepalive_call_id = f"keepalive-{self.call_id}"
        self._keepalive_cseq = 0
        self._keepalive_responses: asyncio.Queue[sip.SipMessage] = asyncio.Queue(maxsize=4)
        self._untrusted_sources: set[str] = set()
        self._outbound_dialogs: dict[str, _UdpDialogFlow] = {}

    def stage_registration_socket(self, current: SipTrunkClient) -> None:
        """A reconfiguration may share only its own previous registration socket."""
        if (self.config.fixed_sip_port and self.config.fixed_sip_port == current.config.fixed_sip_port
                and self.trunk_id and self.trunk_id == current.trunk_id
                and isinstance(current.protocol, _RegistrationSocket)):
            self._previous_udp = current.protocol

    def activate_registration_socket(self) -> None:
        """Move inbound requests to the newly committed registration."""
        if isinstance(self.protocol, _RegistrationSocket):
            self.protocol.queue = self.queue
        self._previous_udp = None

    def open_outbound_dialog(self, call_id: str) -> tuple[Callable[[bytes], bool], asyncio.Queue[tuple[bytes, tuple[str, int]]]] | None:
        """Attach an outbound dialog to the registered UDP flow."""
        if self.transport_name != "UDP" or not self.registered or self.transport is None or not call_id or call_id in self._outbound_dialogs:
            return None
        responses: asyncio.Queue[tuple[bytes, tuple[str, int]]] = asyncio.Queue(maxsize=64)
        self._outbound_dialogs[call_id] = _UdpDialogFlow(self.transport, self.active_registrar_target, responses, set())

        def send(raw: bytes) -> bool:
            return self.send_outbound_dialog_to(call_id, raw, self.active_registrar_target)
        return send, responses

    def outbound_dialog_contact(self, call_id: str) -> str:
        """A re-INVITE may advertise a new mapping only on its original registration flow."""
        flow = self._outbound_dialogs.get(call_id)
        if (flow is None or self.transport is not flow.transport or self.active_registrar_target != flow.registrar
                or self.public_signaling_address is None):
            return ""
        return self.public_gruu or self.contact_uri

    def send_outbound_dialog_to(self, call_id: str, raw: bytes, target: tuple[str, int]) -> bool:
        """Send on a live dialog lease, independent of REGISTER refresh state."""
        flow = self._outbound_dialogs.get(call_id)
        if (flow is None or self._stopped or self.transport is not flow.transport
                or flow.transport.is_closing()):
            return False
        flow.next_hops.add((self._normalize_ip(target[0]), int(target[1])))
        send_sip_datagram(flow.transport, raw, target)
        return True

    def bind_outbound_usage(self, call_id: str, usage_id: str) -> Callable[[], None]:
        """Attach a subscription dialog without opening another transport reader."""
        return bind_flow_usage(self._outbound_dialogs, call_id, usage_id)

    def close_outbound_dialog(self, call_id: str) -> None:
        """Release one outbound dialog without closing the trunk flow."""
        self._outbound_dialogs.pop(call_id, None)

    def _ensure_receive_task(self) -> None:
        if not self._stopped and (
            self._receive_task is None or self._receive_task.done()
        ):
            self._receive_task = create_deferred_task(
                self._receive_loop(),
                name=f"voip-sip-trunk-receive-{self.call_id}",
            )

    @property
    def registrar_target(self) -> tuple[str, int]:
        """Return the configured next hop; port zero leaves discovery to DNS."""
        proxy = str(self.config.outbound_proxy or "").strip()
        if not proxy:
            return self.config.server.strip("[]"), int(self.config.port)
        try:
            uri = sip.parse_sip_uri(
                proxy
                if proxy.lower().startswith(("sip:", "sips:"))
                else f"sip:{proxy}"
            )
            return uri.host, int(uri.port or self.config.port)
        except (TypeError, ValueError, sip.SipError):
            return proxy, int(self.config.port)

    @property
    def active_registrar_target(self) -> tuple[str, int]:
        candidate = self._registrar_candidate
        if candidate is None or not candidate.addresses:
            return self.registrar_target
        return candidate.addresses[0], candidate.port

    def _can_use_registrar_address(self, address: str) -> bool:
        ipv6 = ":" in address
        if self.transport is not None and self._dialogs_active():
            # A DNS refresh or retry must not retire an established call's socket.
            return ipv6 == (self.transport.get_extra_info("socket").family == socket.AF_INET6)
        return bool(self.local_ipv6) if ipv6 else ":" not in self.local_ip

    async def _resolve_registrar(self) -> SipServerTarget:
        host, port = self.registrar_target
        uri = sip.SipUri("", host, port or None)
        resolved = await self.target_resolver.resolve(
            uri,
            transport=self.transport_name,
        )
        candidates = tuple(
            replace(candidate, addresses=(address,))
            for candidate in resolved
            for address in candidate.addresses
            if self._can_use_registrar_address(address)
        )
        if not candidates:
            raise OSError(f"SIP registrar {host!r} has no reachable address")
        if self.registered and (active := self._registrar_candidate) is not None:
            # Equal SRV priorities resolve in random order. A refresh keeps the
            # server that owns the registration while DNS still offers it. The
            # addresses of one host keep following DNS.
            candidates = tuple(sorted(
                candidates, key=lambda item: (item.host, item.port) != (active.host, active.port),
            ))
        self._registrar_candidates = candidates
        self._registrar_candidate_index = 0
        self._registrar_candidate = candidates[0]
        return self._registrar_candidate

    async def _next_registrar_candidate(self) -> SipServerTarget | None:
        """Select the next pre-registration server without cycling silently."""
        if not self._registrar_candidates:
            return await self._resolve_registrar()
        for index in range(self._registrar_candidate_index + 1, len(self._registrar_candidates)):
            candidate = self._registrar_candidates[index]
            if self._can_use_registrar_address(candidate.addresses[0]):
                self._registrar_candidate_index = index
                self._registrar_candidate = candidate
                return candidate
        return None

    @property
    def registrar_host(self) -> str:
        return self.registrar_target[0]

    @property
    def domain(self) -> str:
        return self.config.domain or self.config.server

    @property
    def signaling_ip(self) -> str:
        """Advertise the family of the current registrar, including DNS failover."""
        return self.local_ipv6 if ":" in self.active_registrar_target[0] else self.local_ip

    @property
    def contact_uri(self) -> str:
        return self._contact_uri(self.public_signaling_address)

    def _contact_uri(self, mapping: tuple[str, int] | None) -> str:
        params = (("transport", self.transport_name.lower()),)
        if self.contact_line:
            params += (("line", self.contact_line),)
        host, port = mapping or (self.signaling_ip, self.local_sip_port)
        return str(sip.SipUri(self.config.username, host, port, params=params))

    @property
    def public_signaling_address(self) -> tuple[str, int] | None:
        """Only this line's live UDP registration can advertise a public Contact."""
        binding = self._udp_binding
        if (binding is not None and self.registered and not self._stopped and self.expires_at > time.time()
                and self.transport is binding.transport and not self.transport.is_closing()
                and self.active_registrar_target == binding.registrar):
            return binding.mapping
        return None

    def _discover_udp_contact(self) -> bool:
        if self.transport_name != "UDP" or not self.config.register or self.config.media_nat_mode == "direct":
            return False
        host = self.active_registrar_target[0]
        try:
            peer = ipaddress.IPv4Address(host)
        except ValueError:
            return False
        return peer.is_global and not peer.is_multicast and str(peer) in self._trusted_udp_hosts

    def _matches_registration_flow(self, msg: sip.SipMessage) -> bool:
        """A response with another sent-by or ambiguous Via cannot complete this REGISTER."""
        via = sip.parse_via(msg.header("Via"))
        keys = [name for name, _ in via.params]
        return (via.transport == "UDP" and via.port == self._udp_local_port
                and sip.sip_hosts_equal(via.host, self.signaling_ip)
                and sip.extract_tag(msg.header("From")) == self.local_tag
                and keys.count("branch") == 1 and keys.count("received") <= 1 and keys.count("rport") <= 1)

    def _observed_contact(self, msg: sip.SipMessage) -> tuple[str, int] | None:
        """RFC 3581 reports one UDP flow, never a generic media or host address."""
        if not self._discover_udp_contact():
            return None
        via = sip.parse_via(msg.header("Via"))
        if not via.rport:
            return None
        try:
            host = ipaddress.IPv4Address(via.received)
        except ValueError:
            return None
        if (not host.is_global or host.is_multicast
                or (str(host), via.rport) == (self.signaling_ip, self._udp_local_port)):
            return None
        return str(host), via.rport

    @property
    def address_uri(self) -> str:
        return str(sip.SipUri(self.config.username, self.domain))

    @property
    def registration_uri(self) -> str:
        """Return the registrar location service URI required by RFC 3261."""

        return str(sip.SipUri("", self.domain))

    async def start(self, *, retry_busy_port: bool = False) -> None:
        async with self._lifecycle_lock:
            if self._stopped:
                raise RuntimeError("SIP trunk has already been stopped")
            if self._start_task is None:
                self._start_task = create_deferred_task(
                    self._start(retry_busy_port=retry_busy_port),
                    name=f"voip-sip-trunk-start-{self.call_id}",
                )
            task = self._start_task
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await async_wait_for_cleanup(task)
            await self.stop()
            raise

    @property
    def inbound_source_ready(self) -> bool:
        """Identify a configured source independently of outbound OPTIONS health."""
        if not self.config.enabled or self._stopped or self.config.inbound_account:
            return False
        return self.registered if self.config.register else bool(self._trusted_networks)

    @property
    def ready(self) -> bool:
        """Static peers use the existing listener and per-call SIP transports."""
        return not self._stopped and (
            self.registered if self.config.register else (
                bool(self.config.inbound_account or self._trusted_networks)
                and (not self.config.options_interval or self._static_qualified))
        )

    async def wait_for_registration(self, *, timeout: float = 15.0) -> bool:
        """Wait for the existing registration owner, without sending another REGISTER."""
        if self.ready or (not self.config.register and not self.config.options_interval):
            return self.ready
        await asyncio.wait_for(self._registration_attempted.wait(), timeout)
        return self.ready

    def notify_state_change(self) -> None:
        if self.on_state_change is not None:
            try:
                self.on_state_change()
            except Exception:
                _LOGGER.debug("SIP trunk state observer failed", exc_info=True)

    async def _start(self, *, retry_busy_port: bool) -> None:
        if not self.config.register:
            self.last_sip_event = "STATIC"
            self.status_reason = (
                "Registration disabled; incoming SIP account authentication active"
                if self.config.inbound_account else "Registration disabled; inbound IP allowlist active"
            )
            if self.config.options_interval:
                self.status_reason = "Waiting for OPTIONS qualification"
                self._ensure_keepalive_task()
            self.notify_state_change()
            return
        try:
            if self.transport_name in {"TCP", "TLS"}:
                await self._connect_tcp()
            else:
                await self._connect_udp()
            if self._stopped:
                return
            self._ensure_receive_task()
        except LocalSipPortError as err:
            if not retry_busy_port:
                raise
            # A saved port can be temporarily held by another service at boot.
            # Keep the existing retry owner, without borrowing another port.
            self.status_reason = str(err)
            self._registration_attempted.set()
            self.notify_state_change()
            self._ensure_refresh_task()
            _LOGGER.warning("SIP trunk UDP port %s unavailable, retrying on the same port", self.config.fixed_sip_port)
            return
        except Exception as err:
            if self._stopped:
                return
            self.registered = False
            self.status_code = 0
            self.status_reason = str(err)
            _LOGGER.warning(
                "SIP trunk transport startup failed server=%s transport=%s error=%s; background retry will continue",
                self.config.server,
                self.transport_name,
                err,
            )
        if not self._stopped:
            self._ensure_refresh_task()
            # Registration follows the RFC non-INVITE transaction deadline,
            # but Home Assistant setup must not wait up to Timer F for an
            # unreachable PBX. Wake the owned background lifecycle instead.
            self._refresh_wakeup.set()

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            self._stopped = True
            if self._stop_task is None:
                self._stop_task = create_deferred_task(
                    self._stop(),
                    name=f"voip-sip-trunk-stop-{self.call_id}",
                )
            task = self._stop_task
        await async_wait_for_cleanup(task)

    async def _stop(self) -> None:
        self._stopped = True
        self.notify_state_change()
        self._outbound_dialogs.clear()
        self._refresh_wakeup.set()
        start_task = self._start_task
        if start_task is not None and start_task is not asyncio.current_task() and not start_task.done():
            start_task.cancel()
            await asyncio.gather(start_task, return_exceptions=True)
        if self._refresh_task is not None:
            self._refresh_task.cancel()
            try:
                await self._refresh_task
            except asyncio.CancelledError:
                pass
            self._refresh_task = None
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            await asyncio.gather(self._keepalive_task, return_exceptions=True)
            self._keepalive_task = None
        if self.registered or self._udp_binding is not None:
            try:
                await self.register(expires=0, timeout=1.5)
            except Exception:
                _LOGGER.debug("Ignoring SIP trunk unregister failure", exc_info=True)
        if self._receive_task is not None:
            self._receive_task.cancel()
            try:
                await self._receive_task
            except asyncio.CancelledError:
                pass
            self._receive_task = None
        await self._cancel_request_tasks()
        await self._close_inbound_transactions("local_hangup")
        if (
            self._endpoint_manager is not None
            and self.inbound_endpoint is not None
        ):
            detach = getattr(
                self._endpoint_manager, "detach_dialog_endpoint", None
            )
            if callable(detach):
                detach(self.inbound_endpoint)
        self._endpoint_manager = None
        self.request_handler = None
        self.inbound_endpoint = None
        if self.transport is not None:
            self._close_udp_transport()
        if self._tcp_writer is not None:
            await self._tcp_writer.close()
            self._tcp_writer = None
        if self.writer is not None:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except Exception:
                pass
            self.writer = None
            self.reader = None
        self._reader_ready.clear()
        self._udp_binding = None
        self.registered = False
        self.expires_at = 0.0
        self.public_gruu = self.temporary_gruu = ""

    def _ensure_refresh_task(self) -> None:
        if not self._stopped and (
            self._refresh_task is None or self._refresh_task.done()
        ):
            self._refresh_task = create_deferred_task(
                self._refresh_loop(),
                name=f"voip-sip-trunk-refresh-{self.call_id}",
            )

    def _ensure_keepalive_task(self) -> None:
        if (
            not self._stopped
            and (self._flow_timer > 0 or (not self.config.register and self.config.options_interval > 0))
            and (self._keepalive_task is None or self._keepalive_task.done())
        ):
            self._keepalive_task = create_deferred_task(
                self._keepalive_loop(),
                name=f"voip-sip-trunk-keepalive-{self.call_id}",
            )

    async def _keepalive_loop(self) -> None:
        if not self.config.register:
            await self._static_qualification_loop()
            return
        while not self._stopped and self._flow_timer > 0:
            interval = _UDP_KEEPALIVE_INTERVAL if self.transport_name == "UDP" else max(2.5, self._flow_timer / 2.0)
            await asyncio.sleep(interval)
            if self._stopped or not self.registered:
                continue
            if self.transport_name == "UDP":
                try:
                    await self._send_udp_keepalive()
                except (OSError, ConnectionError, asyncio.TimeoutError):
                    _LOGGER.debug("SIP trunk UDP keepalive did not complete server=%s", self.config.server)
                continue
            tx = self._tcp_writer
            if tx is not None and not await tx.send(b"\r\n\r\n"):
                return

    async def _static_qualification_loop(self) -> None:
        """Qualify only this selected static peer, using the existing OPTIONS owner."""
        while not self._stopped and self.config.options_interval > 0:
            started = asyncio.get_running_loop().time()
            self.last_sip_event = "OPTIONS"
            try:
                if self.transport_name == "TCP":
                    await self._connect_tcp()
                else:
                    await self._connect_udp()
                self._ensure_receive_task()
                response = await self._send_options()
                self.status_code = response.status_code if response is not None else 408
                self.status_reason = response.reason if response is not None else "OPTIONS timed out"
                self._static_qualified = 200 <= self.status_code < 300
            except (OSError, ConnectionError, asyncio.TimeoutError) as err:
                self._static_qualified = False
                self.status_code = 0
                self.status_reason = str(err)
            self._registration_attempted.set()
            self.notify_state_change()
            elapsed = asyncio.get_running_loop().time() - started
            await asyncio.sleep(max(0, self.config.options_interval - elapsed))

    async def _send_udp_keepalive(self) -> None:
        """Maintain a NAT binding with the shared OPTIONS transaction sender."""
        await self._send_options()

    async def _send_options(self) -> sip.SipMessage | None:
        """Send one transport-aware OPTIONS without changing dialog ownership."""
        self._keepalive_cseq += 1
        ids = sip.SipDialogIds(
            call_id=self._keepalive_call_id, local_tag=self.local_tag,
            cseq=self._keepalive_cseq, branch=sip.make_branch(),
        )
        headers = sip.dialog_headers(
            request_uri=self.registration_uri, local_uri=self.address_uri,
            remote_uri=self.registration_uri, dialog=ids, method="OPTIONS",
            contact_uri=self.contact_uri, transport=self.transport_name,
            via_sent_by=(self.signaling_ip, self._udp_local_port)
            if self.transport_name == "UDP" else None,
        )
        raw = sip.build_request("OPTIONS", self.registration_uri, headers, b"")

        async def read(timeout):
            deadline = asyncio.get_running_loop().time() + timeout
            while remaining := max(0.0, deadline - asyncio.get_running_loop().time()):
                response = await asyncio.wait_for(self._keepalive_responses.get(), remaining)
                if (response.status_code or 0) >= 200 and transaction_key(response) == ("OPTIONS", ids.cseq, ids.branch):
                    return response
            return None

        async def send():
            await self._send_raw(raw)

        await send()
        transaction = SipClientTransaction(transport=self.transport_name, timeout=SIP_TIMER_F, t1=SIP_T1, t2=SIP_T2)
        return await transaction.receive(read, send)

    async def _refresh_loop(self) -> None:
        retry_delay = _REGISTER_RETRY_INITIAL
        loop = asyncio.get_running_loop()
        next_reconnect = 0.0
        while not self._stopped:
            if self.registered and self.expires_at > 0:
                delay = _registration_refresh_delay(
                    max(self.config.expires, self._minimum_registration_expires),
                    self.expires_at,
                    time.time(),
                )
            else:
                delay = retry_delay
            try:
                await asyncio.wait_for(
                    self._refresh_wakeup.wait(),
                    timeout=delay,
                )
            except asyncio.TimeoutError:
                pass
            self._refresh_wakeup.clear()
            if self._stopped:
                return
            self._refreshing = True
            try:
                if self.transport_name in {"TCP", "TLS"} and (self.writer is None or self.writer.is_closing()):
                    # The first loss wakes us immediately. A peer closing
                    # after each 200 must not cause a tight DNS/REGISTER loop.
                    if (remaining := next_reconnect - loop.time()) > 0:
                        await asyncio.sleep(remaining)
                    next_reconnect = loop.time() + _REGISTER_RETRY_INITIAL
                    await self._connect_tcp()
                elif self.transport_name not in {"TCP", "TLS"}:
                    await self._connect_udp()
                self._ensure_receive_task()
                result = await self.register()
                if self.registered and self.transport_name in {"TCP", "TLS"} and self.writer is None:
                    raise ConnectionError("SIP trunk connection closed during registration")
            except asyncio.CancelledError:
                raise
            except Exception as err:
                self.registered = False
                self.status_code = 0
                self.status_reason = str(err)
                _LOGGER.warning(
                    "SIP trunk refresh failed server=%s transport=%s error=%s; retrying in %.0fs",
                    self.config.server,
                    self.transport_name,
                    err,
                    retry_delay,
                )
                continue
            finally:
                self._refreshing = False
                self._registration_attempted.set()
                self.notify_state_change()
            if result == "registered":
                retry_delay = _REGISTER_RETRY_INITIAL
            else:
                retry_delay = min(_REGISTER_RETRY_MAX, retry_delay * 2.0)

    async def _connect_tcp(self, *, candidate: SipServerTarget | None = None) -> None:
        async with self._tcp_connect_lock:
            if self.writer is not None and not self.writer.is_closing():
                return
            self._reader_ready.clear()
            if self._tcp_writer is not None:
                await self._tcp_writer.close()
                self._tcp_writer = None
            if self.writer is not None:
                self.writer.close()
                with contextlib.suppress(Exception):
                    await self.writer.wait_closed()
                self.writer = None
                self.reader = None
            while not self.responses.empty():
                with contextlib.suppress(asyncio.QueueEmpty):
                    self.responses.get_nowait()
            # Only failover within one REGISTER continues an existing list.
            # A new connection attempt must rediscover even a fixed-port host.
            # The known server can answer while DNS is down or incomplete.
            known = self._registrar_candidate if candidate is None else None
            if candidate is None:
                try:
                    candidate = await self._resolve_registrar()
                except OSError:
                    if known is None:
                        raise
                    candidate, known = known, None
            while True:
                host, port = candidate.addresses[0], candidate.port
                try:
                    tls = self.transport_name == "TLS"
                    tls_context = None
                    if tls:
                        if self.tls_context is None:
                            self.tls_context = await default_tls_context()
                        tls_context = self.tls_context
                    reader, writer = await asyncio.wait_for(
                        (
                            asyncio.open_connection(
                                host,
                                port,
                                ssl=tls_context,
                                server_hostname=self.registrar_host,
                                ssl_shutdown_timeout=2.0,
                            )
                            if tls
                            else asyncio.open_connection(host, port)
                        ),
                        timeout=2.0,
                    )
                    break
                except (ConnectionError, OSError, TimeoutError):
                    candidate = await self._next_registrar_candidate()
                    if candidate is None:
                        if known is None:
                            raise
                        candidate = self._registrar_candidate = known
                        known = None
            if self._stopped:
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
                raise RuntimeError("SIP trunk stopped while connecting")
            self.reader = reader
            self.writer = writer
            self._tcp_writer = SipTcpWriter(self.writer, label=f"trunk {host}:{port}")
            self._reader_ready.set()

    async def _connect_udp(self, *, refresh: bool = True) -> None:
        """Refresh UDP proxy trust and create the local socket when needed."""

        if refresh:
            await self._refresh_udp_trusted_hosts()
        candidate = self._registrar_candidate
        assert candidate is not None
        family = socket.AF_INET6 if ":" in candidate.addresses[0] else socket.AF_INET
        if self.transport is not None:
            if self.transport.get_extra_info("socket").family == family:
                return
            self._close_udp_transport()
        previous = self._previous_udp
        if previous is not None and previous.transport is not None and not previous.transport.is_closing():
            if previous.transport.get_extra_info("socket").family != family:
                raise LocalSipPortError("in_use")
            previous.stage(self)
            self.protocol = previous
            self.transport = previous.transport
            self._udp_local_port = self.config.fixed_sip_port
            return
        protocol = _RegistrationSocket(self) if self.config.fixed_sip_port else SipDatagramQueueProtocol(self.queue)
        try:
            transport = await protocol.bind(family, allow_fragmentation=True, local_port=self.config.fixed_sip_port)
        except OSError as err:
            if self.config.fixed_sip_port and err.errno in {errno.EADDRINUSE, errno.EACCES}:
                raise LocalSipPortError("in_use") from err
            raise
        if self._stopped:
            transport.close()
            raise RuntimeError("SIP trunk stopped while opening UDP transport")
        self.protocol = protocol
        self.transport = transport
        sockname = transport.get_extra_info("sockname")
        if not isinstance(sockname, tuple) or len(sockname) < 2 or int(sockname[1]) <= 0:
            self._close_udp_transport()
            raise ConnectionError("SIP trunk UDP socket has no usable local port")
        self._udp_local_port = int(sockname[1])
        _LOGGER.debug(
            "SIP trunk UDP socket bound %s:%s remote=%s:%s",
            self.signaling_ip,
            self._udp_local_port,
            candidate.addresses[0],
            candidate.port,
        )

    def _close_udp_transport(self) -> None:
        transport = self.transport
        protocol = self.protocol
        self.transport = None
        self.protocol = None
        self._udp_local_port = None
        if isinstance(protocol, _RegistrationSocket):
            protocol.release(self)
        elif transport is not None:
            transport.close()

    def _dialogs_active(self) -> bool:
        endpoint = self.inbound_endpoint
        return bool(self._outbound_dialogs or (endpoint is not None and (
            endpoint.pending_invites or endpoint.active_dialogs)))

    def _reset_udp_transport_after_timeout(self) -> None:
        """Retire an unowned registration flow, never a live dialog's socket."""

        # Silence from the registrar fails this REGISTER, not the UDP socket.
        # Its existing dialog leases still need BYE and target refresh traffic.
        if not self._dialogs_active():
            self._close_udp_transport()
        while not self.responses.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.responses.get_nowait()

    async def _failover_registrar(self) -> bool:
        """Move one unconfirmed REGISTER transaction to its next server."""
        candidate = await self._next_registrar_candidate()
        if self.transport_name in {"TCP", "TLS"}:
            # A failed registrar can keep its socket open after a 503 or
            # timeout. Retire that flow, but never the only one of a live call.
            if self.reader is not None and (candidate is not None or not self._dialogs_active()):
                await self._detach_tcp_flow(self.reader)
            if candidate is None:
                return False
            await self._connect_tcp(candidate=candidate)
            return True
        if candidate is None:
            return False
        while not self.responses.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.responses.get_nowait()
        await self._connect_udp(refresh=False)
        return True

    async def _refresh_udp_trusted_hosts(self) -> None:
        """Resolve the configured UDP proxy to a fail-closed source allowlist."""

        if self.transport_name in {"TCP", "TLS"}:
            return
        try:
            await self._resolve_registrar()
            resolved = {
                normalized
                for item in self._registrar_candidates
                for address in item.addresses
                if (normalized := self._normalize_ip(address))
            }
            server_target = (self.config.server.strip("[]"), int(self.config.port))
            if server_target != self.registrar_target:
                try:
                    server_candidates = await self.target_resolver.resolve(
                        sip.SipUri("", server_target[0], server_target[1] or None),
                        transport="UDP",
                    )
                except OSError:
                    # The server may be a logical SIP domain with no address
                    # records.  When an outbound proxy is configured, only
                    # that next hop must resolve; a logical domain must not
                    # invalidate the proxy's source allowlist.
                    server_candidates = ()
                resolved.update(
                    normalized
                    for item in server_candidates
                    for address in item.addresses
                    if (normalized := self._normalize_ip(address))
                )
            resolved = frozenset(resolved)
        except OSError:
            if self._trusted_udp_hosts:
                _LOGGER.warning(
                    "SIP trunk UDP proxy DNS refresh failed for %s; retaining prior source allowlist",
                    self.registrar_host,
                )
                return
            raise
        if not resolved:
            raise OSError(f"SIP trunk UDP proxy {self.registrar_host!r} has no address")
        self._trusted_udp_hosts = resolved

    @staticmethod
    def _normalize_ip(value: str) -> str:
        candidate = str(value or "").strip().strip("[]").split("%", 1)[0]
        try:
            return ipaddress.ip_address(candidate).compressed
        except ValueError:
            return ""

    def _udp_source_is_trusted(self, addr: tuple[str, int]) -> bool:
        source = self._normalize_ip(addr[0])
        return bool(source and self._trusted_udp_hosts) and source in self._trusted_udp_hosts

    def accepts_inbound_source(
        self,
        source_host: str,
        source_port: int,
        signaling_transport: str,
    ) -> bool:
        """Identify an inbound request using the trunk source policy."""

        del source_port
        if self.config.inbound_account:
            return False  # The registrar's Digest owner admits this peer.
        if not self.config.register:
            source = self._normalize_ip(source_host)
            return bool(
                self.inbound_source_ready
                and str(signaling_transport or "").upper() == self.transport_name
                and source
                and any(ipaddress.ip_address(source) in network for network in self._trusted_networks)
            )
        return bool(
            self.inbound_source_ready
            and self.transport_name == "UDP"
            and str(signaling_transport or "").upper() == "UDP"
            and self._udp_source_is_trusted((source_host, 0))
        )

    async def _send_raw(self, raw: bytes) -> None:
        if self.transport_name in {"TCP", "TLS"}:
            await self._connect_tcp()
            if self._tcp_writer is None:
                raise ConnectionError("SIP trunk TCP writer is not available")
            if not await self._tcp_writer.send(raw):
                raise ConnectionError("SIP trunk TCP connection is not writable")
            return
        if self.transport is None:
            raise ConnectionError("SIP trunk UDP transport is not available")
        send_sip_datagram(self.transport, raw, self.active_registrar_target)

    async def _read_response(
        self,
        timeout: float,
        *,
        expected_cseq: int,
        expected_branch: str = "",
    ) -> sip.SipMessage | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, float(timeout))
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError
            message = await asyncio.wait_for(self.responses.get(), timeout=remaining)
            key = transaction_key(message)
            matches = bool(
                key is not None
                and message.header("Call-ID") == self.call_id
                and key[:2] == ("REGISTER", expected_cseq)
                and (not expected_branch or key[2] == expected_branch)
                and (message.status_code or 0) >= 200
            )
            if matches and (not self._discover_udp_contact() or self._matches_registration_flow(message)):
                return message
            cseq = message.header("CSeq").split()
            _LOGGER.debug(
                "Ignoring stale/non-REGISTER SIP trunk response "
                "status=%s cseq=%s method=%s call_id_match=%s branch_match=%s",
                message.status_code or 0,
                cseq[0] if cseq else "",
                cseq[1].upper() if len(cseq) == 2 else "",
                message.header("Call-ID") == self.call_id,
                bool(
                    key is not None
                    and (not expected_branch or key[2] == expected_branch)
                ),
            )

    def set_request_handler(self, handler: TrunkRequestHandler | None) -> None:
        self.request_handler = handler

    def attach_endpoint_manager(self, manager: Any) -> None:
        """Route inbound trunk SIP requests through the HA SIP endpoint policy."""
        from .sip_listener import SipUdpEndpoint

        enable_video = bool(getattr(manager, "enable_video", False))
        media_update_handler = getattr(manager, "on_media_update", None)
        if enable_video and not callable(media_update_handler):
            raise ValueError(
                "video-enabled trunk endpoints require an explicit media-update handler"
            )
        _LOGGER.debug(
            "SIP trunk inbound media policy video=%s transcode=%s browser_send=%s",
            enable_video,
            bool(getattr(manager, "enable_video_transcoding", False)),
            bool(getattr(manager, "prefer_browser_video_send", False)),
        )

        if (
            self._endpoint_manager is not None
            and self.inbound_endpoint is not None
        ):
            detach = getattr(
                self._endpoint_manager, "detach_dialog_endpoint", None
            )
            if callable(detach):
                detach(self.inbound_endpoint)
        from ...core.codec_policy import CodecPolicy
        endpoint = SipUdpEndpoint(
            trunk_owner=self,
            local_ip=manager.local_ip,
            ipv6_host=getattr(manager, "ipv6_host", ""),
            local_sip_port=self.config.fixed_sip_port or manager.port,
            local_rtp_port=manager.local_rtp_port,
            supported_formats=manager.supported_formats,
            supported_send_formats=manager.supported_send_formats,
            supported_recv_formats=manager.supported_recv_formats,
            on_invite=manager.on_invite,
            invite_identity_resolver=getattr(manager, "invite_identity_resolver", None),
            invite_authorizer=getattr(manager, "invite_authorizer", None),
            codec_policy_resolver=lambda _initial: CodecPolicy(self.config.audio_codecs, self.config.video_codecs),
            on_offerless_invite=getattr(manager, "on_offerless_invite", None),
            on_terminated=manager.on_terminated,
            on_register=None if self.config.fixed_sip_port else getattr(manager, "on_register", None),
            on_info=getattr(manager, "on_info", None),
            on_refer=getattr(manager, "on_refer", None),
            on_request=getattr(manager, "on_request", None),
            request_router=getattr(manager, "request_router", None),
            flow_trunk_id=self.trunk_id,
            # Inbound requests received on the persistent trunk connection
            # use this endpoint rather than the UDP/TCP listening servers.
            # Keep its in-dialog media policy identical or an audio call can
            # be established but a later audio->video re-INVITE is rejected
            # with 488 before the endpoint runtime can stage the new media.
            on_media_update=media_update_handler,
            send_override=self.send_response,
            signaling_transport=self.transport_name,
            enable_video=enable_video,
            enable_video_transcoding=bool(
                getattr(manager, "enable_video_transcoding", False)
            ),
            prefer_browser_video_send=bool(
                getattr(manager, "prefer_browser_video_send", False)
            ),
            trusted_trunk=True,
            trusted_trunk_id=self.trunk_id,
        )
        attach = getattr(manager, "attach_dialog_endpoint", None)
        if callable(attach):
            attach(endpoint)
        self._endpoint_manager = manager
        self.inbound_endpoint = endpoint
        self.set_request_handler(endpoint._handle_datagram)

    def send_response(self, raw: bytes, addr: tuple[str, int]) -> bool:
        try:
            if self.transport_name in {"TCP", "TLS"}:
                if self._tcp_writer is not None:
                    return self._tcp_writer.send_nowait(raw)
                return False
            if self.transport is not None:
                send_sip_datagram(self.transport, raw, addr)
                return True
        except (ConnectionError, OSError, RuntimeError) as err:
            _LOGGER.debug("SIP trunk response send failed for %s:%s: %s", addr[0], addr[1], err)
        return False

    async def _close_inbound_transactions(self, reason: str) -> None:
        endpoint = self.inbound_endpoint
        if endpoint is None:
            return
        call_ids = set(endpoint.pending_invites) | set(endpoint.active_dialogs)
        endpoint.pending_invites.clear()
        endpoint.completed_invites.clear()
        endpoint.active_dialogs.clear()
        endpoint.completed_byes.clear()
        if endpoint.on_terminated is not None:
            for call_id in call_ids:
                with contextlib.suppress(Exception):
                    await endpoint.on_terminated(call_id, reason)

    async def _close_early_inbound_transactions(self, reason: str) -> None:
        """End only unconfirmed inbound calls after a trunk flow loss.

        Confirmed dialogs are identified by Call-ID and tags. They do not
        belong to the TCP connection that happened to carry their initial
        INVITE and must remain available on a replacement flow.
        """

        endpoint = self.inbound_endpoint
        if endpoint is None:
            return
        call_ids = set(endpoint.pending_invites)
        endpoint.pending_invites.clear()
        if endpoint.on_terminated is not None:
            for call_id in call_ids:
                with contextlib.suppress(Exception):
                    await endpoint.on_terminated(call_id, reason)

    async def _detach_tcp_flow(
        self,
        reader: asyncio.StreamReader,
        *,
        reason: str | None = None,
    ) -> None:
        """Detach one failed TCP flow without destroying confirmed dialogs."""

        if reader is not self.reader:
            return
        self.registered = False
        self._static_qualified = False
        # A peer can close immediately after a 503. The REGISTER already in
        # progress owns failover and backoff, even if cleanup outlasts it.
        wake_refresh = reason is not None and not self._refreshing
        if reason is not None:
            self.status_code = 0
            self.status_reason = reason
            self.notify_state_change()
        self._reader_ready.clear()
        writer = self.writer
        tx = self._tcp_writer
        self.reader = None
        self.writer = None
        self._tcp_writer = None
        try:
            if tx is not None:
                await tx.close()
        finally:
            # Stop can cancel this task after it has taken the only writer.
            if writer is not None and not writer.is_closing():
                writer.close()
                with contextlib.suppress(Exception):
                    await writer.wait_closed()
        await self._cancel_request_tasks()
        await self._close_early_inbound_transactions("transport_closed")
        if wake_refresh and not self._stopped:
            self._refresh_wakeup.set()

    async def _cancel_request_tasks(self) -> None:
        current = asyncio.current_task()
        tasks = tuple(task for task in self._request_tasks if task is not current)
        for task in tasks:
            task.cancel()
        if tasks:
            await async_wait_for_cleanup(asyncio.gather(*tasks, return_exceptions=True))

    def _remote_addr(self) -> tuple[str, int]:
        if self.writer is not None:
            peer = self.writer.get_extra_info("peername")
            if peer:
                return (str(peer[0]), int(peer[1]))
        return self.active_registrar_target

    async def _handle_request(self, raw: bytes, addr: tuple[str, int], method: str) -> None:
        try:
            if self.config.fixed_sip_port and (self._stopped or self.protocol is None
                                          or self.protocol.queue is not self.queue):
                return
            handler = self.request_handler
            if handler is None:
                return
            await handler(raw, addr)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.exception(
                "SIP trunk inbound request failed method=%s from=%s:%s error=%s",
                method,
                addr[0],
                addr[1],
                err,
            )

    def _submit_request(self, raw: bytes, addr: tuple[str, int], method: str) -> bool:
        is_invite = method == "INVITE"
        is_control = method in {"ACK", "BYE", "CANCEL"}
        if (
            len(self._request_tasks) >= _MAX_TRUNK_REQUEST_TASKS
            or (not is_control and len(self._request_tasks) >= _MAX_TRUNK_INVITE_TASKS)
            or (is_invite and len(self._invite_tasks) >= _MAX_TRUNK_INVITE_TASKS)
        ):
            _LOGGER.warning("SIP trunk inbound handler saturated; dropping %s", method)
            return False
        task = create_deferred_task(self._handle_request(raw, addr, method),
            name=f"voip-sip-trunk-request-{method}")
        self._request_tasks.add(task)
        if is_invite:
            self._invite_tasks.add(task)
        task.add_done_callback(self._request_task_done)
        return True

    def _request_task_done(self, task: asyncio.Task[None]) -> None:
        self._request_tasks.discard(task)
        self._invite_tasks.discard(task)

    async def _receive_loop(self) -> None:
        try:
            while True:
                if self.transport_name in {"TCP", "TLS"}:
                    if self.reader is None:
                        await self._reader_ready.wait()
                        continue
                    active_reader = self.reader
                    try:
                        raw = await _read_sip_stream_message(active_reader, writer=self.writer)
                    except asyncio.CancelledError:
                        raise
                    except Exception as err:
                        if active_reader is not self.reader:
                            continue
                        _LOGGER.warning(
                            "SIP trunk TCP flow lost server=%s error=%s",
                            self.config.server,
                            err,
                        )
                        await self._detach_tcp_flow(
                            active_reader,
                            reason=str(err),
                        )
                        continue
                    if raw is None:
                        if active_reader is not self.reader:
                            continue
                        _LOGGER.warning(
                            "SIP trunk TCP flow closed server=%s; preserving confirmed dialogs",
                            self.config.server,
                        )
                        await self._detach_tcp_flow(
                            active_reader,
                            reason="SIP trunk TCP connection closed",
                        )
                        continue
                    if raw == b"\r\n":
                        continue
                    addr = self._remote_addr()
                else:
                    raw, addr = await self.queue.get()
                try:
                    msg = sip.parse_message(raw)
                except Exception as err:
                    _LOGGER.debug("SIP trunk RX malformed from %s:%s: %s", addr[0], addr[1], err)
                    continue
                dialog_flow = self._outbound_dialogs.get(msg.header("Call-ID"))
                if self.transport_name == "UDP" and not self._udp_source_is_trusted(addr):
                    # A dialog can move to a Contact or Route outside the
                    # registrar hosts. Admission belongs only to that lease;
                    # the client still validates transaction and dialog tags.
                    if (dialog_flow is None or
                            (self._normalize_ip(addr[0]), int(addr[1])) not in dialog_flow.next_hops):
                        # One line per address explains a provider that calls from
                        # an unlisted host. A scanner must not fill the log.
                        new = addr[0] not in self._untrusted_sources and len(self._untrusted_sources) < 64
                        if new:
                            self._untrusted_sources.add(addr[0])
                        _LOGGER.log(logging.WARNING if new else logging.DEBUG,
                                    "SIP trunk dropped UDP packet from untrusted source %s:%s", *addr)
                        continue
                if dialog_flow is not None:
                    if put_drop_oldest(dialog_flow.responses, (raw, addr)):
                        _LOGGER.debug("SIP trunk dialog queue full; dropped oldest message")
                    continue
                if msg.is_response and msg.header("Call-ID") == self._keepalive_call_id:
                    put_drop_oldest(self._keepalive_responses, msg)
                    continue
                if msg.is_response:
                    cseq = msg.header("CSeq").split()
                    is_registration = (
                        msg.header("Call-ID") == self.call_id
                        and len(cseq) == 2
                        and cseq[1].upper() == "REGISTER"
                    )
                    if not is_registration:
                        handler = self.request_handler
                        if handler is not None:
                            await handler(raw, addr)
                        else:
                            _LOGGER.debug("SIP trunk ignored response without an endpoint owner")
                        continue
                    if self._discover_udp_contact() and addr[:2] != self.active_registrar_target:
                        # The broader trust set admits provider requests, but
                        # only the actual next hop can report our UDP mapping.
                        continue
                    if put_drop_oldest(self.responses, msg):
                        _LOGGER.debug("SIP trunk response queue full; dropped oldest response")
                    continue
                _LOGGER.debug("SIP trunk RX %s %s from %s:%s", msg.method, msg.uri, addr[0], addr[1])
                self.last_sip_event = msg.method or "SIP_REQUEST"
                if self.request_handler is None:
                    _LOGGER.warning("SIP trunk inbound request ignored: no SIP endpoint is attached")
                    continue
                self._submit_request(raw, addr, msg.method or "SIP_REQUEST")
        except asyncio.CancelledError:
            raise
        except Exception as err:
            self.registered = False
            self.status_code = 0
            self.status_reason = str(err)
            _LOGGER.warning("SIP trunk receive loop stopped server=%s transport=%s error=%s", self.config.server, self.transport_name, err)
            self.notify_state_change()

    async def register(
        self,
        *,
        expires: int | None = None,
        timeout: float = SIP_TIMER_F,
    ) -> str:
        if not self.config.register:
            return "registration_disabled"
        expires_value = int(self.config.expires if expires is None else expires)
        if expires_value > 0:
            expires_value = max(expires_value, self._minimum_registration_expires)
        auth_values: dict[str, str] = {}
        auth_challenges = DigestChallengeTracker()
        register_challenges: dict[str, tuple[str, int]] = {}
        interval_retried = False
        mapping = self.public_signaling_address
        registrar = self.active_registrar_target
        corrected = False

        def renew_authorizations() -> None:
            for header, (challenge, count) in tuple(register_challenges.items()):
                auth_values[header] = build_digest_authorization(
                    challenge_header=challenge, username=self.config.username,
                    auth_username=self.config.auth_username, password=self.config.password,
                    method="REGISTER", uri=self.registration_uri, nonce_count=count + 1,
                )
                register_challenges[header] = (challenge, count + 1)

        while True:
            if registrar != self.active_registrar_target:
                registrar = self.active_registrar_target
                mapping = None
                corrected = False
            self.cseq += 1
            request_uri = self.registration_uri
            binding = self._udp_binding
            contact = self._contact_uri(mapping)
            if not expires_value and binding is not None:
                contact = binding.uri
            retire = ()
            if binding is not None:
                retire = tuple(uri for uri in (binding.uri, binding.pending) if uri and uri != contact)
                if expires_value > 0 and contact != binding.uri:
                    # The registrar may commit just before a cancellation
                    # loses its reply. Shutdown must withdraw both candidates.
                    self._udp_binding = replace(binding, pending=contact)
            headers = self._register_headers(expires_value, contact=contact, retire=retire, auth_values=auth_values)
            via_values = [value for key, value in headers if key.lower() == "via"]
            expected_branch = sip.parse_via(via_values[0] if via_values else "").branch
            raw = sip.build_request("REGISTER", request_uri, headers, b"")
            await self._send_raw(raw)
            self.last_sip_event = "REGISTER"
            _LOGGER.debug("SIP trunk TX REGISTER %s expires=%s", self.domain, expires_value)
            transaction = SipClientTransaction[
                sip.SipMessage
            ](
                transport=self.transport_name,
                timeout=max(0.0, float(timeout)),
                t1=SIP_T1,
                t2=SIP_T2,
            )
            register_cseq = self.cseq
            register_branch = expected_branch
            register_raw = raw

            async def _read_register_response(
                read_timeout: float,
                cseq: int = register_cseq,
                branch: str = register_branch,
            ) -> sip.SipMessage | None:
                return await self._read_response(
                    read_timeout,
                    expected_cseq=cseq,
                    expected_branch=branch,
                )

            async def _retransmit_register(payload: bytes = register_raw) -> None:
                await self._send_raw(payload)

            try:
                msg = await transaction.receive(
                    _read_register_response,
                    _retransmit_register,
                )
                if msg is None:
                    raise asyncio.TimeoutError
            except asyncio.TimeoutError:
                if await self._failover_registrar():
                    _LOGGER.info(
                        "SIP trunk REGISTER timed out, trying next RFC 3263 target"
                    )
                    continue
                self.registered = False
                self.status_code = 0
                self.status_reason = "timeout"
                _LOGGER.warning(
                    "SIP trunk registration timed out server=%s transport=%s expires=%s",
                    self.config.server,
                    self.transport_name,
                    expires_value,
                )
                if self.transport_name == "UDP":
                    self._reset_udp_transport_after_timeout()
                return "timeout"
            except Exception as err:
                try:
                    failed_over = await self._failover_registrar()
                except Exception:
                    failed_over = False
                if failed_over:
                    _LOGGER.info(
                        "SIP trunk REGISTER transport failed, trying next RFC 3263 target"
                    )
                    continue
                self.registered = False
                self.status_code = 0
                self.status_reason = str(err)
                _LOGGER.warning(
                    "SIP trunk registration transport error server=%s transport=%s error=%s",
                    self.config.server,
                    self.transport_name,
                    err,
                )
                return "transport_unreachable"
            if msg is None or not msg.is_response or msg.status_code is None:
                continue
            self.status_code = int(msg.status_code)
            self.status_reason = msg.reason
            self.last_sip_event = "SIP_RESPONSE"
            _LOGGER.debug("SIP trunk RX %s %s", msg.status_code, msg.reason)
            if msg.status_code in {401, 407}:
                try:
                    auth_header, challenge, auth_value = auth_challenges.authorize(
                        msg,
                        username=self.config.username,
                        auth_username=self.config.auth_username,
                        password=self.config.password,
                        method="REGISTER",
                        uri=request_uri,
                    )
                except ValueError as err:
                    self.registered = False
                    self.status_reason = str(err)
                    _LOGGER.warning("SIP trunk digest challenge rejected: %s", err)
                    return sip.sip_failure_reason(msg.status_code)
                auth_values[auth_header] = auth_value
                register_challenges[auth_header] = (challenge, 1)
                if expires_value > 0:
                    # A challenge has installed no binding. Use the observed
                    # address in the authenticated request on this same flow.
                    mapping = self._observed_contact(msg) or mapping
                continue
            if msg.status_code == 423 and expires_value > 0 and not interval_retried:
                try:
                    minimum = int(msg.header("Min-Expires"))
                except ValueError:
                    minimum = 0
                if expires_value < minimum <= 86400:
                    interval_retried = True
                    expires_value = minimum
                    self._minimum_registration_expires = minimum
                    renew_authorizations()
                    continue
            if 200 <= msg.status_code < 300:
                if expires_value > 0 and self._discover_udp_contact() and self.transport is not None:
                    observed = self._observed_contact(msg) or mapping
                    desired = self._contact_uri(observed)
                    accepted = _registration_contact(msg, contact)
                    if desired != contact and accepted is None and _registration_contact(msg, desired) is not None:
                        # The registrar already corrected the Contact for us.
                        contact, mapping = desired, observed
                    elif (mapping or observed) and msg.header_values("Contact") and accepted is None:
                        self.registered = False
                        self.status_reason = "Registrar did not confirm the requested Contact"
                        return "protocol_error"
                    if any(_registration_contact(msg, uri) is not None and _registration_expires(msg, expires_value, uri)
                           for uri in retire if uri != contact):
                        self.registered = False
                        self.status_reason = "Registrar retained the previous Contact"
                        return "protocol_error"
                    # Keep the accepted URI for withdrawal even if shutdown
                    # interrupts the corrective transaction before its reply.
                    self._udp_binding = _UdpBinding(self.transport, registrar, contact, mapping)
                    if desired != contact and _registration_expires(msg, expires_value, contact):
                        self.registered = False
                        if corrected:
                            self.status_reason = "UDP registration mapping changed during correction"
                            return "protocol_error"
                        corrected = True
                        mapping = observed
                        auth_challenges = DigestChallengeTracker()
                        renew_authorizations()
                        continue
                else:
                    self._udp_binding = None
                granted_expires = _registration_expires(msg, expires_value, contact)
                self.registered = expires_value > 0 and granted_expires > 0
                self.expires_at = time.time() + granted_expires if self.registered else 0.0
                self.digest_budget = DigestBudget.from_registration(auth_values, request_uri) if self.registered else None
                self.public_gruu = self.temporary_gruu = ""
                if self.registered:
                    params = _registration_contact(msg, contact) or {}
                    if (str(params.get("+sip.instance") or "").strip('"<>') == self._instance_id
                            and params.get("reg-id", str(self.config.registration_id)) == str(self.config.registration_id)):
                        for name, attribute in (("pub-gruu", "public_gruu"), ("temp-gruu", "temporary_gruu")):
                            value = str(params.get(name) or "").strip('"')
                            if value:
                                try:
                                    parsed = sip.parse_sip_uri(value)
                                except sip.SipError:
                                    continue
                                if any(key.casefold() == "gr" for key, _ in parsed.params):
                                    setattr(self, attribute, str(parsed))
                    if self.transport_name == "UDP":
                        via = sip.parse_via(msg.header("Via"))
                        behind_nat = bool(
                            self.public_signaling_address is not None
                            or (via.received and via.received != self.signaling_ip)
                            or (via.rport is not None and via.rport != self._udp_local_port)
                        )
                        self._flow_timer = _UDP_KEEPALIVE_INTERVAL if behind_nat else 0.0
                        self._ensure_keepalive_task()
                    if (
                        "outbound" in sip.option_tags(msg, "Require")
                        and self.transport_name in {"TCP", "TLS"}
                    ):
                        try:
                            self._flow_timer = max(
                                5.0,
                                min(120.0, float(msg.header("Flow-Timer") or 25)),
                            )
                        except ValueError:
                            self._flow_timer = 25.0
                        self._ensure_keepalive_task()
                    _LOGGER.debug(
                        "SIP trunk registered server=%s transport=%s expires=%ss status=%s %s",
                        self.config.server,
                        self.transport_name,
                        granted_expires,
                        msg.status_code,
                        msg.reason,
                    )
                else:
                    self._udp_binding = None
                    _LOGGER.debug(
                        "SIP trunk registration ended server=%s transport=%s status=%s %s",
                        self.config.server,
                        self.transport_name,
                        msg.status_code,
                        msg.reason,
                    )
                return "registered" if self.registered else "unregistered"
            if msg.status_code in {408, 503} and await self._failover_registrar():
                _LOGGER.info(
                    "SIP trunk REGISTER received %s, trying next RFC 3263 target",
                    msg.status_code,
                )
                continue
            self.registered = False
            result = sip.sip_failure_reason(msg.status_code)
            if expires_value <= 0:
                _LOGGER.info(
                    "SIP trunk unregister rejected server=%s transport=%s status=%s %s reason=%s; continuing shutdown/reconfigure",
                    self.config.server,
                    self.transport_name,
                    msg.status_code,
                    msg.reason,
                    result,
                )
                return result
            _LOGGER.warning(
                "SIP trunk registration rejected server=%s transport=%s status=%s %s reason=%s",
                self.config.server,
                self.transport_name,
                msg.status_code,
                msg.reason,
                result,
            )
            return result

    def _register_headers(
        self,
        expires: int,
        *,
        contact: str = "",
        retire: tuple[str, ...] = (),
        auth_values: dict[str, str] | None = None,
    ) -> list[tuple[str, str]]:
        local_uri = self.address_uri
        dialog = sip.SipDialogIds(
            call_id=self.call_id,
            local_tag=self.local_tag,
            cseq=self.cseq,
            branch=sip.make_branch(),
        )
        headers = sip.dialog_headers(
            request_uri=self.address_uri,
            local_uri=local_uri,
            remote_uri=local_uri,
            dialog=dialog,
            method="REGISTER",
            contact_uri=contact or self.contact_uri,
            transport=self.transport_name,
            via_sent_by=(self.signaling_ip, self._udp_local_port)
            if self.transport_name == "UDP" and self._udp_local_port is not None
            else None,
        )
        for uri in retire:
            # RFC 3261 sections 10.2.2/10.2.4: update only this UA's bindings
            # in one transaction. Other clients can share the same AoR.
            headers.insert(next(i for i, (name, _) in enumerate(headers) if name == "Contact"),
                           ("Contact", f"<{uri}>;expires=0"))
        headers.append(("Expires", str(int(expires))))
        headers = [(key, f"{value}, gruu" if key.lower() == "supported" else
                    f'{value};+sip.instance="<{self._instance_id}>"' if key.lower() == "contact" and self.transport_name == "UDP" else value)
                   for key, value in headers]
        if self.transport_name in {"TCP", "TLS"}:
            headers = [
                (
                    key,
                    f'{value};+sip.instance="<{self._instance_id}>";reg-id={self.config.registration_id}'
                    if key.lower() == "contact"
                    else f"{value}, outbound"
                    if key.lower() == "supported" and "outbound" not in value.lower()
                    else value,
                )
                for key, value in headers
            ]
        headers.extend((key, value) for key, value in (auth_values or {}).items())
        return headers

    def snapshot(self) -> dict[str, Any]:
        return {
            "trunk_enabled": bool(self.config.enabled),
            "trunk_registered": self.registered,
            "trunk_registration_enabled": self.config.register,
            "trunk_ready": self.ready,
            "trunk_status_code": self.status_code,
            "trunk_status_reason": self.status_reason,
            "trunk_expires_at": self.expires_at,
            "trunk_last_sip_event": self.last_sip_event,
            "trunk_transport": self.transport_name.lower(),
            "trunk_server": self.config.server,
        }
