# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Arbitrate a pickup alongside the existing Dial candidates and route controls."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping

from ..call.session import CallSession
from ..call.causes import TerminalReason
from .dial_attempt import DialAttempt
from .dial_fork import DialForkController
from .live import LiveOffers
from .offers import DialCandidate, ForkResult, ForkRetirement, WinnerCommit
from ..plan.ring_settings import ForkStrategy


async def run_pickup_fork[Payload](
    session: CallSession, candidates: list[DialCandidate], payloads: Mapping[str, Payload], *,
    invite: object | None, commit_winner: WinnerCommit,
    adopt_winner: Callable[[object], bool | Awaitable[bool]],
    strategy: ForkStrategy = ForkStrategy.PARALLEL,
    tier_strategies: Mapping[int, ForkStrategy | str] | None = None,
    overall_timeout: float = float("inf"), step_timeout: float | None = None,
    live: LiveOffers | None = None,
    before_timeout: Callable[[], Awaitable[None]] | None = None,
) -> tuple[ForkResult, DialAttempt]:
    """Capture the admitted Dial before a control or external answer can suspend."""
    gate = session.artifacts.dial_attempt
    if not isinstance(gate, DialAttempt):
        raise RuntimeError("The call has no admitted Dial attempt")
    gate.invite = invite
    prepare_timeout = before_timeout

    async def expired(cause: TerminalReason) -> None:
        gate.expire()
        if prepare_timeout is not None and cause in (TerminalReason.NO_ANSWER, TerminalReason.TIMEOUT):
            await prepare_timeout()
    async def adopt_external() -> bool:
        answer = gate.current
        if answer is None:
            return False
        if answer.adoption is not None:
            gate.accept_committed(answer.adoption)
            return True
        if answer.payload is None:
            return False
        return await gate.commit_offer(answer.payload, adopt_winner)

    def retire_route(drain: Callable[[], Awaitable[None]]) -> ForkRetirement | None:
        # Application adoption can already have revoked this window. It owns
        # its committed continuation; the old fork then only drains its I/O.
        return gate.retire_for_route(drain) if (
            gate.routing_current or gate.retirement_requested) else None

    candidates = gate.bind_candidates(candidates, payloads, adopt_winner, gate.owns_adoption)
    candidate = DialCandidate(
        "external:pickup", gate.dial, gate.reject, control=True, confirm=gate.confirm,
        adopt=adopt_external,
        transferred=lambda: gate.current is not None and gate.owns_adoption(gate.current.payload),
        keeps_offer_open=False,
    )
    candidates.append(candidate)
    # DialAttempt owns its cleanup under the admitted operation's identity.
    # A committed fork may still be draining when the next route starts;
    # registering it again under the call ID blocks that successor.
    result = None
    try:
        result = await DialForkController(session, candidates,
            live=live, before_timeout=expired, retire=retire_route, strategy=strategy,
            tier_strategies=tier_strategies, overall_timeout=overall_timeout, step_timeout=step_timeout).run(commit_winner)
        if result.winner is not None:
            if result.winner is candidate:
                if gate.current is None:
                    raise RuntimeError("The winning pickup no longer has an offer")
                payload: object = gate.current.payload
            else:
                payload = payloads[result.winner.candidate_id]
            receipt = gate.adoption.result() if gate.adoption.done() else None
            if (receipt is None or receipt.payload is not payload
                    or gate.adoptions.get(id(payload)) is not receipt):
                raise RuntimeError("The Dial selected an offer without its committed participation")
            # Completing a committed answer can unblock a successor before
            # this fork finishes draining. This is the exact adoption record,
            # not renewed authority over the successor's call or media.
            gate.selected_candidate = result.winner
        else:
            gate.fail_adoption()
        return result, gate
    finally:
        if result is None:
            gate.fail_adoption()
        if result is None or result.retirement is None:
            await gate.close_offers()
