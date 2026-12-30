# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""PBX outbound forking with deterministic winner and stale-call rollback."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
import logging
import math
from typing import overload

from .live import LiveInventory, LiveOffers
from .tier_schedule import AcceptedCandidates, TierSchedule
from .offers import (
    DialAcceptance,
    DialCandidate,
    DialDisposition,
    DialOutcome,
    ForkAllResult,
    ForkResult,
    ForkRetirement as ForkRetirement,
    LegCloseMode,
    RetireFork,
    WinnerCommit,
    reduce_dial_failures,
)
from ..plan.ring_settings import ForkStrategy
from ..call.session import CallToken, CallSession
from ..call.causes import TerminalReason
from ...core.media_address import MediaDiscoveryError
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.worker_tasks import WorkerTasks
from ...core.clock import Clock, EventLoopClock, wait_until


_LOGGER = logging.getLogger(__name__)


class DialForkController:
    """Run one bounded fork while a call-generation token remains current."""

    def __init__(
        self,
        session: CallSession,
        candidates: Iterable[DialCandidate],
        *,
        strategy: ForkStrategy = ForkStrategy.PARALLEL,
        tier_strategies: Mapping[int, ForkStrategy | str] | None = None,
        overall_timeout: float = float("inf"),
        step_timeout: float | None = None,
        clock: Clock | None = None,
        before_timeout: Callable[[TerminalReason], Awaitable[None]] | None = None,
        retire: RetireFork | None = None,
        live: LiveOffers | None = None,
    ) -> None:
        self.session = session
        self.clock = clock if clock is not None else (
            session.state_runtime.clock if session.state_runtime is not None else EventLoopClock())
        self.before_adopt: Callable[[], bool] | None = None
        self.before_timeout = before_timeout
        self.retire = retire
        self.live = live
        self._candidate_cleanup: dict[DialCandidate, asyncio.Task[None]] = {}
        self.token: CallToken = session.token
        self.candidates = tuple(
            sorted(candidates, key=lambda item: (item.tier, item.order, item.candidate_id))
        )
        if len({candidate.candidate_id for candidate in self.candidates}) != len(
            self.candidates
        ):
            raise ValueError("dial candidate IDs must be unique")
        if isinstance(overall_timeout, bool) or math.isnan(float(overall_timeout)) or float(overall_timeout) <= 0:
            raise ValueError("fork timeouts must be positive")
        self.strategy = ForkStrategy(strategy)
        self.tier_strategies = {
            int(tier): ForkStrategy(tier_strategy)
            for tier, tier_strategy in (tier_strategies or {}).items()
        }
        self.overall_timeout = float(overall_timeout)
        self.branches = tuple(candidate for candidate in self.candidates if not candidate.control)
        tiers = {candidate.tier for candidate in self.branches}
        needs_step = (self.strategy is ForkStrategy.SEQUENTIAL or len(tiers) > 1
                      or any(self.tier_strategies.get(tier) is ForkStrategy.SEQUENTIAL for tier in tiers))
        if step_timeout is None:
            if needs_step:
                raise ValueError("sequential and tiered forks require an explicit step_timeout")
            self.step_timeout = None
        elif (isinstance(step_timeout, bool) or not isinstance(step_timeout, (int, float))
              or not math.isfinite(step_timeout) or step_timeout <= 0):
            raise ValueError("fork step_timeout must be positive and finite")
        else:
            self.step_timeout = float(step_timeout)

    async def prepare_timeout(self, cause: TerminalReason = TerminalReason.NO_ANSWER) -> None:
        prepare, self.before_timeout = self.before_timeout, None
        if prepare is not None:
            await prepare(cause)

    def _begin_close(
        self,
        candidate: DialCandidate,
        mode: LegCloseMode,
        worker: asyncio.Task[DialOutcome] | None = None,
    ) -> asyncio.Task[None] | None:
        """Retain the cancelled worker and its exact resources through final settlement."""
        if candidate in self._candidate_cleanup:
            return self._candidate_cleanup[candidate]
        if candidate.transferred is not None and candidate.transferred():
            return None

        async def drain() -> None:
            # A redirect worker can itself own a child Dial that must finish
            # unwinding before its parent offer releases any resources.
            if worker is not None:
                if not worker.done():
                    await asyncio.gather(worker, return_exceptions=True)
                if candidate.transferred is not None and candidate.transferred():
                    return
            await candidate.close(mode)

        cleanup = self.session.create_cleanup_task(drain(),
            name=f"voip-dial-candidate-close:{candidate.candidate_id}")
        self._candidate_cleanup[candidate] = cleanup
        return cleanup

    async def close_candidates(
        self,
        candidates: Iterable[DialCandidate],
        mode: LegCloseMode,
    ) -> None:
        owners = [task for candidate in dict.fromkeys(candidates)
                  if (task := self._begin_close(candidate, mode)) is not None]
        if not owners:
            return

        async def _close() -> None:
            results = await asyncio.gather(*owners, return_exceptions=True)
            errors = [result for result in results if isinstance(result, BaseException)]
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise BaseExceptionGroup("Dial candidate cleanup failed", errors)

        cleanup = self.session.create_cleanup_task(_close(), name="voip-dial-fork-cleanup")
        await async_wait_for_cleanup(cleanup)

    async def run_all(self, commit: WinnerCommit, *, limit: int | None = None,
                      independent_memberships: bool = False) -> ForkAllResult:
        """Use ordinary tier/ordered launch with explicit many-answer adoption.

        A conference adopts independent membership at each commit. Cancelling
        its remaining offers cannot reclaim members already owned by the room.
        Paging keeps its application lifetime for the adopted output set.
        """
        if any(candidate.control for candidate in self.candidates):
            raise ValueError("Retain-all admission does not accept route-control branches")
        accepted = AcceptedCandidates(self.candidates, lambda: self.session.owns(self.token),
            self.close_candidates, commit,
            DialAcceptance(limit=limit, independent_memberships=independent_memberships))
        return await self.run_branches(commit, accepted=accepted)

    async def _wait_for_cleanup_or_termination(
        self,
        cleanup: asyncio.Task[None],
    ) -> bool:
        """Return true when source termination began before cleanup committed."""

        await async_wait_for_cleanup(cleanup)
        return self.session.termination_started.is_set() or not self.session.owns(self.token)

    @overload
    async def run_branches(self, commit_winner: WinnerCommit, *, deadline: float | None = None,
                              accepted: None = None) -> ForkResult: ...

    @overload
    async def run_branches(self, commit_winner: WinnerCommit, *, deadline: float | None = None,
                              accepted: AcceptedCandidates) -> ForkAllResult: ...

    async def run_branches(self, commit_winner: WinnerCommit, *, deadline: float | None = None,
                              accepted: AcceptedCandidates | None = None) -> ForkResult | ForkAllResult:
        """Run media branches which do not include route-control waiters."""

        # A controlled Dial admits the call before deferring its branches.
        # Hangup can win that turn while the prepared offers still need closing.
        if accepted is not None:
            self.session.ensure_live(self.token)
        elif not self.session.owns(self.token):
            await self.close_candidates(self.branches, LegCloseMode.CANCEL_OR_BYE)
            return ForkResult(DialOutcome(DialDisposition.CANCELLED))
        if not self.branches:
            return ForkAllResult(()) if accepted is not None else ForkResult(reduce_dial_failures([]))
        deadline = self.clock.time() + self.overall_timeout if deadline is None else deadline
        attempted: list[str] = []
        failures: list[DialOutcome] = []
        all_candidates = set(self.branches)
        live = None
        if self.live is not None and accepted is None:
            live = LiveInventory(self.live, all_candidates, attempted,
                {candidate.candidate_id for candidate in self.candidates}, self._begin_close)
        schedule = TierSchedule(self.session, self.token, self.clock, deadline, self.step_timeout,
            self.prepare_timeout, self.close_candidates, self.adopt_candidate, live)
        winner: DialCandidate | None = None
        winner_outcome: DialOutcome | None = None

        tiers = sorted({candidate.tier for candidate in self.branches})
        try:
            for tier_index, tier in enumerate(tiers):
                tier_candidates = tuple(
                    candidate for candidate in self.branches if candidate.tier == tier
                )
                attempted.extend(candidate.candidate_id for candidate in tier_candidates)
                strategy = self.tier_strategies.get(tier, self.strategy)
                if strategy is ForkStrategy.PARALLEL:
                    tier_deadline = deadline
                    if tier_index + 1 < len(tiers):
                        assert self.step_timeout is not None
                        tier_deadline = min(deadline, self.clock.time() + self.step_timeout)
                    winner, control, tier_failures = await schedule.parallel(
                        tier_candidates,
                        tier_deadline, accepted,
                    )
                else:
                    winner, control, tier_failures = await schedule.sequential(
                        tier_candidates,
                        deadline, accepted,
                    )
                failures.extend(tier_failures)
                if control is not None and control.disposition in {
                    DialDisposition.CANCELLED,
                    DialDisposition.SOURCE_CANCELLED,
                    DialDisposition.REROUTE,
                }:
                    if accepted is not None:
                        raise asyncio.CancelledError
                    await self.close_candidates(
                        all_candidates,
                        LegCloseMode.CANCEL_OR_BYE,
                    )
                    return ForkResult(control, attempted=tuple(attempted))
                if winner is not None:
                    winner_outcome = control
                    break

            if accepted is not None:
                await accepted.close(all_candidates - accepted.accepted)
                missing = DialOutcome(DialDisposition.CANCELLED if winner is not None
                    else DialDisposition.TIMEOUT, cause=TerminalReason.CANCELLED
                    if winner is not None else TerminalReason.NO_ANSWER)
                return accepted.result(missing)

            if winner is None or winner_outcome is None:
                await self.close_candidates(all_candidates, LegCloseMode.CLOSE)
                return ForkResult(
                    reduce_dial_failures(failures),
                    attempted=tuple(attempted),
                )

            losers = all_candidates - {winner}
            cleanup = self.session.create_cleanup_task(
                self.close_candidates(losers, LegCloseMode.ANSWERED_ELSEWHERE),
                name="voip-dial-fork-loser-barrier",
            )
            source_terminated = await self._wait_for_cleanup_or_termination(cleanup)
            if (source_terminated or not self.session.owns(self.token)
                    or not commit_winner(winner, winner_outcome)):
                await self.close_candidates((winner,), LegCloseMode.BYE)
                return ForkResult(DialOutcome(DialDisposition.CANCELLED), attempted=tuple(attempted))
            return ForkResult(
                winner_outcome,
                winner=winner,
                attempted=tuple(attempted),
            )
        except BaseException:
            if accepted is not None:
                retained = accepted.accepted if accepted.policy.independent_memberships else set()
                await accepted.close(all_candidates - retained)
            else:
                await self.close_candidates(all_candidates, LegCloseMode.CANCEL_OR_BYE)
            raise

    async def adopt_candidate(self, candidate: DialCandidate, deadline: float | None = None) -> DialOutcome:
        """Confirm an offer if requested, then adopt only while its Call still owns it."""
        confirmed = deadline is None or await self.confirm_candidate(candidate, deadline)
        if confirmed and self.session.owns(self.token) and (self.before_adopt is None or self.before_adopt()):
            try:
                if candidate.adopt is None or await candidate.adopt():
                    return DialOutcome(DialDisposition.ANSWERED)
            except MediaDiscoveryError as error:
                # The destination answered. A local media failure must not
                # trigger that account's unavailable or no-answer diversion.
                return DialOutcome(DialDisposition.UNAVAILABLE, reason=str(error), cause=TerminalReason.ROUTE_FAILED)
            except Exception as error:
                _LOGGER.debug("Dial candidate commit failed candidate=%s", candidate.candidate_id, exc_info=True)
                return DialOutcome(DialDisposition.PROTOCOL_ERROR, reason=str(error))
        return DialOutcome(DialDisposition.CANCELLED, reason="answer_preparation_failed")

    async def confirm_candidate(self, candidate: DialCandidate, deadline: float) -> bool:
        """Confirm preparation while the source and remaining answerers stay owned."""
        if candidate.confirm is None:
            return self.session.owns(self.token)
        if not self.session.owns(self.token):
            return False
        preparation = WorkerTasks()
        try:
            confirmation = preparation.start(candidate.confirm(), name="voip-fork-confirm")
            termination = preparation.start(self.session.termination_started.wait(),
                name="voip-fork-confirm-call-end")
            done, _ = await wait_until(
                (confirmation, termination), deadline, clock=self.clock,
            )
            if termination in done or not self.session.owns(self.token):
                return False
            if confirmation not in done or confirmation.cancelled():
                return False
            try:
                return bool(confirmation.result())
            except Exception:
                _LOGGER.debug("PBX candidate confirmation failed", exc_info=True)
                return False
        finally:
            await preparation.close()

    def reopen_control(self, candidate: DialCandidate) -> None:
        """A rearmed control mailbox will own a new ticket and a new closer."""
        cleanup = self._candidate_cleanup.get(candidate)
        if not candidate.control or cleanup is None or not cleanup.done():
            raise RuntimeError("The previous control ticket has not settled")
        cleanup.result()
        self._candidate_cleanup.pop(candidate)

    async def run(self, commit_winner: WinnerCommit) -> ForkResult:
        """Admit one branch schedule and arbitrate any external control offers."""
        self.session.ensure_live(self.token)
        controls = tuple(candidate for candidate in self.candidates if candidate.control)
        if not controls:
            return await self.run_branches(commit_winner)
        from .control import ForkControlArbitration

        return await ForkControlArbitration(self, controls).run(commit_winner)
