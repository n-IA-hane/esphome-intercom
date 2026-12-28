# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SipInviteTransactions: operations on the SIP client's single owned state."""

from __future__ import annotations

from ...core.media import negotiator as media_negotiator

import asyncio
from collections.abc import Awaitable, Callable

from ...core.task_runtime import create_deferred_task
from ...core.worker_tasks import WorkerTasks
import errno
from dataclasses import replace

from ...core.sip_invite_size import choose_invite_transport, fit_invite, InviteSizeError, InviteSizePolicy
from .sip_invite_exchange import InviteExchange
from ...core.audio_capabilities import HA_AUDIO_CAPABILITIES
from ...core import sdp, sip
from ...core.sip_reliable import next_reliable_provisional
from ...core.sip_transport import SIP_UDP_MAX_REQUEST_BYTES
from ...core.sip_auth import DigestChallengeTracker
from ...core.sip_dialog import apply_remote_offer_media, build_dialog_request
from ...core.sip_transaction import (
    DEFAULT_SIP_INVITE_TIMEOUT, SIP_T1, SIP_T2, SIP_TIMER_B, SIP_TIMER_F,
    SipClientTransaction, async_run_dialog_request_transaction, matches_response,
)
import logging

from .sip_client_types import (_is_invite_progress_response, _sip_decline_reason)


_LOGGER = logging.getLogger(__name__)

class SipInviteTransactions:
    """Use the existing client reader, writer, locks and dialog state."""

    def _build_pending_invite(self) -> bytes:
        """Build the current initial-dialog INVITE transaction request."""
        request = InviteExchange.compose_request(
            request_uri=self._pending_request_uri,
            route_set=self._preloaded_route_set(),
            local_uri=self._pending_local_uri,
            remote_uri=self._pending_remote_uri,
            dialog=self.dialog_ids,
            contact_uri=self._pending_contact_uri,
            body=self._pending_invite_body,
            transport=self.signaling_transport,
            via_sent_by=(self.advertised_ip, self.local_sip_port),
            local_name=self.local_name,
            alert_info=self.alert_info,
            target_display_name=self._pending_target_display,
            answer_mode=getattr(self, "_pending_answer_mode", ""),
            caller_icon=self.caller_icon,
            caller_image_header=self.caller_image_header,
            max_forwards=self.max_forwards,
            authorization_headers=tuple(
                (header, value)
                for header, (_challenge, value, _count) in self._pending_invite_auth.items()
            ),
        )
        # An unsigned offer may have been compacted to keep caller hints.
        # Further transactions must use the exact description we sent.
        if (self.caller_icon or self.alert_info) and not request.endswith(self._pending_invite_body):
            self._pending_invite_body = sip.parse_message(request).body
            self._local_sdp_body = self._pending_invite_body.decode("utf-8")
        return request

    def _effective_invite_size_policy(self):
        policy = self.invite_size_policy
        endpoint = self._resolved_signaling_target
        if policy is not None and endpoint is not None and ":" in str(endpoint[0]) and policy.ip_header_bytes == 20:
            policy = replace(policy, ip_header_bytes=40)
        return policy

    def _build_sized_pending_invite(self) -> bytes:
        """One body/auth owner for the initial request and every replacement."""
        raw = self._build_pending_invite()
        if self.signaling_transport != "UDP":
            return raw
        policy = self._effective_invite_size_policy()
        if policy is None and self.compact_direct_udp_invite and self.invite_sent_at is None:
            policy = InviteSizePolicy()
        if policy is None:
            return raw

        def rebuild(body: bytes) -> tuple[bytes, bytes]:
            self._pending_invite_body = body
            self._local_sdp_body = body.decode("utf-8")
            # This request has not been sent. Body normalization does not
            # consume another nonce count or another SIP transaction.
            self._refresh_pending_invite_authorization(advance_nonce=False)
            return self._build_pending_invite(), body

        return fit_invite(raw, self._pending_invite_body, policy=policy, rebuild=rebuild).request

    async def _retry_initial_options_profile(self, exchange, message) -> bytes | None:
        """Replace one rejected optimistic Contact offer, never its call owner."""
        if (message.status_code != 488 or self.dialog is not None or self._initial_delayed_offer
                or self.audio_fallback_plan is None or self.audio_profile is None
                or self.audio_profile.options is None or not self._options_restriction_active or self._retry_after_used
                or self._cancel_requested or self._closing or self._closed
                or self.options_binding_current is None or self.options_binding_current() is not True):
            return None
        plan = media_negotiator.offer_for_direction(self.audio_fallback_plan, self._pending_audio_direction)
        current = self.audio_offer_plan
        if current is not None and (plan.formats, plan.events, plan.packet_ms, plan.maximum_ms) == (
                current.formats, current.events, current.packet_ms, current.maximum_ms):
            return None
        if self.on_initial_invite_retry is not None:
            await self.on_initial_invite_retry()
        if self._cancel_requested or self._closing or self._closed:
            return None
        if self.options_binding_current() is not True:
            return None
        self._retry_after_used = True
        if self.invalidate_contact_options is not None:
            self.invalidate_contact_options()
        self.early_dialogs.clear()
        self.dialog_ids.remote_tag = ""
        self.adopt_audio_offer_plan(plan)
        self.audio_full_offer_plan = self.audio_fallback_plan
        self._options_restriction_active = False
        self._initial_sdp_version += 1
        body = self._render_initial_offer(plan).encode()
        self._local_sdp_body = body.decode()
        self._pending_invite_body = body
        self.dialog_ids.cseq += 1
        self.dialog_ids.branch = sip.make_branch()
        self._invite_cseq = self.dialog_ids.cseq
        self._received_provisional = False
        self._reliable_rseq.clear()
        self._refresh_pending_invite_authorization()
        raw = self._build_sized_pending_invite()
        policy = self._effective_invite_size_policy()
        if policy is not None:
            choose_invite_transport(raw, policy=policy, transport=self.signaling_transport, flow_bound=True)
        elif self.signaling_transport == "UDP" and len(raw) > SIP_UDP_MAX_REQUEST_BYTES:
            raise OSError(errno.EMSGSIZE, "SIP fallback exceeds UDP datagram limit")
        if self._cancel_requested or self._closing or self._closed:
            return None
        sip.mark_sip_event(self, "INVITE")
        await self._send_raw(raw, exchange.host, exchange.port)
        return raw

    def _replay_completed_invite_ack(self, message, address) -> bool:
        now = asyncio.get_running_loop().time()
        for key, value in tuple(self._completed_invite_acks.items()):
            if value[-1] <= now:
                self._completed_invite_acks.pop(key, None)
        try:
            cseq = sip.parse_cseq(message.header("CSeq"))
            branch = sip.parse_via(message.header("Via")).branch
        except (ValueError, sip.SipError):
            return False
        previous = self._completed_invite_acks.get((cseq.number, branch))
        if previous is None or cseq.method != "INVITE":
            return False
        raw, host, port, status, tag, _deadline = previous
        if (message.status_code == status and sip.extract_tag(message.header("To")) == tag
                and address == (host, port)):
            self._send_dialog_request(raw, host, port)
        # A completed old transaction cannot become the replacement winner.
        return True

    async def _retry_invite_after(
        self,
        message: sip.SipMessage,
        *,
        remote_host: str,
        remote_sip_port: int,
    ) -> bytes | None:
        """Start at most one RFC-shaped replacement INVITE transaction."""

        delay = self._retry_after_delay(message)
        if (
            delay is None
            or self._retry_after_used
            or self._cancel_requested
            or self._closing
            or self._closed
        ):
            return None
        self._retry_after_used = True
        _LOGGER.debug(
            "SIP %s Retry-After=%s, retrying INVITE once",
            message.status_code,
            message.header("Retry-After"),
        )
        if self.on_initial_invite_retry is not None:
            await self.on_initial_invite_retry()
        self.early_dialogs.clear()
        self.dialog_ids.remote_tag = ""
        try:
            await asyncio.wait_for(self._invite_abort_event.wait(), timeout=delay)
        except TimeoutError:
            pass
        if (
            self._invite_abort_event.is_set()
            or self._cancel_requested
            or self._closing
            or self._closed
        ):
            return None
        # This is a new client transaction for the same logical dialog attempt:
        # preserve Call-ID/From tag, advance CSeq and replace the Via branch.
        self.dialog_ids.cseq += 1
        self.dialog_ids.branch = sip.make_branch()
        self._invite_cseq = self.dialog_ids.cseq
        self._received_provisional = False
        self._cancel_sent = False
        self._refresh_pending_invite_authorization()
        raw = self._build_sized_pending_invite()
        policy = self._effective_invite_size_policy()
        if policy is not None:
            choose_invite_transport(raw, policy=policy, transport=self.signaling_transport, flow_bound=True)
        sip.mark_sip_event(self, "INVITE")
        await self._send_raw(raw, remote_host, int(remote_sip_port))
        return raw


    async def _ack_reliable_provisional(
        self,
        response: sip.SipMessage,
        addr: tuple[str, int],
        *,
        process_early_media: bool = True,
        timeout: float = SIP_TIMER_B,
    ) -> bool:
        """Acknowledge one in-order RFC 3262 provisional response."""

        try:
            reliable = next_reliable_provisional(response, self._reliable_rseq)
            if reliable is None:
                return True
            rseq, invite_cseq, remote_tag = reliable.rseq, reliable.invite_cseq, reliable.remote_tag
            sequence_key = reliable.key
            if process_early_media and response.body and not await self._commit_200_ok(
                response,
                self._pending_target,
                self._pending_remote_host or addr[0],
                self._pending_remote_sip_port,
                self._pending_request_uri,
                self._pending_local_uri,
                self._pending_remote_uri,
                provisional=True,
            ):
                return False
            current = self.dialog or self.early_dialogs.get(remote_tag)
            prack_body = (
                current.local_sdp_body.encode()
                if process_early_media and self._initial_delayed_offer
                and response.body and current is not None
                else b""
            )
            local_uri = (
                current.local_uri if current is not None else self._pending_local_uri
            )
            remote_uri = (
                current.remote_uri if current is not None else self._pending_remote_uri
            )
            if current is not None and not process_early_media:
                # PRACK inside a confirmed dialog retains its established route.
                # A provisional Contact is not a successful target refresh.
                remote_target = current.remote_target_uri or remote_uri
                route_set = current.route_set
            else:
                remote_target = sip.contact_target_uri(response) or (
                    current.remote_target_uri if current is not None else remote_uri
                )
                route_set = (
                    sip.record_route_set(response, reverse=True)
                    or self._preloaded_route_set()
                )
            request = build_dialog_request(
                "PRACK",
                call_id=self.dialog_ids.call_id,
                local_tag=self.dialog_ids.local_tag,
                remote_tag=remote_tag,
                cseq=self._next_dialog_cseq(),
                local_uri=local_uri,
                remote_uri=remote_uri,
                remote_target_uri=remote_target,
                route_set=route_set,
                contact_uri=self._pending_contact_uri or local_uri,
                transport=self.signaling_transport,
                via_sent_by=(self.advertised_ip, self.local_sip_port),
                local_display_name=self.local_name,
                remote_display_name=self._pending_target_display,
                extra_headers=(
                    (
                        "RAck",
                        f"{rseq} {invite_cseq.number} {invite_cseq.method}",
                    ),
                ),
                content_type="application/sdp" if prack_body else "",
                body=prack_body,
            )
            next_host, next_port = self._dialog_next_hop(
                request.routing,
                addr[0],
                addr[1],
            )
        except (TypeError, ValueError, sip.SipError):
            return False
        try:
            if self._dialog_dispatcher is not None:
                prack_response = await self._run_built_dialog_request(
                    request, next_host, next_port, method="PRACK", timeout=timeout,
                    active=lambda: not self._closing and not self._closed,
                )
            else:
                prack_response = await async_run_dialog_request_transaction(
                    method="PRACK",
                    send=lambda: self._send_dialog_request(
                        request.raw, next_host, next_port
                    ),
                    read=lambda timeout: self._read_response(
                        timeout, network_only=True
                    ),
                    matches=lambda message: sip.response_matches_dialog_transaction(
                        message, request.ids, "PRACK"
                    ),
                    active=lambda: not self._closing and not self._closed,
                    transport=self.signaling_transport,
                    timeout=timeout,
                    on_unmatched=lambda message, source: self._deferred_signaling.append(
                        (message, source)
                    ),
                    on_sent=lambda: sip.mark_sip_event(self, "PRACK"),
                )
        except (ConnectionError, OSError):
            return False
        status = int(prack_response.status_code or 0) if prack_response else 0
        if not 200 <= status < 300:
            return False
        self._reliable_rseq[sequence_key] = rseq
        return True


    async def invite(
        self,
        *,
        target: str,
        remote_host: str,
        remote_sip_port: int,
        request_uri: str = "",
        target_display_name: str = "",
        timeout: float = DEFAULT_SIP_INVITE_TIMEOUT,
        delayed_offer: bool = False,
        answer_mode: str = "",
        audio_direction: str = "sendrecv",
        on_progress: Callable[[int], Awaitable[None]] | None = None,
    ) -> str:
        """Run one owned INVITE transaction that survives caller-task cancellation."""
        if answer_mode not in {"", "Auto", "Manual"}:
            raise ValueError("Unsupported SIP answer mode")
        if audio_direction not in {"sendrecv", "sendonly", "recvonly", "inactive"}:
            raise ValueError("Unsupported SIP audio direction")
        if self._closing or self._closed:
            raise RuntimeError("SIP client is already closed")
        if self._invite_task is not None and not self._invite_task.done():
            raise RuntimeError("INVITE transaction already active")
        self.invite_sent_at = None
        self.invite_progress_status = 0
        progress = asyncio.get_running_loop().create_future()
        self._invite_progress = progress
        task = create_deferred_task(
            self._run_invite(
                target=target,
                remote_host=remote_host,
                remote_sip_port=remote_sip_port,
                request_uri=request_uri,
                target_display_name=target_display_name,
                timeout=timeout,
                delayed_offer=delayed_offer,
                answer_mode=answer_mode,
                audio_direction=audio_direction,
                on_progress=on_progress,
            ),
            name=f"voip-sip-client-invite-{self.dialog_ids.call_id}",
        )
        self._invite_task = task

        def completed(done: asyncio.Task[str]) -> None:
            if self._deferred_owned_requests:
                self._early_request_task = create_deferred_task(self._flush_owned_requests(), name="voip-sip-initial-control")
            if self._invite_task is done:
                self._invite_transaction = None
            if progress.done():
                return
            if done.cancelled():
                progress.cancel()
                return
            error = done.exception()
            if error is not None:
                progress.set_exception(error)
            else:
                progress.set_result(done.result())

        task.add_done_callback(completed)
        try:
            return await asyncio.shield(progress)
        except asyncio.CancelledError:
            self.request_cancel()
            raise


    async def _run_invite(
        self,
        *,
        target: str,
        remote_host: str,
        remote_sip_port: int,
        request_uri: str = "",
        target_display_name: str = "",
        timeout: float = DEFAULT_SIP_INVITE_TIMEOUT,
        delayed_offer: bool = False,
        answer_mode: str = "",
        audio_direction: str = "sendrecv",
        on_progress: Callable[[int], Awaitable[None]] | None = None,
    ) -> str:
        self._invite_setup_deadline = asyncio.get_running_loop().time() + max(0.0, float(timeout))
        self._pending_answer_mode = answer_mode
        exchange = InviteExchange.for_target(
            target, remote_host, remote_sip_port, request_uri, self.signaling_transport,
        )
        exchange.on_progress = on_progress
        if self.initial_next_hop is not None:
            # A trunk's transport address is independent of the called domain.
            # Only the initial transaction uses it; dialog routing stays owned
            # by the accepted Contact and Record-Route values.
            exchange.host, exchange.port = self.initial_next_hop
        route = exchange.next_hop(self.outbound_proxy)
        self._tls_server_name = route.host
        self._signaling_nominal = (exchange.host, exchange.port)
        try:
            if self._reused_flow_send is not None and (self._reused_udp_send_to is None or self.initial_next_hop is not None):
                exchange.replace_endpoints(((exchange.host, exchange.port, self.signaling_transport),))
            else:
                async with asyncio.timeout_at(self._invite_setup_deadline):
                    await exchange.resolve(self.target_resolver, route, self.signaling_transport)
        except (OSError, RuntimeError, sip.SipError) as err:
            return self._transport_failure(err, target, remote_host, remote_sip_port)
        if not await self._select_next_invite_target(exchange):
            return self._transport_failure(
                OSError("every resolved SIP target is unreachable"), target, remote_host, remote_sip_port,
            )

        self._begin_initial_invite(exchange, target_display_name)
        failure = await self._prepare_initial_media(exchange)
        if failure is not None:
            return failure
        if self.audio_profile is not None and self.audio_profile.options is not None:
            if self.options_binding_current is None or self.options_binding_current() is not True:
                self._invite_transaction_active = False
                return "cancelled"
            if (not self.audio_profile.options.fresh() or self.options_source_current is None
                    or self.options_source_current() is not True):
                if self.audio_fallback_plan is not None:
                    self.adopt_audio_offer_plan(self.audio_fallback_plan)
                self._options_restriction_active = False
        try:
            self._prepare_initial_offer(delayed_offer=delayed_offer, audio_direction=audio_direction)
            exchange.request = self._build_pending_invite()
        except BaseException:
            # Offer/serialization failure precedes any INVITE on the wire.
            # Its owner can release signaling without a nonexistent Timer F.
            self._invite_transaction_active = False
            raise
        failure = await self._prepare_invite_request_transport(exchange)
        if failure is not None:
            return failure
        failure = await self._send_initial_invite(exchange)
        if failure is not None:
            return failure
        exchange.log_sent(self._pending_invite_body, self.signaling_transport)
        # The response budget starts at the first INVITE, after setup.
        remaining = max(0.0, self.invite_sent_at + float(timeout) - asyncio.get_running_loop().time())
        self._invite_setup_deadline = None
        return await self._exchange_initial_responses(exchange, remaining)


    async def _connect_invite_target(self, host: str, port: int) -> int:
        # A registered phone's observed flow fixes its advertised address.
        # Direct and provider routes may change families during DNS failover.
        address = self.advertised_ip
        if self.local_ipv6 is not None:
            address = self.local_ipv6 if ":" in host else self.local_ip
            if not address:
                raise OSError(errno.EAFNOSUPPORT, "No local SIP address for this target")
        await self._select_initial_signaling_target(host, port)
        if address != self.advertised_ip:
            if self.local_contact_uri:
                contact = sip.parse_sip_uri(self.local_contact_uri)
                if sip.sip_hosts_equal(contact.host, self.advertised_ip):
                    self.local_contact_uri = str(replace(contact, host=address))
            self.advertised_ip = self.media_ip = address
            if self._pending_invite_body:
                if self.prepare_media is not None:
                    await self.prepare_media(host)
                self._local_sdp_body = self._render_initial_offer(self.audio_offer_plan)
                self._pending_invite_body = self._local_sdp_body.encode()
                self._refresh_pending_invite_authorization(advance_nonce=False)
        return self.local_sip_port


    async def _select_next_invite_target(self, exchange: InviteExchange) -> bool:
        return await exchange.select_next(self.signaling_transport, self.dialog_ids.call_id, self._connect_invite_target)


    def _initial_contact_uri(self) -> str:
        return str(sip.SipUri(self.local_uri_user, self.advertised_ip, self.local_sip_port,
                              params=(("transport", self.signaling_transport.lower()),)))


    def _set_invite_contact(self, exchange: InviteExchange, *, preserve_identity: bool) -> None:
        contact = self._initial_contact_uri()
        if not preserve_identity:
            self._pending_local_uri = self.local_identity_uri or contact
            self._pending_remote_uri = exchange.request_uri
        self._pending_contact_uri = self.local_contact_uri or contact


    def _begin_initial_invite(self, exchange: InviteExchange, target_display_name: str) -> None:
        contact_uri = self._initial_contact_uri()
        local_uri = self.local_identity_uri or contact_uri
        sip.parse_sip_uri(local_uri)
        self._pending_target = exchange.target
        self._pending_target_display = str(target_display_name or exchange.target).strip()
        self._pending_remote_host = exchange.host
        self._pending_remote_sip_port = exchange.port
        self._pending_request_uri = exchange.request_uri
        self._pending_local_uri = local_uri
        self._pending_contact_uri = self.local_contact_uri or contact_uri
        self._pending_remote_uri = exchange.request_uri
        self._pending_invite_auth.clear()
        self._retry_after_used = False
        self.last_redirect_contacts = ()
        self._invite_abort_event.clear()
        self._invite_transaction_active = True
        self._cancel_requested = False
        self._cancel_sent = False
        self._cancel_transaction = None
        self._pending_cancel_request = b""
        self.cancel_reason = ""
        self._received_provisional = False
        self._reliable_rseq.clear()
        self._deferred_signaling.clear()


    async def _prepare_initial_media(self, exchange: InviteExchange) -> str | None:
        if self.prepare_media is None:
            return None
        preparation = WorkerTasks()
        try:
            prepare = preparation.start(self.prepare_media(self._resolved_signaling_target[0]),
                name="voip-sip-invite-prepare-media")
            aborted = preparation.start(self._invite_abort_event.wait(), name="voip-sip-invite-abort-media")
            async with asyncio.timeout(3):
                done = await preparation.first()
                if aborted in done:
                    self._invite_transaction_active = False
                    return "cancelled"
                await prepare
        except (OSError, ValueError) as err:
            return self._transport_failure(err, exchange.target, exchange.host, exchange.port)
        finally:
            await preparation.close()
        if self._cancel_requested or self._closing:
            self._invite_transaction_active = False
            return "cancelled"
        return None


    def _render_initial_offer(self, plan) -> str:
        offer = media_negotiator.render_offer(plan, self.advertised_ip, self.media_ip, self.local_rtp_port,
            audio_direction=self._pending_audio_direction, audio_rtcp=self.audio_rtcp_min_interval > 0,
            video_port=self.local_video_rtp_port, video_formats=self.video_formats,
            video_direction=self.video_direction, codec_policy=self.codec_policy)
        offer = self._advertise_media(offer)
        return sdp.rewrite_sdp_origin(offer, self._sdp_session_id, self._initial_sdp_version)

    def _prepare_initial_offer(self, *, delayed_offer: bool, audio_direction: str) -> None:
        self._pending_audio_direction = audio_direction
        self._initial_sdp_version = 0
        offer = ""
        if not delayed_offer:
            plan = self.audio_offer_plan
            if plan is None:
                plan = media_negotiator.create_offer(
                    self.supported_send_formats, self.supported_recv_formats, self._audio_evidence,
                    capabilities=HA_AUDIO_CAPABILITIES, codec_policy=self.codec_policy,
                    send_rtp_formats=self.supported_send_rtp_formats,
                    recv_rtp_formats=self.supported_recv_rtp_formats,
                    common=self.include_common_codecs, compatibility=self.audio_compatibility,
                    previous=self.dialog.audio_payloads if self.dialog is not None else None,
                    direction=audio_direction)
            self.audio_full_offer_plan = plan
            self.audio_offer_plan = media_negotiator.offer_for_direction(plan, audio_direction)
            offer = self._render_initial_offer(self.audio_offer_plan)
        self._initial_delayed_offer = bool(delayed_offer)
        self._local_sdp_body = offer
        self._pending_invite_body = offer.encode()
        self._invite_cseq = self.dialog_ids.cseq


    async def _prepare_invite_request_transport(self, exchange: InviteExchange) -> str | None:
        policy = self._effective_invite_size_policy()
        if (policy is None and self.compact_direct_udp_invite
                and self.invite_sent_at is None and self.signaling_transport == "UDP"):
            exchange.request = self._build_sized_pending_invite()
        if policy is not None:
            try:
                exchange.request = self._build_sized_pending_invite()
                bound = self.invite_sent_at is not None or self._reused_udp_next_hop is not None
                reserve = 0
                if (not bound and self.signaling_transport == "UDP" and policy.allow_large_tcp
                        and self.password and not self._pending_invite_auth and policy.digest_budget):
                    reserve = policy.digest_budget.for_invite(self._pending_request_uri)
                selected = choose_invite_transport(exchange.request, policy=policy, reserved_bytes=reserve,
                    transport=self.signaling_transport, flow_bound=bound)
            except InviteSizeError as error:
                return self._transport_failure(OSError(errno.EMSGSIZE, str(error)),
                    exchange.target, exchange.host, exchange.port)
            if selected == self.signaling_transport:
                return None
        elif not exchange.needs_tcp(self.signaling_transport):
            return None
        if policy is None and self._reused_flow_send is not None and (
            self._registered_udp_transport or self._reused_udp_next_hop is not None
        ):
            # Preserve the transport of a current authenticated registration,
            # avoiding a speculative TCP connect before a registered phone rings.
            # This interoperability policy is separate from RFC 5626 next-hop
            # pinning: ordinary Contacts still follow Contact/Record-Route.
            # A borrowed socket alone does not authorize this size-rule bypass.
            if len(exchange.request) > SIP_UDP_MAX_REQUEST_BYTES:
                return self._transport_failure(OSError(errno.EMSGSIZE, "SIP request exceeds UDP datagram limit"),
                    exchange.target, exchange.host, exchange.port)
            return None
        borrowed_flow = (self._reused_flow_send, self._reused_flow_responses, self._reused_flow_close, self._reused_udp_send_to)
        udp_port = self.local_sip_port
        udp_endpoints = exchange.endpoints
        udp_tls_name = self._tls_server_name
        self._reused_flow_send = self._reused_flow_responses = self._reused_flow_close = None
        self._reused_udp_send_to = None
        try:
            _LOGGER.debug("SIP request transport upgrade call_id=%s bytes=%s from=UDP to=TCP reason=message_size",
                          self.dialog_ids.call_id, len(exchange.request))
            if self.transport is not None:
                self.transport.close()
                self.transport = None
                self.protocol = None
            self._resolved_signaling_target = None
            self.signaling_transport = "TCP"
            # RFC 3261 section 18.1.1 changes the connection target; the logical
            # Request-URI and an already transmitted From/To remain unchanged.
            route = exchange.next_hop(self.outbound_proxy, transport="TCP")
            self._tls_server_name = route.host
            try:
                await exchange.resolve(self.target_resolver, route, "TCP")
            except (OSError, RuntimeError, sip.SipError) as err:
                return self._transport_failure(err, exchange.target, exchange.host, exchange.port)
            if not await self._select_next_invite_target(exchange):
                if self._cancel_requested or self._closing or self._closed:
                    self._invite_transaction_active = False
                    return "cancelled"
                # Retry only a classified connection failure before this TCP
                # request was sent; DNS, lifecycle and response timeouts do not qualify.
                if not exchange.tcp_setup_allows_udp_fallback():
                    return self._transport_failure(exchange.selection_error("TCP"), exchange.target, exchange.host, exchange.port)
                _LOGGER.debug("SIP request transport fallback call_id=%s bytes=%s from=TCP to=UDP "
                             "reason=connection_failed_before_send", self.dialog_ids.call_id, len(exchange.request))
                self.signaling_transport = "UDP"
                exchange.udp_fallback_used = True
                (self._reused_flow_send, self._reused_flow_responses, self._reused_flow_close,
                 self._reused_udp_send_to) = borrowed_flow
                if borrowed_flow[0] is not None:
                    self.local_sip_port = udp_port
                borrowed_flow = None
                self._tls_server_name = udp_tls_name
                self._resolved_signaling_target = None
                exchange.replace_endpoints(udp_endpoints)
                if not await self._select_next_invite_target(exchange):
                    return self._transport_failure(exchange.selection_error("UDP"), exchange.target, exchange.host, exchange.port)
            self._set_invite_contact(exchange, preserve_identity=self.invite_sent_at is not None)
            self._refresh_pending_invite_authorization(advance_nonce=False)
            exchange.request = self._build_sized_pending_invite()
            if policy is not None:
                try:
                    choose_invite_transport(exchange.request, policy=self._effective_invite_size_policy(),
                        transport=self.signaling_transport, flow_bound=True)
                except InviteSizeError as error:
                    return self._transport_failure(OSError(errno.EMSGSIZE, str(error)),
                        exchange.target, exchange.host, exchange.port)
            _LOGGER.debug("SIP initial request is %s bytes; selected %s per RFC 3261 section 18.1.1",
                         len(exchange.request), self.signaling_transport)
            if self._cancel_requested or self._closing or self._closed:
                self._invite_transaction_active = False
                return "cancelled"
            return None
        finally:
            # A restored UDP flow still belongs to the client; release only a
            # borrowed flow that was relinquished by the transport change.
            if borrowed_flow is not None and borrowed_flow[2] is not None:
                borrowed_flow[2]()


    def _refresh_invite_for_next_hop(self, exchange: InviteExchange) -> None:
        self.dialog_ids.branch = sip.make_branch()
        self._set_invite_contact(exchange, preserve_identity=False)
        exchange.request = self._build_pending_invite()


    async def _send_initial_invite(self, exchange: InviteExchange) -> str | None:
        sip.mark_sip_event(self, "INVITE")
        while True:
            if self._cancel_requested or self._closing or self._closed:
                self._invite_transaction_active = False
                return "cancelled"
            try:
                await self._send_raw(exchange.request, exchange.host, exchange.port)
                if self.invite_sent_at is None:
                    self.invite_sent_at = asyncio.get_running_loop().time()
                break
            except (ConnectionError, OSError, RuntimeError) as err:
                if not await self._select_next_invite_target(exchange):
                    self._invite_transaction_active = False
                    return self._transport_failure(
                        err,
                        exchange.target,
                        exchange.host,
                        exchange.port,
                    )
                self._refresh_invite_for_next_hop(exchange)
        return None


    def _warn_large_udp_invite(self, request: bytes, cseq: int) -> None:
        if self.signaling_transport != "UDP":
            return
        policy = self._effective_invite_size_policy() or InviteSizePolicy()
        if len(request) >= policy.compact_at:
            _LOGGER.warning(
                "Large SIP INVITE sent on UDP; IP fragmentation may be needed "
                "(bytes=%d, threshold=%d, cseq=%d, call_id=%s)",
                len(request), policy.compact_at, cseq, self.dialog_ids.call_id,
            )

    def _new_initial_transaction(
        self, timeout: float, request: bytes,
    ) -> SipClientTransaction[tuple[sip.SipMessage, tuple[str, int]]]:
        transaction = SipClientTransaction(transport=self.signaling_transport, timeout=timeout,
                                           method="INVITE", t1=SIP_T1, t2=SIP_T2)
        self._invite_transaction = transaction
        self._warn_large_udp_invite(request, self._invite_cseq)
        return transaction


    def _initial_target_transaction(self, exchange: InviteExchange, deadline: float) -> SipClientTransaction:
        """Reserve time for the remaining addresses until a target responds."""
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        alternatives = sum(transport == self.signaling_transport
                           for _, _, transport in exchange.endpoints[exchange.next_index:])
        return self._new_initial_transaction(remaining / (1 + alternatives), exchange.request)


    async def _failover_initial_transaction(
        self, exchange: InviteExchange, deadline: float,
    ) -> SipClientTransaction[tuple[sip.SipMessage, tuple[str, int]]] | None:
        if self._received_provisional or asyncio.get_running_loop().time() >= deadline:
            return None
        try:
            async with asyncio.timeout_at(deadline):
                while await self._select_next_invite_target(exchange):
                    self._refresh_invite_for_next_hop(exchange)
                    try:
                        await self._send_raw(exchange.request, exchange.host, exchange.port)
                    except (ConnectionError, OSError, RuntimeError):
                        continue
                    return self._initial_target_transaction(exchange, deadline)
        except TimeoutError:
            return None
        return None


    async def _handle_invite_provisional(
        self, exchange: InviteExchange, transaction: SipClientTransaction,
        msg: sip.SipMessage, addr: tuple[str, int],
    ) -> str | None:
        remote_tag = sip.extract_tag(msg.header("To"))
        previous_early = self.early_dialogs.get(remote_tag)
        if msg.status_code > 100 and remote_tag:
            self.early_dialogs.setdefault(remote_tag, None)
        # A late response still permits CANCEL, but cannot change an expired
        # offer. A reordered 100 cannot undo earlier progress either.
        self._received_provisional = True
        if not self._cancel_requested:
            self.invite_progress_status = max(self.invite_progress_status, msg.status_code)
        if not await self._ack_reliable_provisional(msg, addr):
            self.request_cancel()
            return "prack_failed"
        if (msg.status_code > 100 and msg.body and msg.header("Content-Type").split(";", 1)[0].strip().lower() == "application/sdp"
                and "100rel" not in sip.option_tags(msg, "Require")):
            await self._commit_200_ok(msg, exchange.target, exchange.host, exchange.port,
                exchange.request_uri, self._pending_local_uri, self._pending_remote_uri, provisional=True)
        candidate = self.early_dialogs.get(remote_tag)
        if (candidate is not None and self.on_provisional_media is not None
                and (previous_early is None or not self._same_dialog_media(previous_early, candidate))):
            proposal = await self.on_provisional_media(candidate)
            if proposal is not None and not await apply_remote_offer_media(proposal.commit, proposal.rollback):
                self.request_cancel()
                return "media_update_failed"
            if proposal is not None:
                from ...core.sip_dialog import (
                    AcceptedMediaCommitResult,
                    commit_accepted_media,
                    notify_media_commit,
                )

                try:
                    publication = commit_accepted_media(proposal.commit_accepted, candidate)
                except Exception:
                    self.request_cancel()
                    return "media_update_failed"
                if publication is AcceptedMediaCommitResult.COMMITTED:
                    notify_media_commit(proposal.on_committed, candidate)
        if self._cancel_requested and not self._cancel_sent:
            self._send_cancel()
        if _is_invite_progress_response(msg.status_code):
            if self._cancel_requested:
                return None
            # Proceeding is bounded by the caller/application policy,
            # not an implicit 60-second ringing limit (RFC 3261 17.1.1.2).
            transaction.reset_deadline(None)
            # The first provisional frees the caller to wait on its application
            # deadline. A later 180 still needs to reach the same Dial.
            if exchange.on_progress is not None:
                await exchange.on_progress(msg.status_code)
            progress = self._invite_progress
            if progress is not None and not progress.done():
                progress.set_result("ringing" if msg.status_code == 180 else "progress")
        # A peer or controlled test transport can deliver a burst of
        # provisional responses without blocking. Yield so the caller
        # can observe progress or request cancellation promptly.
        await asyncio.sleep(0)
        return None


    async def _handle_invite_success(self, exchange: InviteExchange, msg: sip.SipMessage) -> str:
        try:
            prepared = await self._prepare_response_signaling_target(msg, exchange.request_uri)
        except (OSError, RuntimeError, TimeoutError, sip.SipError) as error:
            return self._transport_failure(error, exchange.target, exchange.host, exchange.port)
        self._commit_dialog_signaling_target(prepared)
        if not await self._commit_200_ok(
            msg, exchange.target, exchange.host, exchange.port, exchange.request_uri,
            self._pending_local_uri, self._pending_remote_uri,
        ):
            return (
                "cancelled"
                if self._closing or self._closed
                else "media_incompatible"
            )
        if self._cancel_requested:
            await self._terminate_confirmed_dialog()
            return "cancelled"
        await self._complete_imageattr_fallback(initial=True)
        return "in_call" if self.dialog is not None else "timeout"


    async def _retry_initial_authentication(
        self, exchange: InviteExchange, msg: sip.SipMessage, addr: tuple[str, int],
        auth_challenges: DigestChallengeTracker,
    ) -> str | None:
        self._send_invite_error_ack(msg, addr[0], addr[1])
        if self._cancel_requested:
            self._invite_transaction_active = False
            return "cancelled"
        try:
            auth_header, challenge, auth_value = auth_challenges.authorize(
                msg,
                username=self.username,
                auth_username=self.auth_username,
                password=self.password,
                method="INVITE",
                uri=exchange.request_uri,
                nonce_count=1,
                body=self._pending_invite_body,
            )
        except Exception as err:
            _LOGGER.debug("SIP digest auth failed to build INVITE response: %s", err)
            self._invite_transaction_active = False
            return sip.sip_failure_reason(msg.status_code)
        self.dialog_ids.cseq += 1
        self.dialog_ids.branch = sip.make_branch()
        self._invite_cseq = self.dialog_ids.cseq
        self._pending_invite_auth[auth_header] = (
            challenge,
            auth_value,
            1,
        )
        exchange.request = self._build_pending_invite()
        transport_error = await self._prepare_invite_request_transport(exchange)
        if transport_error is not None:
            return transport_error
        sip.mark_sip_event(self, "INVITE")
        try:
            await self._send_raw(exchange.request, exchange.host, exchange.port)
        except (ConnectionError, OSError, RuntimeError) as err:
            return self._transport_failure(err, exchange.target, exchange.host, exchange.port)
        return None


    async def _exchange_initial_responses(self, exchange: InviteExchange, timeout: float) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        transaction = self._initial_target_transaction(exchange, deadline)
        auth_challenges = DigestChallengeTracker()

        async def retransmit() -> None:
            raw = self._pending_cancel_request if self._cancel_transaction is not None else exchange.request
            await self._send_raw(raw, exchange.host, exchange.port)
            request_method = "CANCEL" if self._cancel_transaction is not None else "INVITE"
            _LOGGER.debug("SIP UDP retransmit %s #%d %s@%s:%s", request_method,
                          (self._cancel_transaction or transaction).retransmissions + 1,
                          exchange.target, exchange.host, exchange.port)

        while True:
            if self._cancel_requested and self._received_provisional and not self._cancel_sent:
                self._send_cancel()
            try:
                response_timer = self._cancel_transaction or transaction
                received = await response_timer.receive(
                    self._read_response, retransmit,
                    retransmit_enabled=(self._cancel_transaction is not None
                                        or not (self._received_provisional or self._cancel_requested)),
                )
                if received is None:
                    if response_timer is transaction and self._cancel_transaction is not None:
                        continue
                    if not self._cancel_requested:
                        replacement = await self._failover_initial_transaction(exchange, deadline)
                        if replacement is not None:
                            transaction = replacement
                            continue
                    # The configured response budget can expire before Timer B.
                    # Return that result to Dial now, keeping this sole reader
                    # for a deferred CANCEL or a late answer on the same branch.
                    if self._retire_unanswered_invite(transaction):
                        continue
                    if self._cancel_requested:
                        self._invite_transaction_active = False
                        self._cancel_transaction = None
                        return "cancelled"
                    if not self._received_provisional:
                        self._invite_transaction_active = False
                    return "timeout"
                msg, addr = received
            except (ConnectionError, OSError, RuntimeError) as err:
                if self._cancel_requested:
                    self._invite_transaction_active = False
                    self._cancel_transaction = None
                    return "cancelled"
                transaction = await self._failover_initial_transaction(exchange, deadline)
                if transaction is None:
                    return self._transport_failure(err, exchange.target, exchange.host, exchange.port)
                continue
            except Exception as err:
                _LOGGER.debug("SIP RX malformed: %s", err)
                continue
            if not msg.is_response:
                continue
            if self._cancel_transaction is not None and matches_response(
                    msg, method="CANCEL", cseq=self._invite_cseq, branch=self.dialog_ids.branch):
                if int(msg.status_code or 0) >= 200:
                    self._cancel_transaction = None
                elif int(msg.status_code or 0) >= 100:
                    self._cancel_transaction.interval = SIP_T2
                    self._cancel_transaction.next_retransmit = asyncio.get_running_loop().time() + SIP_T2
                continue
            if not matches_response(msg, method="INVITE", cseq=self._invite_cseq, branch=self.dialog_ids.branch):
                self._replay_completed_invite_ack(msg, addr)
                _LOGGER.debug("SIP response ignored for non-active INVITE transaction")
                continue
            sip.mark_sip_event(self, "SIP_RESPONSE", int(msg.status_code or 0), msg.reason)
            _LOGGER.debug("SIP RX %s %s from %s:%s", msg.status_code, msg.reason, addr[0], addr[1])
            # Only the first response releases the time reserved for other
            # addresses. Later provisionals must preserve the ringing policy
            # or the outstanding INVITE wait after CANCEL (RFC 3261, 9.1).
            if not self._received_provisional and not self._cancel_sent:
                transaction.reset_deadline(max(0.0, deadline - loop.time()))
            if msg.status_code is not None and 100 <= msg.status_code < 200:
                result = await self._handle_invite_provisional(exchange, transaction, msg, addr)
                if result is not None:
                    return result
                continue
            if msg.status_code and 200 <= msg.status_code < 300:
                return await self._handle_invite_success(exchange, msg)
            if msg.status_code in {401, 407} and self.password:
                try:
                    async with asyncio.timeout_at(transaction.deadline):
                        error = await self._retry_initial_authentication(exchange, msg, addr, auth_challenges)
                except TimeoutError:
                    return "timeout"
                if error is not None:
                    return error
                if transaction.deadline is None:
                    deadline = loop.time() + timeout
                transaction = self._new_initial_transaction(max(0.0, deadline - loop.time()), exchange.request)
                self._received_provisional = False
                self._reliable_rseq.clear()
                continue
            if msg.status_code and msg.status_code >= 300:
                if msg.status_code == 302:
                    self.last_redirect_contacts = tuple(msg.header_values("Contact"))
                self._send_invite_error_ack(msg, addr[0], addr[1])
                try:
                    async with asyncio.timeout_at(transaction.deadline):
                        retry = await self._retry_initial_options_profile(exchange, msg)
                        if retry is None:
                            retry = await self._retry_invite_after(
                                msg, remote_host=exchange.host, remote_sip_port=exchange.port)
                except TimeoutError:
                    self._invite_transaction_active = False
                    return "timeout"
                except (ConnectionError, OSError, RuntimeError, InviteSizeError) as err:
                    return self._transport_failure(err, exchange.target, exchange.host, exchange.port)
                if retry is not None:
                    exchange.request = retry
                    self._warn_large_udp_invite(retry, self._invite_cseq)
                    if transaction.deadline is None:
                        deadline = loop.time() + timeout
                        transaction.reset_deadline(timeout)
                    transaction.restart_retransmissions()
                    self._reliable_rseq.clear()
                    continue
                self._invite_transaction_active = False
                if self._cancel_requested or self._closing or self._closed:
                    return "cancelled"
                if msg.status_code == 488:
                    plan = self.audio_offer_plan
                    audio = ", ".join(f"{fmt.encoding}/{fmt.sample_rate}" for fmt in plan.formats) if plan else ""
                    _LOGGER.warning(
                        "Peer rejected initial INVITE (SIP 488). Audio offered: %s. Video offered: %s. "
                        "Contact OPTIONS profile applied: %s. Transport: %s, %d bytes, call_id=%s",
                        audio or "no initial audio offer", b"m=video " in self._pending_invite_body,
                        self._options_restriction_active, self.signaling_transport,
                        len(exchange.request), self.dialog_ids.call_id,
                    )
                return _sip_decline_reason(msg) or sip.sip_failure_reason(msg.status_code)


    def _retire_unanswered_invite(self, transaction: SipClientTransaction) -> bool:
        """Publish the initial timeout once, even if Dial cancelled at the same deadline."""
        progress = self._invite_progress
        if (progress is None or progress.done() or self.invite_sent_at is None
                or self._closing or not self._has_signaling_path()):
            return False
        cancelled = self._cancel_requested
        if not self._received_provisional:
            remaining = self.invite_sent_at + SIP_TIMER_B - asyncio.get_running_loop().time()
            if remaining <= 0:
                return False
            transaction.reset_deadline(remaining)
        elif cancelled:
            # An earlier CANCEL already spent its own Timer F.
            return False
        if not self.request_cancel():
            return False
        progress.set_result("cancelled" if cancelled else "timeout")
        return True


    @property
    def retiring_initial_invite(self) -> asyncio.Task[str] | None:
        """Return the existing wire owner only for an abandoned initial offer."""
        owner, progress = self._invite_task, self._invite_progress
        if (not self._cancel_requested or self.invite_sent_at is None or owner is None or owner.done()
                or progress is None or progress.cancelled()
                or progress.done() and progress.result() not in {"timeout", "cancelled"}):
            return None
        return owner


    async def wait_for_final(self, timeout: float | None = None) -> str:
        """Await the final result from the sole INVITE transaction owner."""

        if self._closing or self._closed:
            return "cancelled"
        if self.dialog is not None and self.retiring_initial_invite is None:
            return "in_call"
        task = self._invite_task
        if task is None:
            raise RuntimeError("no INVITE transaction owner is active")
        transaction = self._invite_transaction
        if transaction is not None and timeout is not None and not self._cancel_requested:
            transaction.reset_deadline(timeout)
        try:
            # A concurrent waiter observes the same application deadline as
            # invite(), even if the transaction still owes a final ACK.
            async with asyncio.timeout(timeout):
                progress = self._invite_progress
                if progress is not None:
                    initial = await asyncio.shield(progress)
                    if initial in {"timeout", "cancelled"}:
                        return initial
                return await asyncio.shield(task)
        except TimeoutError:
            self.request_cancel()
            return "timeout"
        except asyncio.CancelledError:
            self.request_cancel()
            raise


    def _send_invite_error_ack(
        self,
        msg: sip.SipMessage,
        host: str,
        port: int,
        *,
        request_uri: str = "",
        local_uri: str = "",
        remote_uri: str = "",
        route_set: tuple[str, ...] = (),
        cseq: int | None = None,
        branch: str = "",
    ) -> None:
        if not self._has_signaling_path():
            return
        request_uri = request_uri or self._pending_request_uri
        local_uri = local_uri or self._pending_local_uri
        remote_uri = remote_uri or self._pending_remote_uri
        if not request_uri or not local_uri or not remote_uri:
            return
        try:
            routing = sip.dialog_request_routing(
                request_uri,
                route_set or self._preloaded_route_set(),
            )
        except (TypeError, ValueError, sip.SipError):
            return
        ack_ids = sip.SipDialogIds(
            call_id=self.dialog_ids.call_id,
            local_tag=self.dialog_ids.local_tag,
            remote_tag=sip.extract_tag(msg.header("To")),
            cseq=self._invite_cseq if cseq is None else int(cseq),
            branch=branch or self.dialog_ids.branch,
        )
        headers = sip.dialog_headers(
            request_uri=routing.request_uri,
            local_uri=local_uri,
            remote_uri=remote_uri,
            dialog=ack_ids,
            method="ACK",
            contact_uri=self._pending_contact_uri or local_uri,
            transport=self.signaling_transport,
            via_sent_by=(self.advertised_ip, self.local_sip_port),
            local_display_name=self.local_name,
            remote_display_name=sip.name_addr_display_name(msg.header("To")),
        )
        headers.extend(("Route", value) for value in routing.route_headers)
        raw = sip.build_request("ACK", routing.request_uri, headers, b"")
        if not self._send_dialog_request(raw, host, int(port)):
            _LOGGER.warning("SIP TX ACK final INVITE error dropped: signaling path unavailable")
            return
        sequence = sip.parse_cseq(msg.header("CSeq"))
        key = (sequence.number, sip.parse_via(msg.header("Via")).branch)
        self._completed_invite_acks[key] = (raw, host, int(port), msg.status_code,
            sip.extract_tag(msg.header("To")), asyncio.get_running_loop().time() + SIP_TIMER_B)
        while len(self._completed_invite_acks) > 8:
            self._completed_invite_acks.pop(next(iter(self._completed_invite_acks)))
        sip.mark_sip_event(self, "ACK")
        _LOGGER.debug("SIP TX ACK final INVITE error %s:%s", host, port)


    def request_cancel(self) -> bool:
        """Request cancellation by the coroutine that owns the INVITE transaction."""
        if (
            not self._invite_transaction_active
            or not self._pending_request_uri
        ):
            _LOGGER.debug(
                "SIP CANCEL skipped: no active INVITE call_id=%s transport=%s pending_uri=%s",
                self.dialog_ids.call_id,
                self.signaling_transport,
                bool(self._pending_request_uri),
            )
            return False
        self._cancel_requested = True
        self._invite_abort_event.set()
        if self._received_provisional:
            return self._send_cancel()
        return True


    def _send_cancel(self) -> bool:
        """Send CANCEL after the INVITE has entered the proceeding state."""
        if self._cancel_sent:
            return True
        cancel_ids = sip.SipDialogIds(
            call_id=self.dialog_ids.call_id,
            local_tag=self.dialog_ids.local_tag,
            remote_tag="",
            cseq=self._invite_cseq,
            branch=self.dialog_ids.branch,
        )
        routing = sip.dialog_request_routing(
            self._pending_request_uri,
            self._preloaded_route_set(),
        )
        headers = sip.dialog_headers(
            request_uri=routing.request_uri,
            local_uri=self._pending_local_uri,
            remote_uri=self._pending_remote_uri,
            dialog=cancel_ids,
            method="CANCEL",
            contact_uri=self._pending_contact_uri or self._pending_local_uri,
            transport=self.signaling_transport,
            via_sent_by=(self.advertised_ip, self.local_sip_port),
            local_display_name=self.local_name,
            remote_display_name=self._pending_target_display,
        )
        headers.extend(("Route", value) for value in routing.route_headers)
        if self.cancel_reason == "answered_elsewhere":
            headers.append(("Reason", 'SIP;cause=200;text="Call completed elsewhere"'))
        raw = sip.build_request("CANCEL", routing.request_uri, headers, b"")
        if not self._send_dialog_request(raw, self._pending_remote_host, self._pending_remote_sip_port):
            _LOGGER.warning("SIP TX CANCEL dropped: signaling path unavailable")
            return False
        self._cancel_sent = True
        self._pending_cancel_request = raw
        self._cancel_transaction = SipClientTransaction(
            transport=self.signaling_transport, timeout=SIP_TIMER_F, t1=SIP_T1, t2=SIP_T2,
        )
        if self._invite_transaction is not None:
            self._invite_transaction.reset_deadline(SIP_TIMER_F)
            self._invite_transaction.wake_reader()
        sip.mark_sip_event(self, "CANCEL")
        _LOGGER.debug("SIP TX CANCEL %s:%s", self._pending_remote_host, self._pending_remote_sip_port)
        return True


    def cancel(self) -> bool:
        """Cancel now, or defer until the INVITE receives a provisional response."""
        sent_or_deferred = self.request_cancel()
        if sent_or_deferred and not self._received_provisional:
            _LOGGER.debug("SIP CANCEL deferred until provisional call_id=%s", self.dialog_ids.call_id)
        return sent_or_deferred
