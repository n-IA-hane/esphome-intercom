# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Dial fork adapters for PBX ring-group calls."""

from __future__ import annotations

from ....drivers.ws.dial import DocumentOffers

from functools import partial

import asyncio
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from ....core.sip_transaction import DEFAULT_SIP_INVITE_TIMEOUT, SIP_TIMER_B
from ....pbx.dial.dial_fork import (
    DialCandidate,
    DialDisposition,
    DialOutcome,
    LegCloseMode,
)
from ....drivers.ws.dial import BrowserLeg
from ....drivers.sip.outbound_attempts import OutboundLeg, async_close_outbound_leg, async_retire_outbound_offer, sip_candidate_id
from ....drivers.sip.outbound_dial import async_dial_outbound_leg, expired_invite
from ....pbx.call.causes import TerminalReason

if TYPE_CHECKING:
    from ....pbx.dial.dial_attempt import DialAttempt
    from .group_candidates import PreflightFailure
    from ....pbx.call.media_capabilities import SourceMediaCapabilities
    from ....pbx.call.claims import EndpointClaimReceipt

ForkPayload = OutboundLeg | BrowserLeg


def account_offer_outcome(results: list[DialOutcome], *, pending: bool) -> str:
    """Reduce the account's typed branch results for its queue policy."""
    from ....pbx.dial.dial_fork import reduce_dial_failures

    if pending or any(item.disposition is DialDisposition.TIMEOUT for item in results):
        return TerminalReason.TIMEOUT
    outcome = reduce_dial_failures(results)
    return outcome.terminal_reason or TerminalReason.TRANSPORT_UNREACHABLE


def build_offer_candidates(
    *,
    attempts: list[OutboundLeg],
    browser_legs: list[BrowserLeg],
    preflight_failures: list[PreflightFailure],
    dial_sip: Callable[[OutboundLeg], Awaitable[DialOutcome]],
    close_sip: Callable[[OutboundLeg, LegCloseMode], Awaitable[None]],
    browser_candidate: Callable[[BrowserLeg], DialCandidate | None] | None = None,
    before_close_sip: Callable[[OutboundLeg, LegCloseMode], None] | None = None,
    adopt_sip: Callable[[OutboundLeg], Awaitable[bool]] | None = None,
) -> tuple[list[DialCandidate], dict[str, ForkPayload]]:
    """Adapt admitted account branches once; callers select first or all answers.

    Transport callbacks own signaling and media preparation. Source routing and
    pickup controls are added only by the ordinary-call adapter, never paging.
    """
    candidates: list[DialCandidate] = []
    payloads: dict[str, ForkPayload] = {}
    for candidate_id, endpoint_id, disposition, tier, order in preflight_failures:
        async def dial_preflight(result=disposition):
            return DialOutcome(result)

        async def close_preflight(_mode):
            return None

        candidates.append(DialCandidate(candidate_id, dial_preflight, close_preflight,
            tier=tier, order=order, endpoint_id=endpoint_id))

    for attempt in attempts:
        candidate_id = sip_candidate_id(attempt)
        payloads[candidate_id] = attempt

        async def dial(outbound=attempt):
            return await dial_sip(outbound)

        async def close(mode, outbound=attempt):
            await close_sip(outbound, mode)

        def prepare_close(mode, outbound=attempt):
            if before_close_sip is not None:
                before_close_sip(outbound, mode)

        candidates.append(DialCandidate(candidate_id, dial, close,
            tier=attempt.tier, order=attempt.order, endpoint_id=attempt.endpoint_id,
            on_expiry=partial(expired_invite, attempt.client),
            adopt=partial(adopt_sip, attempt) if adopt_sip is not None else None,
            before_close=prepare_close if before_close_sip is not None else None))

    if browser_candidate is not None:
        for leg in browser_legs:
            candidate = browser_candidate(leg)
            if candidate is not None:
                candidates.append(candidate)
                payloads[candidate.candidate_id] = leg
    return candidates, payloads


def live_sip_candidate(
    leg: OutboundLeg, *, attempts: list[OutboundLeg], payloads: dict[str, ForkPayload],
    dial_sip: Callable[[OutboundLeg], Awaitable[DialOutcome]],
    close_sip: Callable[[OutboundLeg, LegCloseMode], Awaitable[None]],
    before_close_sip: Callable[[OutboundLeg, LegCloseMode], None] | None = None,
    redirected_attempts: list[OutboundLeg] | None = None,
) -> DialCandidate:
    """Publish a prepared contact only when the scheduler actually starts dialing it."""
    candidate_id = sip_candidate_id(leg)
    if candidate_id in payloads:
        raise ValueError("Duplicate live contact candidate")

    async def dial(outbound: OutboundLeg) -> DialOutcome:
        attempts.append(outbound)
        if redirected_attempts is not None:
            redirected_attempts.append(outbound)
        payloads[candidate_id] = outbound
        return await dial_sip(outbound)

    candidates, _ = build_offer_candidates(
        attempts=[leg], browser_legs=[], preflight_failures=[],
        dial_sip=dial, close_sip=close_sip, before_close_sip=before_close_sip,
    )
    return candidates[0]


def build_ring_group_fork(
    *,
    sip_port: int,
    session,
    document_current,
    prepare_browser,
    prepare_sip_offer=None,
    source_capabilities: SourceMediaCapabilities | None = None,
    on_adopt=None,
    route_future: asyncio.Future,
    attempts: list[OutboundLeg],
    browser_legs: list[BrowserLeg],
    preflight_failures: list[PreflightFailure],
    on_ringing: Callable[[], None] | None = None,
    on_leg_state: Callable[[OutboundLeg, str], None] | None = None,
    on_leg_outcome: Callable[[OutboundLeg, DialOutcome], None] | None = None,
    on_leg_close: Callable[[OutboundLeg, LegCloseMode], Awaitable[None]] | None = None,
    ring_timeout: float | None = None,
    invite_timeout: float | None = None,
    follow_redirect: Callable[..., Awaitable[DialOutcome]] | None = None,
    claims: tuple[EndpointClaimReceipt, ...] = (),
    bind_live_sip: Callable[[Callable[[OutboundLeg], DialCandidate]], None] | None = None,
) -> tuple[
    list[DialCandidate],
    dict[str, ForkPayload],
    DialAttempt,
]:
    """Adapt prepared branches to the common deterministic fork controller."""

    initial_budget = min(SIP_TIMER_B, DEFAULT_SIP_INVITE_TIMEOUT if invite_timeout is None else invite_timeout)
    if ring_timeout is not None:
        initial_budget = min(initial_budget, ring_timeout)
    ringing_published = False

    from ....pbx.dial.dial_attempt import DialAttempt
    attempt_owner = DialAttempt(session, offers=DocumentOffers(current=document_current, prepare=prepare_browser, legs=browser_legs, late_answers=True),
        on_adopt=on_adopt, route_future=route_future, claims=claims,
        attempts=attempts, invite=None, on_leg_state=on_leg_state,
        source_capabilities=source_capabilities)

    async def _wait_control():
        # Only source cancellation / rerouting resolves the control mailbox.
        # Browser answers and candidate failures have their own document offer.
        decision = await asyncio.shield(route_future)
        from ....pbx.call.route_selection import RouteChoice
        choice = RouteChoice.from_payload(decision)
        if choice.action in {"forward", "bridge"}:
            return "reroute", choice
        if choice.action == "cancel":
            return "cancelled", choice
        return "declined", choice

    async def _dial_sip(
        outbound: OutboundLeg,
    ) -> DialOutcome:
        nonlocal ringing_published
        if prepare_sip_offer is not None:
            prepare_sip_offer(outbound, attempt_owner)
        if outbound.redirect_pending and follow_redirect is not None:
            outbound.redirect_pending = False
            redirected = await follow_redirect(outbound, _dial_sip)
            if redirected is not None:
                return redirected
            return DialOutcome(DialDisposition.UNAVAILABLE, cause=TerminalReason.UNAVAILABLE)
        def state_changed(state):
            nonlocal ringing_published
            if on_leg_state is not None:
                on_leg_state(outbound, state)
            if state == "remote_ringing" and on_ringing is not None and not ringing_published:
                ringing_published = True
                on_ringing()

        if not attempt_owner.account_offered(outbound.endpoint_id):
            return DialOutcome(DialDisposition.CANCELLED)
        # The fork owns the ringing deadline and prepares any no-answer
        # destination before retiring the offer. A second timer here could
        # cancel this leg while voicemail is still loading its archive.
        outcome = await async_dial_outbound_leg(
            outbound, invite_timeout=initial_budget, on_state=state_changed)
        if outbound.client.last_sip_status_code == 302 and follow_redirect is not None:
            redirected = await follow_redirect(outbound, _dial_sip)
            if redirected is not None:
                return redirected
        if on_leg_outcome is not None:
            on_leg_outcome(outbound, outcome)
        return outcome

    async def _close_sip(
        outbound: OutboundLeg,
        mode: LegCloseMode,
    ) -> None:
        if mode is LegCloseMode.ANSWERED_ELSEWHERE:
            outbound.client.cancel_reason = "answered_elsewhere"
        try:
            try:
                await async_retire_outbound_offer(outbound)
            finally:
                if on_leg_close is not None:
                    await on_leg_close(outbound, mode)
                else:
                    await async_close_outbound_leg(
                        outbound, bye_or_cancel=mode is not LegCloseMode.CLOSE,
                    )
        finally:
            if on_leg_state is not None:
                on_leg_state(outbound, "closed")

    def _prepare_close(outbound: OutboundLeg, mode: LegCloseMode) -> None:
        if mode is LegCloseMode.ANSWERED_ELSEWHERE:
            outbound.client.cancel_reason = "answered_elsewhere"

    fork_candidates, candidate_payloads = build_offer_candidates(
        attempts=attempts, browser_legs=browser_legs, preflight_failures=preflight_failures,
        dial_sip=_dial_sip, close_sip=_close_sip, before_close_sip=_prepare_close,
        browser_candidate=attempt_owner.offers.candidate,
    )

    if bind_live_sip is not None:
        def add_contact(leg: OutboundLeg) -> DialCandidate:
            return live_sip_candidate(
                leg, attempts=attempts, payloads=candidate_payloads,
                dial_sip=_dial_sip, close_sip=_close_sip, before_close_sip=_prepare_close,
            )

        bind_live_sip(add_contact)

    control_tier = min(
        (candidate.tier for candidate in fork_candidates),
        default=0,
    )
    control_candidate_id = "caller:route-control"

    async def _dial_control() -> DialOutcome:
        result, selected = await _wait_control()
        if result == "cancelled":
            return DialOutcome(
                DialDisposition.SOURCE_CANCELLED,
                reason=result,
                termination_intent=selected.termination_intent,
            )
        return DialOutcome(DialDisposition.REROUTE if result == "reroute" else DialDisposition.DECLINED,
            termination_intent=selected.termination_intent)

    async def _close_control(_mode: LegCloseMode) -> None:
        # A cancelled child waiter cannot cancel its owner's decision. Once
        # the fork itself closes this offer, no late answer may reuse it.
        if not route_future.done():
            route_future.cancel()

    fork_candidates.append(
        DialCandidate(
            control_candidate_id,
            _dial_control,
            _close_control,
            tier=control_tier,
            order=-2,
            control=True,
            keeps_offer_open=False,
        )
    )
    session.state_changed()
    return fork_candidates, candidate_payloads, attempt_owner
