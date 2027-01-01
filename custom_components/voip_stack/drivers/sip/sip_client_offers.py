# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SipLocalOffers: operations on the SIP client's single owned state."""

from __future__ import annotations

from ...core.media import negotiator as media_negotiator

import asyncio
from dataclasses import replace
from typing import TypedDict
from ...core.audio_capabilities import HA_AUDIO_CAPABILITIES
from ...core.rtp_payload_map import PayloadConflict, PayloadMap
from ...core.media.local_offer import LocalOfferBlock, LocalOfferExchange, LocalOfferOutcome, LocalOfferStatus
from ...core import sdp, sip
from ...core.sip_auth import DigestChallengeTracker, SipDigestCredentials
from ...core.sip_reliable import next_reliable_provisional, requires_prack
from ...core.sip_dialog import PreparedDialogIdentity, build_dialog_request
from ...core.sip_invite_size import InviteSizeError
import logging

from .sip_client_types import SipDialog, dialog_audio_fields
from .caller_icons import icon_identity
from .media_address import MediaAddressError, async_normalize_media_contract
from .reinvite_request import finalize_reinvite, local_hold_answer


_LOGGER = logging.getLogger(__name__)

class _InviteResponseRoute(TypedDict):
    """Wire addresses shared by the new dialog and any ACK/BYE settling it."""

    remote_host: str
    remote_sip_port: int
    local_uri: str
    remote_uri: str
    remote_target_uri: str
    remote_tag: str
    route_set: tuple[str, ...]


class SipLocalOffers:
    """Use the existing client reader, writer, locks and dialog state."""

    async def async_prepare_video_reinvite(
        self,
        *,
        local_video_rtp_port: int,
        video_formats: tuple[sdp.RtpVideoFormat, ...],
        video_direction: str = "sendrecv",
        video_direction_only: bool = False,
        timeout: float = 8.0,
        offer_template: str | None = None,
        expected_dialog: SipDialog | None = None,
        media_sockets: dict | None = None,
        _restore_media_endpoints: dict | None = None,
        session_refresh: bool = False,
        extra_headers: tuple[tuple[str, str], ...] = (),
        response_callback=None,
    ) -> SipDialog | None:
        """Compatibility adapter for the shared typed local-offer result."""
        outcome = await self.async_prepare_local_offer(
            local_video_rtp_port=local_video_rtp_port, video_formats=video_formats,
            video_direction=video_direction, timeout=timeout,
            video_direction_only=video_direction_only,
            offer_template=offer_template, expected_dialog=expected_dialog,
            media_sockets=media_sockets, _restore_media_endpoints=_restore_media_endpoints,
            session_refresh=session_refresh, extra_headers=extra_headers,
            response_callback=response_callback,
        )
        return outcome.candidate


    async def async_prepare_local_offer(
        self,
        *,
        local_video_rtp_port: int,
        video_formats: tuple[sdp.RtpVideoFormat, ...],
        video_direction: str = "sendrecv",
        video_direction_only: bool = False,
        timeout: float = 8.0,
        offer_template: str | None = None,
        expected_dialog: SipDialog | None = None,
        media_sockets: dict | None = None,
        _restore_media_endpoints: dict | None = None,
        session_refresh: bool = False,
        local_hold: bool = False,
        extra_headers: tuple[tuple[str, str], ...] = (),
        response_callback=None,
    ) -> LocalOfferOutcome[SipDialog]:
        """Prepare one complete accepted contract under the shared outcome rules."""

        exchange = LocalOfferExchange[SipDialog](previous=expected_dialog or self.dialog)
        accepted_fallback = None
        accepted_dialog = None
        accepted_target = ""

        def settle(candidate=None, *, retain_accepted=True):
            if (candidate is None and retain_accepted and accepted_fallback is not None
                    and self.dialog is exchange.previous
                    and exchange.sip_status >= 300 and exchange.sip_status not in {408, 481}):
                # A declined optional retry cannot undo the preceding 2xx.
                # Hand its complete audio/video generation to the media owner.
                self._prepared_reinvite = accepted_fallback
                candidate = accepted_fallback[1]
                exchange.reason = "Optional retry declined; preceding accepted media remains authoritative"
            exchange.candidate = candidate
            outcome = exchange.settle(self.dialog)
            if (outcome.status is LocalOfferStatus.DIALOG_ENDED
                    and exchange.previous is not None and self.dialog is exchange.previous):
                remote = accepted_dialog or exchange.previous
                self._start_bye_request_transaction(
                    remote.remote_host, remote.remote_sip_port,
                    accepted_target or remote.remote_target_uri or remote.remote_uri,
                    remote.local_uri, remote.remote_uri, route_set=remote.route_set,
                )
                self._prepared_reinvite = None
                self.dialog = None
            return outcome

        deadline = asyncio.get_running_loop().time() + timeout
        try:
            await asyncio.wait_for(self._local_offer_lock.acquire(), timeout=timeout)
        except TimeoutError:
            exchange.blocked_by = LocalOfferBlock.BUSY
            return settle()
        try:
            current = self.dialog
            offered_video = tuple(video_formats)
            if video_direction_only and current is not None:
                try:
                    offered_video = sdp.video_direction_change_formats(
                        offer_template or current.local_sdp_body,
                        current.recv_video_format,
                        fallback=offered_video,
                    )
                except sdp.SdpError:
                    _LOGGER.exception("SIP direction-only video offer has no committed local format")
                    exchange.blocked_by = LocalOfferBlock.INVALID_OFFER
                    return settle()
            local_video_port = int(local_video_rtp_port)
            removing_video = local_video_port == 0
            if not removing_video:
                offered_video = self.codec_policy.video_formats(offered_video)
            if (
                current is None
                or (expected_dialog is not None and current is not expected_dialog)
            ):
                return settle()
            if self._closing or self._closed:
                exchange.blocked_by = LocalOfferBlock.CLOSING
                return settle()
            if self._prepared_reinvite is not None:
                exchange.blocked_by = LocalOfferBlock.BUSY
                return settle()
            if (not offered_video and not session_refresh) or local_video_port < 0:
                exchange.blocked_by = LocalOfferBlock.INVALID_OFFER
                return settle()
            if removing_video and current.video_format is None and not session_refresh:
                exchange.blocked_by = LocalOfferBlock.NO_CHANGE
                return settle()
            exchange.previous = current
            if current._local_media_endpoints is None:
                current._local_media_endpoints = dict(self.media_endpoints)
            mapped_endpoints = (self.media_endpoints if _restore_media_endpoints is None
                                else _restore_media_endpoints)
            if mapped_endpoints and local_video_port > 0:
                previous_endpoint = mapped_endpoints.get("video")
                if previous_endpoint is None or previous_endpoint.local_port != local_video_port:
                    if media_sockets is None or self.discover_media_sockets is None:
                        exchange.blocked_by = LocalOfferBlock.MEDIA_UNAVAILABLE
                        return settle()
                    if set(media_sockets) != {"video", "video_rtcp"} or media_sockets["video"].getsockname()[1] != local_video_port:
                        exchange.blocked_by = LocalOfferBlock.MEDIA_UNAVAILABLE
                        return settle()
                    try:
                        async with asyncio.timeout(min(3, max(0, deadline - asyncio.get_running_loop().time()))):
                            additional = await self.discover_media_sockets(media_sockets)
                    except (OSError, ValueError, TimeoutError):
                        exchange.blocked_by = LocalOfferBlock.MEDIA_UNAVAILABLE
                        return settle()
                    mapped_endpoints = {**mapped_endpoints, **additional}
            fallback_target = ""
            imageattr_round = 0
            challenges = DigestChallengeTracker()
            pending_auth = {}
            credentials = SipDigestCredentials(self.username, self.password, self.auth_username)
            request = None
            for _attempt in range(4):
                try:
                    session_id = int(
                        current.local_sdp_session_id or self._sdp_session_id
                    )
                    base_version = int(current.local_sdp_session_version) + imageattr_round
                    offer = (offer_template or current.local_sdp_body) if session_refresh else sdp.build_video_reoffer(
                        offer_template or current.local_sdp_body, video_port=local_video_port,
                        video_formats=offered_video, video_direction="inactive" if removing_video else video_direction)
                    offer = self._advertise_media(offer, mapped_endpoints)
                    offer, session_version = sdp.version_local_description(
                        current.local_sdp_body, offer, session_id, base_version,
                    )
                    request = build_dialog_request(
                        "INVITE",
                        call_id=self.dialog_ids.call_id,
                        local_tag=self.dialog_ids.local_tag,
                        remote_tag=self.dialog_ids.remote_tag,
                        cseq=self._next_dialog_cseq(),
                        local_uri=current.local_uri,
                        remote_uri=current.remote_uri,
                        remote_target_uri=(
                            fallback_target or current.remote_target_uri or current.remote_uri
                        ),
                        route_set=current.route_set,
                        contact_uri=self._dialog_contact_uri() or current.local_uri,
                        transport=self.signaling_transport,
                        via_sent_by=(self.advertised_ip, self.local_sip_port),
                        local_display_name=self.local_name,
                        remote_display_name=self._dialog_remote_display_name,
                        extra_headers=extra_headers,
                        content_type="application/sdp",
                        body=offer.encode(),
                    )
                    pending_auth = {key: (challenge, count + 1)
                                    for key, (challenge, count) in pending_auth.items()}

                    request, offer, session_version = finalize_reinvite(
                        request, offer, session_version, previous=current.local_sdp_body,
                        session_id=session_id, base_version=base_version,
                        udp_policy=self._effective_invite_size_policy() if self.signaling_transport == "UDP" else None,
                        credentials=credentials, challenges=pending_auth,
                    )
                    next_host, next_port = self._dialog_next_hop(
                        request.routing,
                        current.remote_host,
                        current.remote_sip_port,
                    )
                except InviteSizeError as error:
                    exchange.blocked_by = LocalOfferBlock.TRANSPORT_UNAVAILABLE
                    exchange.reason = str(error)
                    _LOGGER.debug("SIP re-INVITE not sent: %s", error)
                    return settle()
                except (TypeError, ValueError, sdp.SdpError, sip.SipError):
                    _LOGGER.exception(
                        "SIP local video re-INVITE could not be prepared call_id=%s",
                        self.dialog_ids.call_id,
                    )
                    exchange.blocked_by = LocalOfferBlock.INVALID_OFFER
                    return settle()

                try:
                    await asyncio.wait_for(self._dialog_request_lock.acquire(), timeout=max(0, deadline - asyncio.get_running_loop().time()))
                except TimeoutError:
                    exchange.blocked_by = LocalOfferBlock.BUSY
                    return settle()
                try:
                    if self.dialog is not current:
                        return settle()
                    _LOGGER.debug(
                        "SIP TX re-INVITE call_id=%s offered=[%s]",
                        self.dialog_ids.call_id,
                        ", ".join(sdp.offered_media_descriptions(offer)),
                    )
                    early_candidate: SipDialog | None = None
                    early_reliable = False
                    final_addr = (next_host, next_port)

                    def candidate_from_answer(message: sip.SipMessage):
                        if local_hold or session_refresh:
                            message = local_hold_answer(offer, message)
                        return self._dialog_candidate_from_answer(
                            current, offer, message, local_video_rtp_port=local_video_port,
                            offered_video_formats=offered_video,
                            video_direction="inactive" if removing_video else video_direction,
                            session_version=session_version,
                        )

                    def prepared_reinvite(candidate: SipDialog):
                        return (
                            current, candidate, offered_video if candidate.video_format is not None else (),
                            video_direction if candidate.video_format is not None else "inactive", mapped_endpoints,
                        )

                    async def handle_provisional(message, addr) -> None:
                        nonlocal early_candidate, early_reliable, accepted_dialog, accepted_fallback
                        reliable = requires_prack(message)
                        if reliable and next_reliable_provisional(message, self._reliable_rseq) is None:
                            return
                        status = int(message.status_code or 0)
                        self.last_sip_status_code = status
                        self.last_sip_reason = message.reason
                        if not await self._ack_reliable_provisional(
                            message, addr, process_early_media=False,
                            timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
                        ):
                            raise ConnectionAbortedError("provisional_rejected")
                        if message.body and not early_reliable:
                            early_candidate = candidate_from_answer(message)
                            if early_candidate is not None:
                                try:
                                    early_candidate = await async_normalize_media_contract(
                                        early_candidate, timeout=max(0, deadline - asyncio.get_running_loop().time()))
                                except MediaAddressError:
                                    early_candidate = None
                            if early_candidate is None or self._closing or self._closed:
                                raise ConnectionAbortedError("invalid_early_answer")
                            if reliable:
                                # Provisional responses do not refresh a confirmed
                                # dialog's target. The final2xx does that separately.
                                early_candidate = replace(early_candidate, remote_target_uri=current.remote_target_uri)
                                early_reliable = True
                                exchange.accepted_answer = True
                                accepted_dialog = early_candidate
                                accepted_fallback = prepared_reinvite(
                                    replace(early_candidate, imageattr_fallback_needed=False)
                                )

                    def capture_final(_message, addr) -> None:
                        nonlocal final_addr
                        final_addr = addr

                    try:
                        message = await self._run_built_dialog_request(
                            request, next_host, next_port, method="INVITE", timeout=max(0, deadline - asyncio.get_running_loop().time()),
                            active=lambda: self.dialog is current,
                            on_provisional=handle_provisional, on_final=capture_final,
                            on_sent=exchange.mark_sent,
                        )
                    except (ConnectionAbortedError, ConnectionError, OSError, sip.SipError, sdp.SdpError, ValueError) as error:
                        exchange.reason = str(error)
                        exchange.blocked_by = LocalOfferBlock.TRANSPORT_UNAVAILABLE
                        return settle()
                    if message is not None:
                        exchange.received(int(message.status_code or 0), message.reason)
                    if response_callback is not None:
                        response_callback(message)
                    if message is None:
                        exchange.reason = "Request Timeout" if exchange.sent else "Offer not sent"
                        exchange.blocked_by = LocalOfferBlock.TRANSPORT_UNAVAILABLE
                        return settle()
                    addr = final_addr
                    status = int(message.status_code or 0)
                    self.last_sip_status_code = status
                    self.last_sip_reason = message.reason
                    if 200 <= status < 300:
                        try:
                            accepted_target = sip.contact_target_uri(message) or current.remote_target_uri or current.remote_uri
                        except (TypeError, ValueError, sip.SipError):
                            accepted_target = current.remote_target_uri or current.remote_uri
                        candidate = early_candidate
                        if message.body and not early_reliable:
                            candidate = candidate_from_answer(message)
                        if candidate is not None:
                            candidate = replace(candidate, remote_target_uri=accepted_target)
                            try:
                                candidate = await async_normalize_media_contract(
                                    candidate, timeout=max(0, deadline - asyncio.get_running_loop().time()))
                            except MediaAddressError:
                                candidate = None
                        if candidate is not None:
                            accepted_dialog = candidate
                        if self._closing or self._closed:
                            candidate = None
                        remote_tag = sip.extract_tag(message.header("To"))
                        ack_target = accepted_target
                        try:
                            async with asyncio.timeout_at(deadline):
                                signaling = await self._prepare_dialog_signaling_target(ack_target, current.route_set)
                        except (OSError, RuntimeError, TimeoutError, sip.SipError):
                            exchange.reason = "Accepted answer signaling target is unusable"
                            return settle()
                        if self.dialog is not current:
                            return settle()
                        self._commit_dialog_signaling_target(signaling)
                        acked = self._send_ack(
                            current.remote_host,
                            current.remote_sip_port,
                            ack_target,
                            current.local_uri,
                            current.remote_uri,
                            route_set=current.route_set,
                            cseq=request.ids.cseq,
                            remote_tag=remote_tag,
                        )
                        if candidate is None or not acked:
                            exchange.reason = "Accepted answer cannot be applied" if candidate is None else "ACK failed"
                            return settle()
                        if candidate.imageattr_fallback_needed and imageattr_round == 0:
                            accepted_fallback = prepared_reinvite(replace(candidate, imageattr_fallback_needed=False))
                            imageattr_round += 1
                            offered_video = sdp.remove_image_attributes(offered_video)
                            offer_template = sdp.remove_image_attributes(offer)
                            fallback_target = candidate.remote_target_uri
                            continue
                        self._prepared_reinvite = prepared_reinvite(candidate)
                        return settle(candidate)
                    self._send_invite_error_ack(
                        message,
                        addr[0],
                        addr[1],
                        request_uri=request.routing.request_uri,
                        local_uri=current.local_uri,
                        remote_uri=current.remote_uri,
                        route_set=current.route_set,
                        cseq=request.ids.cseq,
                        branch=request.ids.branch,
                    )
                    if status in {401, 407} and self.password:
                        header = "Proxy-Authorization" if status == 407 else "Authorization"
                        try:
                            challenge = challenges.claim(header, message.header_values(
                                "Proxy-Authenticate" if status == 407 else "WWW-Authenticate"))
                        except ValueError:
                            return settle()
                        pending_auth[header] = (challenge, 0)
                        continue
                    return settle()
                finally:
                    self._dialog_request_lock.release()
            return settle()
        finally:
            if exchange.outcome is None:
                # Cancellation or a transport exception after sending an offer
                # must not revive a possibly replaced remote contract.
                settle(retain_accepted=False)
            self._local_offer_lock.release()


    def prepared_reinvite_identity(self, candidate: SipDialog) -> PreparedDialogIdentity | None:
        """Expose the exact baseline, including while its owner is closing.

        Commit independently rejects closing owners. Keeping their identity
        available lets callers retire an accepted offer instead of orphaning it.
        """
        prepared = self._prepared_reinvite
        if (prepared is None or prepared[1] is not candidate
                or self.dialog is not prepared[0]):
            return None
        return PreparedDialogIdentity(self, prepared[0], candidate)


    def commit_prepared_reinvite(
        self,
        previous: SipDialog,
        candidate: SipDialog,
    ) -> bool:
        """Publish exactly the staged dialog generation."""

        prepared = self._prepared_reinvite
        if (
            prepared is None
            or prepared[0] is not previous
            or prepared[1] is not candidate
            or self.dialog is not previous
            or self._closing
            or self._closed
        ):
            return False
        self.dialog = candidate
        self.video_formats = prepared[2]
        if candidate.video_format is not None:
            self.video_offer_formats = tuple(dict.fromkeys((*self.video_offer_formats, *prepared[2])))
        self.video_format = candidate.video_format
        self.video_direction = prepared[3]
        self.local_video_rtp_port = candidate.local_video_rtp_port
        self.generic_video_relay = candidate.video_format is not None
        self.media_endpoints = prepared[4]
        if candidate.video_format is None:
            self.media_endpoints = {key: value for key, value in self.media_endpoints.items()
                                    if key not in {"video", "video_rtcp"}}
        candidate._local_media_endpoints = dict(self.media_endpoints)
        self._prepared_reinvite = None
        return True


    async def restore_prepared_reinvite(self, previous: SipDialog, candidate: SipDialog,
                                       *, video_offer_formats=None,
                                       commit: bool = True) -> SipDialog | None:
        """Compensate a remotely accepted offer while its dialog is still ours."""
        if self.dialog is previous:
            if not self.commit_prepared_reinvite(previous, candidate):
                return None
        elif self.dialog is not candidate:
            return None
        formats = sdp.offered_video_formats(previous.local_sdp_body) or tuple(
            item for item in (previous.video_format, candidate.video_format) if item is not None)
        if video_offer_formats is not None:
            formats = video_offer_formats(formats)
        # Compensation cannot grant receive consent revoked by a newer user
        # intent. Direction conversion remains in the common SDP policy.
        restore_direction = sdp.constrained_video_direction(
            sdp.local_direction_for_remote(previous.local_video_direction or "inactive"),
            allow_send=True, allow_receive=self.video_receive_allowed,
        )
        restored = await self.async_prepare_video_reinvite(
            local_video_rtp_port=previous.local_video_rtp_port if previous.video_format else 0,
            video_formats=tuple(formats),
            video_direction=restore_direction,
            offer_template=sdp.compensation_offer_template(previous.local_sdp_body, candidate.local_sdp_body),
            expected_dialog=candidate,
            _restore_media_endpoints=previous._local_media_endpoints,
            session_refresh=not bool(formats),
        )
        if restored is not None:
            if not commit or self.commit_prepared_reinvite(candidate, restored):
                return restored
        if self.dialog is candidate:
            await self.terminate(timeout=1.5)
        return None


    def abort_prepared_reinvite(
        self,
        previous: SipDialog,
        candidate: SipDialog,
    ) -> None:
        """Terminate a destination that accepted video after source rollback."""

        prepared = self._prepared_reinvite
        if (
            (prepared is None or prepared[0] is not previous or prepared[1] is not candidate)
            and self.dialog is not candidate
        ):
            return
        self._prepared_reinvite = None
        self._start_bye_request_transaction(
            candidate.remote_host,
            candidate.remote_sip_port,
            candidate.remote_target_uri or candidate.remote_uri,
            candidate.local_uri,
            candidate.remote_uri,
            route_set=candidate.route_set,
        )
        self.dialog = None


    async def _commit_200_ok(
        self,
        msg: sip.SipMessage,
        target: str,
        remote_host: str,
        remote_sip_port: int,
        request_uri: str,
        local_uri: str,
        remote_uri: str,
        *,
        provisional: bool = False,
    ) -> bool:
        if not provisional:
            self._invite_transaction_active = False
        if not request_uri:
            request_uri = str(sip.SipUri(target or "voip", remote_host, remote_sip_port))
        transport_param = (("transport", self.signaling_transport.lower()),)
        if not local_uri:
            local_uri = str(
                sip.SipUri(
                    self.local_uri_user,
                    self.advertised_ip,
                    self.local_sip_port,
                    params=transport_param,
                )
            )
        # The dialog remote URI comes from the accepted To, independently of
        # the Request-URI and the Contact used for subsequent routing.
        try:
            remote_uri = str(sip.parse_sip_uri(msg.header("To")))
        except (TypeError, ValueError, sip.SipError):
            return False
        remote_target_uri = request_uri
        try:
            contact_target = sip.contact_target_uri(msg)
        except (TypeError, ValueError, sip.SipError):
            _LOGGER.debug(
                "SIP 200 OK has invalid Contact; retaining original remote target"
            )
        else:
            if contact_target:
                remote_target_uri = contact_target
        response_display = sip.name_addr_display_name(msg.header("To"))
        self._dialog_remote_display_name = response_display
        self.connected_party = next(
            (
                identity
                for identity in (
                    response_display,
                    self._pending_target_display,
                    sip.name_addr_identity(msg.header("To")),
                )
                if identity
            ),
            str(target or "").strip(),
        )
        try:
            route_set = sip.record_route_set(msg, reverse=True)
        except (TypeError, ValueError, sip.SipError):
            route_set = self._preloaded_route_set()
            _LOGGER.debug(
                "SIP 200 OK has invalid Record-Route; retaining configured route"
            )
        else:
            route_set = route_set or self._preloaded_route_set()
        remote_tag = sip.extract_tag(msg.header("To"))
        if not remote_tag:
            return False
        route = _InviteResponseRoute(
            remote_host=remote_host, remote_sip_port=int(remote_sip_port),
            local_uri=local_uri, remote_uri=remote_uri, remote_tag=remote_tag,
            remote_target_uri=remote_target_uri, route_set=route_set,
        )

        def ack(body: bytes = b"") -> bool:
            if self.accept_trunk_icons:
                self.connected_icon_uri = sip.call_info_icon(msg) if icon_identity(msg, "To") else ""
            return self._send_ack(remote_host, int(remote_sip_port), remote_target_uri,
                                  local_uri, remote_uri, route_set=route_set, body=body)

        def reject() -> bool:
            if not provisional:
                self._reject_confirmed_dialog(**route)
            return False

        if (not provisional and not msg.body
                and (candidate := self.early_dialogs.get(remote_tag)) is not None):
            candidate.remote_target_uri = remote_target_uri
            candidate.remote_uri = remote_uri
            candidate.route_set = route_set
            self.dialog_ids.remote_tag = remote_tag
            self.dialog = candidate
            if self._initial_delayed_offer:
                self._local_sdp_body = candidate.local_sdp_body
            self.early_dialogs.clear()
            return ack()
        if self._closing or self._closed:
            return reject()
        expected_dialog = self.dialog
        delayed = self._initial_delayed_offer and (
            not provisional or "100rel" in sip.option_tags(msg, "Require")
        )
        answer = ""
        if delayed:
            if (not msg.body or msg.header("Content-Type").split(";", 1)[0].strip().lower()
                    != "application/sdp"):
                return reject()
            seed = self.early_dialogs.get(remote_tag) or SipDialog(
                target=target, **route,
                signaling_host=self._signaling_target(remote_host, remote_sip_port)[0],
                remote_rtp_host="", remote_rtp_port=0, local_rtp_port=self.local_rtp_port,
                call_id=self.dialog_ids.call_id, send_format=self.supported_send_formats[0],
                recv_format=self.supported_recv_formats[0], local_sdp_session_id=self._sdp_session_id,
                audio_rtcp_min_interval=self.audio_rtcp_min_interval,
            )
            prepared = self._answer_remote_offer(msg, current=seed)
            if prepared is None:
                return reject()
            candidate, answer = prepared
        else:
            try:
                candidate = self._initial_answer_dialog(msg, target, route)
            except PayloadConflict as error:
                _LOGGER.debug("SIP answer payload lifetime conflict: %s", error)
                return reject()
            if candidate is None:
                return reject()

        try:
            candidate = await async_normalize_media_contract(candidate)
        except asyncio.CancelledError:
            reject()
            raise
        except MediaAddressError:
            return reject()
        if self._closing or self._closed or self.dialog is not expected_dialog:
            return reject()
        if delayed:
            candidate.peer_supports_from_change = sip.supports_option(msg, "from-change")
        else:
            _LOGGER.debug(
                "SIP %s media selected call_id=%s tx=%s rx=%s answer=[%s]",
                "provisional" if provisional else "200 OK", self.dialog_ids.call_id,
                candidate.send_format.wire_token(), candidate.recv_format.wire_token(),
                ", ".join(sdp.offered_media_descriptions(msg.body)),
            )
        if provisional:
            self.early_dialogs[remote_tag] = candidate
            return True

        self.dialog_ids.remote_tag = remote_tag
        self.dialog = candidate
        self.early_dialogs.clear()
        if delayed:
            self._local_sdp_body = answer
            return ack(answer.encode())
        if self._dialog_termination_task is not None and self._dialog_termination_task.done():
            self._dialog_termination_task = None
        ack()
        return True

    def _initial_answer_dialog(
        self, msg: sip.SipMessage, target: str, route: _InviteResponseRoute,
    ) -> SipDialog | None:
        """Build the negotiated initial dialog before its owner resolves and publishes it."""
        negotiation_error: Exception | None = None
        try:
            if (
                msg.body
                and msg.header("Content-Type").split(";", 1)[0].strip().lower()
                != "application/sdp"
            ):
                raise sdp.SdpError("SIP 200 OK body is not application/sdp")
            answer_document = sdp.SdpDocument.parse(msg.body)
            offer_document = (sdp.SdpDocument.parse(self._local_sdp_body)
                              if self._local_sdp_body else None)
            local_offer_direction = "sendrecv"
            unusable_video: set[int] = set()
            if self._local_sdp_body:
                sdp.validate_sdp_answer(
                    offer_document,
                    answer_document,
                    allow_omitted_trailing_media=True,
                    # The local video direction below intersects both peers.
                    allow_video_direction_capability=True,
                    unusable_video=unusable_video,
                )
                local_offer_direction = str(
                    sdp.parse_sdp(offer_document)["direction"]
                )
            selected_audio_contract = media_negotiator.apply_answer(
                offer_document,
                answer_document,
                self.supported_send_formats,
                self.supported_recv_formats,
                local_offer_direction=local_offer_direction,
                codec_policy=self.codec_policy,
                compatibility=self.audio_compatibility,
                evidence=self.audio_evidence,
                capabilities=HA_AUDIO_CAPABILITIES,
            )
            selected = media_negotiator.as_direction(selected_audio_contract, answer_document)
            if selected is not None and offer_document is None:
                selected = replace(selected, send_formats=())
        except Exception as err:
            selected = None
            negotiation_error = err
        if selected is None:
            try:
                offered = ", ".join(sdp.offered_media_descriptions(msg.body))
            except Exception as err:
                offered = f"unparseable SDP media: {err}"
            _LOGGER.debug(
                "SIP 200 OK rejected: no compatible answer media offered=[%s] error=%s",
                offered,
                negotiation_error or "none",
            )
            return None
        video_directional, imageattr_fallback = (
            self._video_answer_or_fallback(msg.body, self.video_formats)
            if self.video_formats and not unusable_video
            else (None, False)
        )
        if self.video_formats and video_directional is None and _LOGGER.isEnabledFor(logging.DEBUG):
            reason = "invalid video answer"
            if not unusable_video:
                formats = sdp.offered_video_formats(msg.body)
                reason = "peer declined video"
                if formats:
                    summary = ", ".join(f.wire_token() if f.encoding == "H264"
                                        else f"pt={f.payload_type}:{f.encoding}" for f in formats)
                    reason = f"no compatible video format in answer [{summary}]"
            _LOGGER.debug("SIP call_id=%s continuing with audio only: %s", self.dialog_ids.call_id, reason)
        video_answer = (
            video_directional.send if video_directional is not None else None
        )
        local_video_answer = (
            video_directional.recv if video_directional is not None else None
        )
        remote_video = sdp.parse_video_sdp(msg.body) if video_answer is not None else None
        session_timer: sip.SipSessionExpires | None = None
        if raw_session_timer := msg.header("Session-Expires"):
            try:
                session_timer = sip.parse_session_expires(raw_session_timer)
                if not session_timer.refresher:
                    raise sip.SipError("Session-Expires response lacks refresher")
            except sip.SipError:
                return None
        now = asyncio.get_running_loop().time() if session_timer else 0.0
        previous = self.early_dialogs.get(route["remote_tag"]) or self.dialog
        candidate = SipDialog(
            audio_offer_plan=self.audio_offer_plan,
            audio_compatibility=self.audio_compatibility,
            audio_evidence=self.revision_audio_evidence(),
            audio_rtcp_min_interval=self.audio_rtcp_min_interval,
            **dialog_audio_fields(selected, answer_document),
            target=target,
            peer_supports_update=any("UPDATE" in {token.strip().upper() for token in value.split(",")}
                                     for value in msg.header_values("Allow")),
            **route,
            signaling_host=self._signaling_target(route["remote_host"], route["remote_sip_port"])[0],
            local_rtp_port=self.local_rtp_port,
            call_id=self.dialog_ids.call_id,
            match_received_codec=self.match_received_codec,
            audio_payloads=previous.audio_payloads if previous is not None else PayloadMap(),
            video_payloads=previous.video_payloads if previous is not None else PayloadMap(),
            video_format=video_answer,
            local_video_format=local_video_answer,
            recv_video_formats=video_directional.recv_accept if video_directional is not None else (),
            send_video_formats=video_directional.send_accept if video_directional is not None else (),
            imageattr_fallback_needed=imageattr_fallback,
            remote_video_rtp_host=(str(remote_video["connection_ip"]) if remote_video else ""),
            remote_video_rtp_port=(int(remote_video["media_port"]) if remote_video else 0),
            remote_video_rtcp_host=(
                str(remote_video["rtcp_address"] or remote_video["connection_ip"])
                if remote_video
                else ""
            ),
            remote_video_rtcp_port=(
                int(remote_video["rtcp_port"] or int(remote_video["media_port"]) + 1)
                if remote_video
                else 0
            ),
            remote_video_rtcp_mux=False,
            remote_video_payload_types=(
                tuple(int(item) for item in remote_video["payload_order"])
                if remote_video
                else ()
            ),
            remote_video_connection_held=bool(
                remote_video and remote_video["connection_held"]
            ),
            local_video_rtp_port=(self.local_video_rtp_port if video_answer is not None else 0),
            local_video_direction=(
                sdp.constrained_video_direction(
                    video_answer.direction,
                    allow_send=(
                        self.video_direction in {"sendonly", "sendrecv"}
                        and (
                            self.generic_video_relay
                            or sdp.browser_video_send_supported(video_answer)
                        )
                        and not bool(
                            remote_video and remote_video["connection_held"]
                        )
                    ),
                    allow_receive=self.video_direction in {"recvonly", "sendrecv"},
                )
                if video_answer is not None
                else "inactive"
            ),
            local_sdp_session_id=self._sdp_session_id,
            local_sdp_session_version=0,
            local_sdp_body=self._local_sdp_body,
            peer_supports_from_change=sip.supports_option(msg, "from-change"),
            session_timer=sip.SipSessionTimer(),
        )
        candidate.session_timer.configure(session_timer, local_role="uac", now=now)
        return candidate
