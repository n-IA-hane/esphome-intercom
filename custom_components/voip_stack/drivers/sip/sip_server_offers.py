# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SipServerOffers: operations on the single SIP endpoint state."""

from __future__ import annotations

from ...core.media import negotiator as media_negotiator
from ...core.media_address import MediaDiscoveryError

import asyncio
from dataclasses import replace
from functools import partial
from ...core.audio_capabilities import HA_AUDIO_CAPABILITIES
from ...core.media.local_offer import LocalOfferBlock, LocalOfferExchange, LocalOfferOutcome, LocalOfferStatus
from ...core import sdp, sip
from ...core.sip_dialog import (
    AcceptedMediaCommitResult,
    apply_remote_offer_media,
    commit_accepted_media,
    notify_media_commit,
)
from ...core.sip_transaction import SIP_TIMER_F, SessionTimerDriver
from ...core.sip_reliable import next_reliable_provisional
from .audio_rtcp import remote_audio_rtcp_fields
from .reinvite_request import local_hold_answer
from .inbound_identity import identity_fields
from .media_address import async_normalize_media_contract, MediaAddressError
from ...core.task_cleanup import run_cleanup
from ...core.trace import trace_call
import logging

from .sip_server_state import (SipInvite, SipInviteResult, _ActiveDialog, _PendingDelayedOffer)
from ...pbx.plan.peer_media_profile import legacy_pcm_compatibility


_LOGGER = logging.getLogger(__name__)

class SipServerOffers:
    """Use the endpoint-owned flows, locks, transactions and dialog records."""

    enable_video_transcoding: bool = False

    async def async_prepare_video_reinvite(
        self,
        call_id: str,
        *,
        local_video_rtp_port: int,
        video_formats: tuple[sdp.RtpVideoFormat, ...],
        video_direction: str = "sendrecv",
        video_direction_only: bool = False,
        timeout: float = 8.0,
        session_refresh: bool = False,
        extra_headers: tuple[tuple[str, str], ...] = (),
        response_callback=None,
    ) -> SipInvite | None:
        """Compatibility adapter for the shared typed local-offer result."""
        outcome = await self.async_prepare_local_offer(
            call_id, local_video_rtp_port=local_video_rtp_port,
            video_formats=video_formats, video_direction=video_direction,
            video_direction_only=video_direction_only,
            timeout=timeout, session_refresh=session_refresh,
            extra_headers=extra_headers, response_callback=response_callback,
        )
        return outcome.candidate


    async def async_prepare_local_offer(
        self,
        call_id: str,
        *,
        local_video_rtp_port: int,
        video_formats: tuple[sdp.RtpVideoFormat, ...],
        video_direction: str = "sendrecv",
        video_direction_only: bool = False,
        timeout: float = 8.0,
        session_refresh: bool = False,
        local_hold: bool = False,
        extra_headers: tuple[tuple[str, str], ...] = (),
        response_callback=None,
        offer_template: str | None = None,
        expected_invite: SipInvite | None = None,
    ) -> LocalOfferOutcome[SipInvite]:
        """Prepare one complete accepted contract under the shared outcome rules."""

        dialog = self.active_dialogs.get(call_id)
        exchange = LocalOfferExchange[SipInvite](
            previous=expected_invite or (dialog.invite if dialog is not None else None),
        )

        async def settle(candidate=None):
            if exchange.outcome is not None:
                return exchange.outcome
            exchange.candidate = candidate
            active = self.active_dialogs.get(call_id)
            outcome = exchange.settle(active.invite if active is not None else None)
            if (outcome.status is LocalOfferStatus.DIALOG_ENDED
                    and dialog is not None and active is dialog
                    and dialog.invite is exchange.previous):
                async def retire_owned():
                    if (self.active_dialogs.get(call_id) is dialog
                            and dialog.invite is exchange.previous):
                        await self._terminate_dialog(call_id, "media_incompatible")
                        # The owner releases media on the first write. Settle the
                        # uncertain offer after the bounded BYE response wait.
                        await self._wait_for_bye_response(call_id, dialog)

                await run_cleanup(retire_owned, name="voip-sip-accepted-media-retire")
            return outcome
        if (
            dialog is None
            or dialog.invite is None
            or (expected_invite is not None and dialog.invite is not expected_invite)
        ):
            return await settle()
        if dialog.termination_task is not None:
            exchange.blocked_by = LocalOfferBlock.CLOSING
            return await settle()
        if (dialog.prepared_video_reinvite is not None or dialog.update_in_progress
                or dialog.local_offer_in_progress or dialog.media_lock.locked()):
            exchange.blocked_by = LocalOfferBlock.BUSY
            return await settle()
        if (not video_formats and not session_refresh) or int(local_video_rtp_port) < 0:
            exchange.blocked_by = LocalOfferBlock.INVALID_OFFER
            return await settle()
        previous = dialog.invite
        exchange.previous = previous
        deadline = asyncio.get_running_loop().time() + max(0.0, float(timeout))
        direction = (
            "inactive" if int(local_video_rtp_port) == 0 else video_direction
        )
        prepared = False
        dialog.local_offer_in_progress = True
        dialog.local_video_reinvite_status = 0
        dialog.local_video_reinvite_reason = ""
        try:
            current_local_sdp = self._local_description(dialog, offer_template or dialog.local_sdp_body or dialog.answer_sdp)
            if video_direction_only:
                video_formats = sdp.video_direction_change_formats(
                    current_local_sdp, previous.recv_video_format,
                    fallback=tuple(video_formats),
                )
            current_audio_formats = tuple(sdp.offered_pcm_formats(
                current_local_sdp, optional_mappings=(previous.audio_compatibility
                    or legacy_pcm_compatibility(previous.peer_profile == "dahua")).optional_mappings,
            ))
            if not current_audio_formats:
                exchange.blocked_by = LocalOfferBlock.INVALID_OFFER
                return await settle()
            offer = current_local_sdp if session_refresh else sdp.build_video_reoffer(
                current_local_sdp, video_port=int(local_video_rtp_port),
                video_formats=dialog.codec_policy.video_formats(tuple(video_formats)), video_direction=direction)
            if not session_refresh and previous.inbound_media is not None:
                if local_video_rtp_port:
                    await previous.inbound_media.prepare_video_offer()
                    if self.active_dialogs.get(call_id) is not dialog or dialog.invite is not previous:
                        return await settle()
                offer = self._local_description(dialog, offer)
            # Validate against the actual offer after policy and direction-only
            # selection, not the broader caller capability list.
            video_formats = tuple(sdp.offered_video_formats(offer))
            offer, next_version = sdp.version_local_description(
                dialog.local_sdp_body, offer, dialog.local_sdp_session_id,
                int(dialog.local_sdp_session_version),
            )
            early_candidate = None
            acknowledged = {}

            async def handle_provisional(message, _address):
                nonlocal early_candidate
                reliable = next_reliable_provisional(message, acknowledged)
                if reliable is None:
                    return
                prack = await self._send_dialog_request(
                    call_id, dialog, "PRACK", extra_headers=(("RAck", reliable.rack),),
                    timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
                    is_current=lambda: dialog.invite is previous,
                )
                if prack is None or not 200 <= int(prack.status_code or 0) < 300:
                    raise ConnectionAbortedError("Reliable provisional response was not acknowledged")
                acknowledged[reliable.key] = reliable.rseq
                if message.body and early_candidate is None:
                    early_candidate = await self._local_offer_answer_candidate(
                        call_id, dialog, previous, offer, message,
                        current_audio_formats=current_audio_formats,
                        local_video_rtp_port=local_video_rtp_port,
                        video_formats=video_formats, deadline=deadline, local_hold=local_hold or session_refresh,
                    )
                    if early_candidate is None:
                        raise sdp.SdpError("Reliable provisional answer cannot be applied")
                    exchange.accepted_answer = True

            try:
                async with asyncio.timeout_at(deadline):
                    response = await self._send_dialog_request(
                        call_id, dialog, "INVITE", body=offer.encode(),
                        content_type="application/sdp", extra_headers=extra_headers,
                        timeout=max(0.0, deadline - asyncio.get_running_loop().time()),
                        is_current=lambda: dialog.invite is previous,
                        on_sent=exchange.mark_sent, on_provisional=handle_provisional,
                    )
            except TimeoutError:
                response = None
                exchange.blocked_by = (LocalOfferBlock.BUSY
                    if not exchange.sent and dialog.update_lock.locked()
                    else LocalOfferBlock.TRANSPORT_UNAVAILABLE)
            if response is not None:
                exchange.received(int(response.status_code or 0), response.reason)
                if (200 <= int(response.status_code or 0) < 300
                        and self.active_dialogs.get(call_id) is dialog and dialog.invite is previous):
                    # A target refresh is already accepted even if its media
                    # answer proves unusable. ACK/BYE must reach that target.
                    remote_target = sip.contact_target_uri(response)
                    if remote_target:
                        dialog.remote_target_uri = remote_target
            else:
                exchange.reason = "Request Timeout" if exchange.sent else "Offer not sent"
                exchange.blocked_by = exchange.blocked_by or LocalOfferBlock.TRANSPORT_UNAVAILABLE
            if response_callback is not None:
                response_callback(response)
            dialog.local_video_reinvite_status = int(
                response.status_code or 0
            ) if response is not None else 408
            dialog.local_video_reinvite_reason = (
                str(response.reason or "") if response is not None else "Request Timeout"
            )
            if (response is None or int(response.status_code or 0) in {408, 481}
                    or (not 200 <= int(response.status_code or 0) < 300 and early_candidate is None)):
                if response is None or int(response.status_code or 0) in {408, 481}:
                    trace_call(_LOGGER, call_id, "SIP re-INVITE could not complete (SIP %s)",
                               dialog.local_video_reinvite_status, level=logging.WARNING)
                return await settle()
            candidate = early_candidate
            if candidate is None:
                candidate = await self._local_offer_answer_candidate(
                    call_id, dialog, previous, offer, response,
                    current_audio_formats=current_audio_formats,
                    local_video_rtp_port=local_video_rtp_port,
                    video_formats=video_formats, deadline=deadline, local_hold=local_hold or session_refresh,
                )
            if candidate is None:
                exchange.reason = "Accepted answer cannot be applied"
                return await settle()
            if self.active_dialogs.get(call_id) is not dialog or dialog.invite is not previous:
                return await settle()
            dialog.prepared_video_reinvite = (previous, candidate, offer)
            dialog.local_sdp_session_version = next_version
            prepared = True
            return await settle(candidate)
        except MediaDiscoveryError:
            # Discovery already logged which RTP or RTCP socket could not be mapped.
            exchange.blocked_by = LocalOfferBlock.TRANSPORT_UNAVAILABLE
            return await settle()
        except (TypeError, ValueError, sdp.SdpError, sip.SipError, ConnectionError, OSError):
            _LOGGER.exception(
                "SIP local video re-INVITE answer rejected call_id=%s",
                call_id,
            )
            exchange.blocked_by = LocalOfferBlock.INVALID_OFFER
            return await settle()
        finally:
            if exchange.outcome is None:
                await settle()
            if not prepared:
                dialog.local_offer_in_progress = False


    async def _local_offer_answer_candidate(
        self, call_id, dialog, previous, offer, response, *, current_audio_formats,
        local_video_rtp_port, video_formats, deadline, local_hold=False,
    ) -> SipInvite | None:
        """Use one complete SDP candidate builder for provisional/final answers."""
        if (not response.body or
                response.header("Content-Type").split(";", 1)[0].strip().lower() != "application/sdp"):
            return None
        if local_hold:
            response = local_hold_answer(offer, response)
        sdp.validate_sdp_answer(
            offer,
            response.body,
            allow_omitted_trailing_media=previous.recv_video_format is None and previous.remote_rtp_port > 0,
            allow_inactive_rejected_media_port=int(local_video_rtp_port) == 0,
            allow_video_direction_capability=True,
        )
        selected_audio_contract = media_negotiator.apply_answer(
            offer,
            response.body,
            [fmt.audio_format for fmt in current_audio_formats],
            [fmt.audio_format for fmt in current_audio_formats],
            local_offer_direction=str(sdp.parse_sdp(offer)["direction"]),
            compatibility=(previous.audio_compatibility
                           or legacy_pcm_compatibility(previous.peer_profile == "dahua")),
            evidence=previous.audio_evidence,
            capabilities=HA_AUDIO_CAPABILITIES,
            previous_payloads=dialog.audio_payloads,
            established=media_negotiator.LegContract(
                previous.send_format,
                previous.recv_format,
                None,
                receive_accept=previous.recv_formats,
                send_accept=(),
            ),
        )
        audio = media_negotiator.as_direction(selected_audio_contract, response.body)
        if audio is None:
            _LOGGER.warning(
                "SIP local video re-INVITE audio answer incompatible call_id=%s "
                "offer=[%s] answer=[%s] expected_tx=%s expected_rx=%s direction=%s",
                call_id,
                ", ".join(sdp.offered_media_descriptions(offer)),
                ", ".join(sdp.offered_media_descriptions(response.body)),
                ",".join(fmt.wire_token() for fmt in current_audio_formats),
                ",".join(fmt.wire_token() for fmt in current_audio_formats),
                previous.local_audio_direction,
            )
            return None
        parsed = sdp.parse_sdp(response.body)
        video_pair = (
            sdp.negotiate_video_answer_directional(
                response.body, video_formats, decode_baseline_family=self.enable_video_transcoding,
            )
            if int(local_video_rtp_port) > 0
            else None
        )
        video_send = video_pair.send if video_pair is not None else None
        video_recv = video_pair.recv if video_pair is not None else None
        receive_video = video_pair.recv_accept if video_pair is not None else ()
        send_video = video_pair.send_accept if video_pair is not None else ()
        remote_video = (
            sdp.parse_video_sdp(response.body)
            if video_send is not None
            else None
        )
        if remote_video and video_send and video_recv:
            # Some endpoints return their full camera capability even for a
            # one-way re-INVITE. Store only the directions both sides agreed
            # to, from the remote sender's perspective, as in the UAC path.
            offered = sdp.parse_video_sdp(offer)
            if offered is None:
                return None
            effective = sdp.constrained_video_direction(
                str(offered["direction"]),
                allow_send=remote_video["direction"] in {"sendrecv", "sendonly"},
                allow_receive=remote_video["direction"] in {"sendrecv", "recvonly"},
            )
            video_send = replace(video_send, direction=effective)
            video_recv = replace(video_recv, direction=effective)
            receive_video = tuple(replace(fmt, direction=effective) for fmt in receive_video)
            send_video = tuple(replace(fmt, direction=effective) for fmt in send_video)
        # A rejected video stream does not undo the accepted audio answer.
        # Its port, payloads and timing must reach the same atomic commit.
        candidate = replace(
            previous,
            remote_sdp=response.body,
            send_format=audio.send,
            recv_format=audio.recv,
            recv_formats=audio.recv_formats,
            send_formats=audio.send_formats,
            audio_payloads=audio.payloads,
            dtmf_direction=audio.dtmf_direction,
            remote_rtp_host=str(parsed["connection_ip"]),
            remote_rtp_port=int(parsed["media_port"]),
            **remote_audio_rtcp_fields(response.body),
            remote_audio_direction=str(parsed["direction"]),
            local_audio_direction=sdp.local_direction_for_offer(
                str(parsed["direction"]),
                remote_connection_held=bool(parsed["connection_held"]),
            ),
            remote_audio_connection_held=bool(parsed["connection_held"]),
            video_format=video_send,
            local_video_format=video_recv,
            recv_video_formats=receive_video, send_video_formats=send_video,
            video_offer_alternatives=(),
            video_answer_format=video_recv,
            **sdp.RemoteMediaTarget.from_section(
                remote_video, rtcp_mux=False
            ).as_remote_video_fields(),
        )
        dialog.proposed_video_payloads(candidate)
        return await async_normalize_media_contract(candidate,
            timeout=max(0.0, deadline - asyncio.get_running_loop().time()))


    def commit_prepared_reinvite(
        self,
        call_id: str,
        previous: SipInvite,
        candidate: SipInvite,
    ) -> bool:
        """Publish exactly one locally negotiated UAS dialog generation."""

        dialog = self.active_dialogs.get(call_id)
        if (
            dialog is None
            or dialog.invite is not previous
            or dialog.termination_task is not None
            or dialog.prepared_video_reinvite is None
            or dialog.prepared_video_reinvite[0] is not previous
            or dialog.prepared_video_reinvite[1] is not candidate
        ):
            return False
        dialog.install_invite(candidate)
        dialog.local_sdp_body = dialog.prepared_video_reinvite[2]
        dialog.prepared_video_reinvite = None
        dialog.local_offer_in_progress = False
        dialog.renegotiations += 1
        return True


    async def restore_prepared_reinvite(
        self, call_id: str, previous: SipInvite, candidate: SipInvite,
        *, previous_local_sdp: str, video_offer_formats=None,
        commit: bool = True,
    ) -> SipInvite | None:
        """Negotiate compensation and return its actual complete answer.

        ``commit=False`` leaves the fresh candidate staged for the shared media
        transition owner. Restoring a Python snapshot is never compensation for
        an offer already accepted by the remote phone.
        """
        dialog = self.active_dialogs.get(call_id)
        if dialog is None:
            return None
        if dialog.invite is previous:
            if not self.commit_prepared_reinvite(call_id, previous, candidate):
                return None
        elif dialog.invite is not candidate:
            return None
        video = sdp.parse_video_sdp(previous_local_sdp)
        formats = tuple(sdp.offered_video_formats(previous_local_sdp)) or tuple(
            item for item in (previous.video_format, candidate.video_format) if item is not None)
        if video_offer_formats is not None:
            formats = video_offer_formats(formats)
        result = await self.async_prepare_local_offer(
            call_id, local_video_rtp_port=int(video["media_port"]) if video else 0,
            video_formats=tuple(formats),
            video_direction=str(video["direction"]) if video else "inactive",
            offer_template=sdp.compensation_offer_template(previous_local_sdp, dialog.local_sdp_body),
            expected_invite=candidate,
            session_refresh=not bool(formats),
        )
        restored = result.candidate
        if restored is not None:
            if not commit or self.commit_prepared_reinvite(call_id, candidate, restored):
                return restored
        if self.active_dialogs.get(call_id) is dialog and dialog.invite is candidate:
            await self._terminate_dialog(call_id, "media_compensation_failed")
        return None


    def abort_prepared_reinvite(
        self,
        call_id: str,
        previous: SipInvite,
        candidate: SipInvite,
    ) -> None:
        """Retire a dialog whose accepted local offer cannot be committed."""

        dialog = self.active_dialogs.get(call_id)
        if dialog is None or dialog.prepared_video_reinvite is None:
            return
        if (dialog.prepared_video_reinvite[0] is not previous
                or dialog.prepared_video_reinvite[1] is not candidate):
            return
        dialog.prepared_video_reinvite = None
        dialog.local_offer_in_progress = False
        self.send_bye(call_id)


    async def _accept_delayed_offer_ack(
        self,
        call_id: str,
        dialog: _ActiveDialog,
        request: sip.SipMessage,
        addr: tuple[str, int],
    ) -> bool:
        """Commit an offerless INVITE only after its ACK carries an answer."""

        delayed = dialog.delayed_offer
        if delayed is None:
            return True
        dialog.delayed_offer = None
        dialog.update_in_progress = False
        content_type = request.header("Content-Type").split(";", 1)[0].lower()
        updated_invite = (
            self._parse_invite(
                request,
                addr,
                peer_profile=(
                    delayed.previous_invite.peer_profile
                    if delayed.previous_invite is not None
                    else (
                        delayed.initial_invite.peer_profile
                        if delayed.initial_invite is not None
                        else ""
                    )
                ),
                local_offer_sdp=delayed.offer_sdp,
                initial=delayed.initial_invite,
            )
            if request.body and content_type == "application/sdp"
            else None
        )
        if updated_invite is not None and delayed.initial_invite is not None:
            initial = delayed.initial_invite
            updated_invite = replace(
                updated_invite,
                source_host=initial.source_host,
                source_port=initial.source_port,
                request_uri=initial.request_uri,
                caller_uri=initial.caller_uri,
                target=initial.target,
                caller=initial.caller,
                call_id=initial.call_id,
                cseq=initial.cseq,
                signaling_transport=initial.signaling_transport,
                received_via_trunk=initial.received_via_trunk,
                caller_contact=initial.caller_contact,
                caller_icon_uri=initial.caller_icon_uri, icon_updates=initial.icon_updates,
                trunk_id=initial.trunk_id,
                outbound_trunk_id=initial.outbound_trunk_id,
                identified_source_endpoint_id=initial.identified_source_endpoint_id,
                authenticated_username=initial.authenticated_username,
                audio_rtcp_min_interval=initial.audio_rtcp_min_interval,
                **identity_fields(initial),
                peer_profile=initial.peer_profile,
                caller_route=initial.caller_route,
                target_route=initial.target_route,
                initial_response_sent=True,
            )
        if updated_invite is not None:
            try:
                updated_invite = await async_normalize_media_contract(updated_invite)
            except MediaAddressError:
                updated_invite = None
            except asyncio.CancelledError:
                async def release_accepted_answer():
                    try:
                        await self._rollback_delayed_offer(delayed)
                    finally:
                        if self.active_dialogs.get(call_id) is dialog:
                            await self._terminate_dialog(call_id, "media_incompatible")

                await run_cleanup(release_accepted_answer, name="voip-sip-accepted-answer-release")
                raise
            if self.active_dialogs.get(call_id) is not dialog:
                await self._rollback_delayed_offer(delayed)
                return False
        result = SipInviteResult(488, "Not Acceptable Here")
        accept_answer = delayed.accept_answer
        if accept_answer is None and self.on_media_update is not None:
            previous = delayed.previous_invite

            async def accept_answer(updated: SipInvite) -> SipInviteResult:
                if previous is None:
                    return SipInviteResult(488, "Not Acceptable Here")
                return await self.on_media_update(previous, updated, "INVITE")

        if updated_invite is not None and accept_answer is not None:
            try:
                result = await accept_answer(updated_invite)
                updated_invite = result.media_contract or updated_invite
                dialog.proposed_video_payloads(updated_invite)
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception(
                    "SIP delayed offer commit failed call_id=%s", call_id
                )
                result = SipInviteResult(500, "Server Internal Error")
        if not 200 <= int(result.status) < 300 or updated_invite is None:
            if result.rollback is not None:
                await result.rollback()
            await self._rollback_delayed_offer(delayed)
            await self._terminate_dialog(call_id, "media_incompatible")
            return False
        if not await apply_remote_offer_media(result.commit, result.rollback, result.finalize):
            _LOGGER.error("SIP delayed offer media commit failed call_id=%s", call_id)
            await self._rollback_delayed_offer(delayed)
            await self._terminate_dialog(call_id, "media_update_failed")
            return False
        delayed.settled = True
        dialog.addr = addr
        if delayed.remote_target_uri:
            dialog.remote_target_uri = delayed.remote_target_uri
        dialog.install_invite(updated_invite)
        dialog.answer_sdp = delayed.offer_sdp
        dialog.renegotiations += 1
        try:
            publication = commit_accepted_media(result.commit_accepted, updated_invite)
        except Exception:
            _LOGGER.exception("Accepted delayed SIP media publication failed call_id=%s", call_id)
            if self.active_dialogs.get(call_id) is dialog and dialog.invite is updated_invite:
                await self._terminate_dialog(call_id, "media_update_failed")
            return False
        if publication is AcceptedMediaCommitResult.SUPERSEDED:
            return False
        notify_media_commit(result.on_committed, updated_invite)
        self._arm_session_timer(
            call_id,
            dialog,
            sip.negotiate_uas_session_timer(delayed.request),
            local_role="uas",
        )
        return True


    @staticmethod
    async def _rollback_delayed_offer(delayed: _PendingDelayedOffer) -> None:
        """Release one uncommitted offer continuation at most once."""

        if delayed.settled:
            return
        delayed.settled = True
        if delayed.rollback is not None:
            await delayed.rollback()


    async def _send_session_refresh(self, call_id, dialog, method, *, extra_headers=()):
        """Use the listener's existing offer, ACK and media commit owners."""
        if self.active_dialogs.get(call_id) is not dialog or dialog.invite is None:
            return None
        if method == "OPTIONS":
            return await self._send_dialog_request(call_id, dialog, method,
                extra_headers=extra_headers, timeout=SIP_TIMER_F)
        remaining = dialog.session_timer.deadline - asyncio.get_running_loop().time()
        timeout = min(8.0, remaining) if dialog.session_timer.deadline else 8.0
        if timeout <= 0:
            return None
        if method == "UPDATE":
            return await self._send_dialog_request(call_id, dialog, method,
                extra_headers=extra_headers, timeout=timeout)
        from .sip_local_media import apply_endpoint_local_offer

        response = None

        def received(message):
            nonlocal response
            response = message

        async def prepare():
            local = dialog.local_sdp_body or dialog.answer_sdp
            video = sdp.parse_video_sdp(local)
            return await self.async_prepare_video_reinvite(call_id,
                local_video_rtp_port=int(video["media_port"]) if video else 0,
                video_formats=tuple(sdp.offered_video_formats(local)),
                video_direction=str(video["direction"]) if video else "inactive",
                timeout=timeout, session_refresh=True, extra_headers=extra_headers,
                response_callback=received)

        applied = await apply_endpoint_local_offer(self, prepare, call_id=call_id)
        if applied:
            if response is not None and (target := sip.contact_target_uri(response)):
                dialog.remote_target_uri = target
            return response
        return response if response is not None and int(response.status_code or 0) >= 300 else None


    def _arm_session_timer(
        self,
        call_id: str,
        dialog: _ActiveDialog,
        timer: sip.SipSessionExpires | None,
        *,
        local_role: str,
    ) -> None:
        """Own the negotiated timer or the idle check on this dialog."""

        dialog.session_timer.configure(
            timer,
            local_role=local_role,
            now=asyncio.get_running_loop().time(),
        )
        self._start_session_timer(call_id, dialog, local_role)

    def recheck_contact(self, call_id: str) -> None:
        dialog = self.active_dialogs.get(call_id)
        if (dialog is not None and dialog.termination_task is None
                and dialog.session_timer.contact_changed(asyncio.get_running_loop().time())):
            self._start_session_timer(call_id, dialog, "uas")

    def _start_session_timer(self, call_id: str, dialog: _ActiveDialog, local_role: str) -> None:
        self._cancel_session_timer(dialog)
        last_media = getattr(self.request_router, "last_peer_media", None)
        if not dialog.session_timer.interval and last_media is None:
            return

        async def _run() -> None:
            try:
                outcome = await SessionTimerDriver(
                    dialog.session_timer,
                    partial(self._send_session_refresh, call_id, dialog),
                    local_role,
                    asyncio.get_running_loop().time,
                    "UPDATE" if any("UPDATE" in {token.strip().upper() for token in value.split(",")}
                        for value in dialog.request.header_values("Allow")) else "INVITE",
                    last_media=partial(last_media, call_id) if last_media else None,
                    request_pending=dialog.update_lock.locked,
                ).run()
                if (
                    outcome != "disabled"
                    and self.active_dialogs.get(call_id) is dialog
                ):
                    await self._terminate_dialog(call_id, outcome)
            except asyncio.CancelledError:
                return
            finally:
                if dialog.session_timer_task is asyncio.current_task():
                    dialog.session_timer_task = None

        task = self._start_maintenance(
            _run(),
            name=f"voip-sip-session-timer-{call_id}",
        )
        dialog.session_timer_task = task
