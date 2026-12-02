"""PBX ring-group call orchestration."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from functools import partial
import logging
from typing import TYPE_CHECKING, Any, Callable

from homeassistant.core import HomeAssistant

from .account_dialing import account_call_plan
from .counterpart_display import connected_display_name, counterpart_display
from .call_projection import (
    observe_phone_leg_projection,
    publish_bridge_projection,
)
from .call_scope import (
    set_pending_route as _set_pending_route,
    take_pending_route as _take_pending_route,
)
from .const import CONF_VIDEO_TRANSCODING as CONF_VIDEO_TRANSCODING
from .dial_fork import (
    DialDisposition,
    terminal_reason as fork_terminal_reason,
)
from .dial_plan import RingPolicy
from .endpoint_lifecycle import call_registry as _call_registry
from .endpoint_termination import EndpointTerminationHandler
from .endpoint_session import TerminationIntent
from .runtime_data import endpoint_directory, sip_endpoint_runtime
from .fsm import (
    CallState,
    TerminalReason,
    sip_failure_response as _sip_failure_response,
)
from .groups import GROUP_TYPE_RING
from .outbound_attempts import (
    BrowserLeg,
    OutboundLeg,
    async_close_outbound_leg as _close_outbound_leg,
)
from .outbound_bridge_commit import (
    BridgeCommitData,
    BridgeCommitPolicy,
    async_commit_outbound_bridge,
)
from .pbx_routing import unique_group_members as _unique_group_members
from .ring_group import (
    publish_browser_candidates_ringing as _publish_browser_candidates_ringing,
    publish_ring_group_origin_state as _publish_ring_group_origin_state,
    settle_browser_candidates as _settle_ring_browser_candidates,
)
from .group_candidates import (
    GroupCandidateRuntime,
    GroupCandidates,
    async_prepare_group_candidates,
)
from .ring_group_fork import build_ring_group_fork, group_leg_closer, group_leg_observer, run_owned_ring_group_fork
from .route_abort import (
    RouteAbortContext,
    RouteAbortIntent,
    async_abort_route,
)
from .sip_runtime import send_final_response as _sip_send_final_response

if TYPE_CHECKING:
    from .peer import Peer
    from .roster import RosterEntry
    from .sip_listener import SipInvite

_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class RingGroupRuntime:
    """Explicit dependencies required by one ring-group call."""

    hass: HomeAssistant
    config: dict[str, Any]
    local_ip: str
    ha_peer_name: Callable[[HomeAssistant], str]
    browser_leg_for_member: Callable[..., BrowserLeg | None]
    logical_endpoint_for_member: Callable[..., Any]
    prepare_outbound_leg: Callable[..., Any]
    terminate_sip_bridge: Callable[..., Any]


async def run_ring_group_call(
    runtime: RingGroupRuntime,
    invite: SipInvite,
    entry: RosterEntry,
    peers: list[Peer],
    roster_entries: list[RosterEntry],
    *,
    origin_endpoint_id: str = "",
    origin_media_client_id: str = "",
    request_video: bool = False,
    enable_caller_video_send: bool = False,
    ringing_timeout: float | None = None,
    redirected_leg: OutboundLeg | None = None,
) -> None:
    hass = runtime.hass
    local_ip = runtime.local_ip
    _ha_peer_name = runtime.ha_peer_name
    _browser_leg_for_member = runtime.browser_leg_for_member
    _logical_endpoint_for_member = runtime.logical_endpoint_for_member
    _prepare_outbound_leg = runtime.prepare_outbound_leg
    _terminate_sip_bridge = runtime.terminate_sip_bridge
    registry = _call_registry(hass)
    origin_endpoint_id = str(origin_endpoint_id or "").strip()
    endpoint_registry = endpoint_directory(hass)
    origin_endpoint = (
        endpoint_registry.get(origin_endpoint_id) if origin_endpoint_id else None
    )
    ha_origin = origin_endpoint is not None
    call_ingress = "trunk" if invite.received_via_trunk else "extension"
    account_plan = account_call_plan(entry)
    route_kind = account_plan.route_kind if account_plan else str(entry.metadata.get("route_kind") or GROUP_TYPE_RING)
    members = _unique_group_members(entry.metadata.get("members"))
    try:
        if account_plan:
            endpoint = endpoint_registry.get(account_plan.endpoint_id)
            if endpoint is None:
                raise ValueError("account disappeared before dialing")
            # The account's existing no-answer controller owns its policy.
            # An absent policy does not invent the ring-group's 30 s deadline.
            ring_policy = account_plan.ring_policy
            session = registry.get_session(invite.call_id)
            if session is not None:
                session.update_metadata(route_ringing_timeout=ringing_timeout)
        else:
            from .ringing_policy import resolve_ringing_timeout
            metadata = dict(entry.metadata)
            ring_policy = RingPolicy.from_metadata(metadata,
                default_timeout=resolve_ringing_timeout(runtime.config), timeout_override=ringing_timeout)
    except (TypeError, ValueError) as err:
        _LOGGER.error(
            "SIP ring group has invalid policy call_id=%s group=%s: %s",
            invite.call_id,
            entry.display_name,
            err,
        )
        await EndpointTerminationHandler(hass).terminate(
            invite.call_id,
            TerminationIntent.final_response(TerminalReason.PROTOCOL_ERROR.value, 500),
        )
        return
    candidates = GroupCandidates()
    if redirected_leg is not None:
        candidates.attempts.append(redirected_leg)
    attempts = candidates.attempts
    browser_legs = candidates.browser_legs
    preflight_failures = candidates.preflight_failures
    session = registry.sessions.get(registry.resolve_session_id(invite.call_id))
    if session is None or not registry.is_generation_current(
        invite.call_id,
        session.generation,
    ):
        _LOGGER.info(
            "SIP ring group did not start for a terminated source call_id=%s",
            invite.call_id,
        )
        return
    call_generation = session.generation

    def _call_is_current() -> bool:
        return registry.is_generation_current(
            invite.call_id,
            call_generation,
        )

    source_endpoint_id = str(
        origin_endpoint_id
        or ((session.metadata if session is not None else {}) or {}).get(
            "source_endpoint_id"
        )
        or ""
    ).strip()

    settle_group = partial(
        _settle_ring_browser_candidates,
        hass,
        registry,
        browser_legs,
        call_id=invite.call_id,
        caller=invite.caller,
        callee=entry.display_name,
        route_kind=route_kind,
    )

    def _settle_browser_candidates(state, reason, **kwargs) -> None:
        settle_group(state=state, reason=reason, **kwargs)

    def _publish_group_failure(state, reason, event, status=0) -> None:
        _settle_browser_candidates(state, reason)
        with contextlib.suppress(Exception):
            _publish_ring_group_origin_state(
                hass,
                enabled=ha_origin,
                state=state,
                endpoint_id=origin_endpoint_id,
                peer_name=entry.display_name,
                call_id=invite.call_id,
                reason=reason,
                origin="self",
                route_kind=route_kind,
                last_sip_event=event,
                sip_status_code=status,
            )

    abort_context = RouteAbortContext(
        hass,
        registry,
        invite.call_id,
        settle=_settle_browser_candidates,
        attempts=attempts,
    )

    async def _rollback_route(
        reason: str,
        *,
        action: str = "terminate",
        sip_status: int = 0,
        sip_reason: str = "",
        settle: bool = True,
    ) -> None:
        abort_context.settle = _settle_browser_candidates if settle else None
        await async_abort_route(
            abort_context,
            RouteAbortIntent(reason, action, sip_status, sip_reason),
        )

    try:
        await async_prepare_group_candidates(
            candidates,
            GroupCandidateRuntime(
                registry=registry,
                endpoint_registry=endpoint_registry,
                browser_leg_for_member=_browser_leg_for_member,
                logical_endpoint_for_member=_logical_endpoint_for_member,
                prepare_outbound_leg=_prepare_outbound_leg,
            ),
            invite=invite,
            group_name=entry.display_name,
            members=[] if redirected_leg is not None else members,
            peers=peers,
            roster_entries=roster_entries,
            ring_policy=ring_policy,
            source_endpoint_id=source_endpoint_id,
            local_name=invite.caller or _ha_peer_name(hass),
        )
        if not _call_is_current():
            await _rollback_route(
                TerminalReason.CANCELLED.value,
                action="cleanup",
            )
            return
    except asyncio.CancelledError:
        await _rollback_route(
            TerminalReason.CANCELLED.value,
        )
        raise
    except Exception as err:
        _LOGGER.exception(
            "SIP ring group candidate preparation failed call_id=%s: %s",
            invite.call_id,
            err,
        )
        await _rollback_route(
            TerminalReason.PROTOCOL_ERROR.value,
            sip_status=500,
        )
        return
    route_future: asyncio.Future = asyncio.get_running_loop().create_future()
    _set_pending_route(
        hass,
        invite.call_id,
        {
            "invite": invite,
            "future": route_future,
            "ring_group_endpoint_ids": tuple(leg.endpoint_id for leg in browser_legs),
            "declined_endpoint_ids": set(),
            # A browser-origin group winner is committed into the local
            # bridge. Keep the answering card ringing until that bridge emits
            # its authoritative LOCAL_INVITE/LOCAL_ANSWER sequence, otherwise
            # the generic SIP connecting state starts the wrong media owner.
            "defer_answer_projection": ha_origin,
        },
    )
    try:
        _publish_browser_candidates_ringing(
            hass,
            registry,
            browser_legs,
            invite=invite,
            callee=entry.display_name,
            route_kind=route_kind,
            origin_endpoint_id=(origin_endpoint_id if ha_origin else ""),
            source_endpoint_id=source_endpoint_id,
            origin_media_client_id=origin_media_client_id,
        )
    except asyncio.CancelledError:
        await _rollback_route(
            TerminalReason.CANCELLED.value,
        )
        raise
    except Exception as err:
        _LOGGER.exception(
            "SIP ring group state publication failed call_id=%s: %s",
            invite.call_id,
            err,
        )
        await _rollback_route(
            TerminalReason.PROTOCOL_ERROR.value,
            sip_status=500,
        )
        return
    if not attempts and not browser_legs and not preflight_failures:
        _take_pending_route(hass, invite.call_id)
        _publish_ring_group_origin_state(
            hass,
            enabled=ha_origin,
            state=CallState.TRANSPORT_UNREACHABLE.value,
            endpoint_id=origin_endpoint_id,
            peer_name=entry.display_name,
            call_id=invite.call_id,
            reason=TerminalReason.TRANSPORT_UNREACHABLE.value,
            origin="remote",
            route_kind=route_kind,
            last_sip_event="SIP_RESPONSE",
            sip_status_code=480,
        )
        await _rollback_route(
            TerminalReason.TRANSPORT_UNREACHABLE.value,
            sip_status=480,
        )
        return

    leg_state = group_leg_observer(hass, registry, session)
    close_leg = group_leg_closer(registry, session)
    from .local_redirect import LocalAccountRedirect

    redirect = LocalAccountRedirect(
        hass=hass, config=runtime.config, local_ip=local_ip, session=session,
        registry=registry, endpoint_registry=endpoint_registry,
        preparation=GroupCandidateRuntime(registry, endpoint_registry,
            _browser_leg_for_member, _prepare_outbound_leg, _logical_endpoint_for_member),
        invite=invite, peers=peers, entries=roster_entries,
        source_endpoint_id=source_endpoint_id, route_future=route_future,
        attempts=attempts, browser_legs=browser_legs,
        publish_browser=lambda legs: _publish_browser_candidates_ringing(
            hass, registry, legs, invite=invite, callee=entry.display_name,
            route_kind=route_kind, origin_endpoint_id=origin_endpoint_id if ha_origin else "",
            source_endpoint_id=source_endpoint_id, origin_media_client_id=origin_media_client_id,
            ring_endpoint_ids=tuple(leg.endpoint_id for leg in browser_legs)),
        on_leg_state=leg_state, on_leg_close=close_leg,
        overall_timeout=ring_policy.overall_timeout,
    )

    (
        fork_candidates,
        candidate_payloads,
        browser_decision,
    ) = build_ring_group_fork(
        sip_port=int(runtime.config["sip_port"]),
        route_future=route_future,
        attempts=attempts,
        browser_legs=browser_legs,
        preflight_failures=preflight_failures,
        on_leg_state=leg_state,
        on_leg_close=close_leg,
        follow_redirect=redirect.follow,
    )

    async def _abort_stale_ring_group() -> bool:
        """Close every fork if the source generation lost ownership."""

        if _call_is_current():
            return False
        await _rollback_route(
            TerminalReason.CANCELLED.value,
        )
        return True

    winner: OutboundLeg | BrowserLeg | dict | None = None
    browser_winner = False
    reroute_decision: dict[str, Any] | None = None
    final_result = "timeout"
    try:
        pbx_runtime = sip_endpoint_runtime(hass)
        authoritative_session = (
            pbx_runtime.get_session(
                invite.call_id,
                generation=call_generation,
            )
            if pbx_runtime is not None
            else None
        )
        if authoritative_session is None:
            await _rollback_route(TerminalReason.CANCELLED.value, settle=False)
            return
        fork_result, pickup_gate = await run_owned_ring_group_fork(
            authoritative_session, fork_candidates, candidate_payloads,
            invite=invite, attempts=attempts, browser_legs=browser_legs, on_leg_state=leg_state,
            commit_winner=lambda _candidate, _dial_outcome: _call_is_current(),
            strategy=ring_policy.strategy, tier_strategies=ring_policy.tier_strategies,
            overall_timeout=ring_policy.overall_timeout, step_timeout=ring_policy.step_timeout,
        )
        if fork_result.winner is not None:
            winner = candidate_payloads.get(fork_result.winner.candidate_id)
            if winner is pickup_gate and pickup_gate.current.payload is not None:
                winner = pickup_gate.current.payload
            browser_winner = isinstance(winner, BrowserLeg)
        elif fork_result.outcome.disposition is DialDisposition.REROUTE:
            reroute_decision = dict(browser_decision)
        final_result = TerminalReason.NO_ANSWER.value if fork_result.outcome.disposition is DialDisposition.TIMEOUT else fork_terminal_reason(
            fork_result.outcome.disposition,
            final_result,
        )
        if await _abort_stale_ring_group():
            return
        winner_endpoint_id = str(getattr(winner, "endpoint_id", "") or "")
        for losing_endpoint_id in {
            attempt.endpoint_id
            for attempt in attempts
            if attempt.endpoint_id and attempt.endpoint_id != winner_endpoint_id
        }:
            registry.release_endpoint_claim(
                invite.call_id,
                losing_endpoint_id,
            )
        if await _abort_stale_ring_group():
            return
        if reroute_decision is not None:
            route = _take_pending_route(hass, invite.call_id) or {}
            _settle_browser_candidates(
                CallState.IDLE.value,
                "forwarded",
            )
            handoff = route.get("forward_handoff")
            if handoff is not None and not handoff.done():
                if not ha_origin:
                    # The forwarding owner still needs the unanswered source
                    # after the group's pending route has been retired.
                    registry.set_pending_invite(invite.call_id, invite)
                    authoritative_session.artifacts.caller_invite = invite
                handoff.set_result(dict(reroute_decision))
            return
        if winner is not None:
            candidate_state = CallState.CANCELLED.value
            candidate_reason = TerminalReason.CANCELLED.value
        else:
            (
                _candidate_status,
                _candidate_sip_reason,
                candidate_reason,
                candidate_state,
            ) = _sip_failure_response(final_result)
        _settle_browser_candidates(
            candidate_state,
            candidate_reason,
            keep_endpoint_id=(
                winner.endpoint_id
                if browser_winner and isinstance(winner, BrowserLeg)
                else ""
            ),
            retain_claim_endpoint_id=winner_endpoint_id if not browser_winner else "",
        )
        if winner is pickup_gate:
            _take_pending_route(hass, invite.call_id)
            return
        if winner is None:
            _take_pending_route(hass, invite.call_id)
            fallback = str(entry.metadata.get("fallback_destination") or "")
            if fallback:
                from .route_decisions import dispatch_route_fallback

                if not ha_origin:
                    registry.set_pending_invite(invite.call_id, invite)
                    authoritative_session.artifacts.caller_invite = invite
                if dispatch_route_fallback(hass, authoritative_session, fallback):
                    return
            status_code, sip_reason, terminal_reason, public_state = (
                _sip_failure_response(final_result)
            )
            if (redirected_leg is not None and 400 <= fork_result.outcome.status <= 699
                    and fork_result.outcome.status not in {401, 407}):
                status_code = fork_result.outcome.status
                sip_reason = fork_result.outcome.response_reason or sip_reason
            _publish_ring_group_origin_state(
                hass,
                enabled=ha_origin,
                state=public_state,
                endpoint_id=origin_endpoint_id,
                peer_name=entry.display_name,
                call_id=invite.call_id,
                reason=terminal_reason,
                origin="remote",
                route_kind=route_kind,
                last_sip_event="SIP_RESPONSE",
                sip_status_code=status_code,
            )
            await _rollback_route(
                terminal_reason,
                sip_status=status_code,
                sip_reason=sip_reason,
                settle=False,
            )
            return
        if browser_winner and isinstance(winner, BrowserLeg):
            if await _abort_stale_ring_group():
                return
            _take_pending_route(hass, invite.call_id)
            connected_party = winner.name
            winner_media_client_id = str(
                browser_decision.get("media_client_id") or ""
            ).strip()
            if ha_origin:
                from .local_softphone_runtime import start_local_softphone_call

                if await _abort_stale_ring_group():
                    return
                source_participant = session.browser_participant(origin_endpoint_id)
                winner_participant = session.browser_participant(winner.endpoint_id)
                if source_participant is None or winner_participant is None:
                    raise RuntimeError("The winning group participants have changed")

                def release_claims():
                    if (session.browser_participant(origin_endpoint_id) is not source_participant
                            or session.browser_participant(winner.endpoint_id) is not winner_participant):
                        raise RuntimeError("The winning group participants have changed")
                    registry.release_endpoint_claim(invite.call_id, origin_endpoint_id,
                        retain_browser_participant=True)
                    registry.release_endpoint_claim(invite.call_id, winner.endpoint_id,
                        retain_browser_participant=True)

                accept_video = bool(browser_decision.get("accept_video", True))
                start_local_softphone_call(
                    hass,
                    origin_endpoint_id,
                    winner.endpoint_id,
                    call_id=invite.call_id,
                    request_video=bool(request_video and accept_video),
                    enable_caller_video_send=bool(enable_caller_video_send and accept_video),
                    caller_owner_id=origin_media_client_id,
                    preserve_controller=True,
                    answered_owner_id=winner_media_client_id,
                    enable_callee_video_send=bool(browser_decision.get("send_video", False)),
                    callee_leg=winner_participant,
                    commit_owner=release_claims,
                )
                if winner.pickup:
                    publish_bridge_projection(hass, session, event_type="picked_up", route_kind="pickup")
                return
            from .browser_answer_media import prepare_browser_answer_media
            from .config import transport_config
            from .const import CONF_VIDEO_CAMERA_SEND
            from .inbound_answer import AnswerTransaction, bind_final_response, confirm_existing_caller_leg

            endpoint = endpoint_registry.get(winner.endpoint_id)
            accept_video = bool(browser_decision.get("accept_video", True)) and (
                endpoint is None or endpoint.supports("video"))
            camera_send = bool(accept_video and transport_config(hass).get(CONF_VIDEO_CAMERA_SEND, False)
                and browser_decision.get("send_video", False))
            prepared = await prepare_browser_answer_media(
                hass, authoritative_session, invite, local_ip=local_ip,
                endpoint_id=winner.endpoint_id, media_client_id=winner_media_client_id,
                accept_video=accept_video, camera_send=camera_send,
            )
            media = prepared.media
            answered_invite = media["invite"]
            transaction = AnswerTransaction(authoritative_session,
                bind_final_response(_sip_send_final_response, hass,
                    authoritative_session.token, answered_invite))

            def publish_answer():
                claimed = registry.transition(
                    invite.call_id, state=CallState.IN_CALL.value, owner="ha_softphone",
                    caller=invite.caller, callee=entry.display_name, route_kind=route_kind,
                    endpoint_id=winner.endpoint_id, dest_endpoint_id=winner.endpoint_id,
                    media_client_id=winner_media_client_id,
                    expected_generation=authoritative_session.generation,
                )
                if claimed is None:
                    return False
                registry.add_leg(invite.call_id, f"browser:{winner.endpoint_id}",
                    role="ha_softphone", state=CallState.IN_CALL.value)
                confirm_existing_caller_leg(registry, claimed, invite.call_id)
                registry.take_pending_invite(invite.call_id)
                return True

            try:
                result = await transaction.commit(prepared.answer_sdp,
                    claim=lambda: prepared.commit(publish=publish_answer),
                    response_already_sent=prepared.response_already_sent)
            except BaseException:
                await prepared.rollback()
                raise
            if not result.committed:
                await prepared.rollback()
                await _rollback_route(TerminalReason.PROTOCOL_ERROR.value, settle=False)
                return
            await prepared.retire_previous()
            winner_leg_id = f"browser:{winner.endpoint_id}"
            observe_phone_leg_projection(
                hass,
                registry,
                session,
                winner.endpoint_id,
                CallState.IN_CALL.value,
                leg_id=winner_leg_id,
                peer_name=invite.caller,
                direction="incoming",
                **prepared.media_projection,
                route_kind=route_kind,
                sip_status_code=200,
                last_sip_event="SIP_RESPONSE",
            )
            # Mirror the same established-call contract used when a SIP
            # endpoint wins: retain the group as dialed target and expose
            # the HA softphone as the party that actually answered.
            publish_bridge_projection(
                hass,
                session,
                peer_name=connected_party,
                dialed_target=entry.display_name,
                connected_party=connected_party,
                answered_by=connected_party,
                **prepared.media_projection,
                sip_status_code=200,
                last_sip_event="SIP_RESPONSE",
                route_kind=route_kind,
            )
            if winner.pickup:
                publish_bridge_projection(hass, session, event_type="picked_up", route_kind="pickup")
            return
        _take_pending_route(hass, invite.call_id)
        if not isinstance(winner, OutboundLeg):
            _LOGGER.error(
                "SIP ring group selected an invalid winner for call_id=%s",
                invite.call_id,
            )
            _publish_ring_group_origin_state(
                hass,
                enabled=ha_origin,
                state=CallState.TRANSPORT_UNREACHABLE.value,
                endpoint_id=origin_endpoint_id,
                peer_name=entry.display_name,
                call_id=invite.call_id,
                reason=TerminalReason.PROTOCOL_ERROR.value,
                origin="self",
                route_kind=route_kind,
                last_sip_event="SIP_RESPONSE",
                sip_status_code=500,
            )
            await _rollback_route(
                TerminalReason.PROTOCOL_ERROR.value,
                sip_status=500,
                settle=False,
            )
            return
        preanswered = registry.resource_for(invite.call_id, "preanswered") or {}
        dialed_target = entry.display_name or invite.target
        connected_party = counterpart_display(
            winner.client.connected_party, fallback=winner.member or invite.target,
            endpoint=endpoint_directory(hass).get(winner.endpoint_id),
            display_name=connected_display_name(winner.client),
        )
        committed = await async_commit_outbound_bridge(
            hass,
            registry,
            BridgeCommitData(
                invite=invite,
                winner=winner,
                local_ip=local_ip,
                local_endpoint_id=origin_endpoint_id,
            ),
            BridgeCommitPolicy(
                route_kind=route_kind,
                caller=invite.caller,
                callee=dialed_target,
                connected_party=connected_party,
                ingress=call_ingress,
                origin=call_ingress,
                expected_generation=call_generation,
                local_source=ha_origin,
                consume_pending_source=bool(preanswered),
                response_already_sent=bool(preanswered.get("final_response_sent", False)),
                answer_owner="ha_softphone" if ha_origin else "bridge",
                endpoint_id=origin_endpoint_id if ha_origin else "",
                source_endpoint_id=source_endpoint_id,
                dest_endpoint_id=winner.endpoint_id,
                media_client_id=origin_media_client_id,
            ),
        )
        if committed is None:
            await _close_outbound_leg(winner, bye_or_cancel=True)
            return
        session.update_metadata(connected_party=connected_party,
                                connected_display_name=connected_display_name(winner.client))
        publish_bridge_projection(
            hass,
            session,
            peer_name=connected_party,
            dialed_target=dialed_target,
            connected_party=connected_party,
            answered_by=connected_party,
            **committed.media_projection,
            sip_status_code=200,
            last_sip_event="SIP_RESPONSE",
            route_kind=route_kind,
            sip_uri=str(winner.uri),
        )
        if ha_origin:
            origin_leg = session.browser_participant(origin_endpoint_id)
            if origin_leg is None:
                raise RuntimeError("The committed group caller has no browser participant")
            observe_phone_leg_projection(
                hass,
                registry,
                session,
                origin_endpoint_id,
                CallState.IN_CALL.value,
                leg_id=origin_leg.leg_id,
                peer_name=connected_party,
                direction="outgoing",
                dest_call_id=committed.dest_call_id,
                dialed_target=dialed_target,
                connected_party=connected_party,
                answered_by=connected_party,
                **committed.browser_media_projection,
                audio_mode="full_duplex",
                route_kind=route_kind,
                sip_status_code=200,
                last_sip_event="SIP_RESPONSE",
                sip_uri=str(winner.uri),
            )
    except asyncio.CancelledError:
        _publish_group_failure(
            CallState.CANCELLED.value,
            TerminalReason.CANCELLED.value,
            "CANCEL",
        )
        await _rollback_route(TerminalReason.CANCELLED.value, settle=False)
        raise
    except Exception as err:
        _LOGGER.exception(
            "SIP ring group runtime failed call_id=%s: %s",
            invite.call_id,
            err,
        )
        _publish_group_failure(
            CallState.TRANSPORT_UNREACHABLE.value,
            TerminalReason.PROTOCOL_ERROR.value,
            "SIP_RESPONSE",
            500,
        )
        await _rollback_route(
            TerminalReason.PROTOCOL_ERROR.value,
            sip_status=500,
            settle=False,
        )
