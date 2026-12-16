# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Arbitrate source cancellation, rerouting and external answers against one running Dial."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
import logging
from typing import TYPE_CHECKING

from ...core.clock import wait_until
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from ..call.causes import TerminalReason
from .offers import (
    DialCandidate, DialDisposition, DialOutcome, ForkResult, ForkRetirement, LegCloseMode,
    WinnerCommit, reduce_dial_failures,
)

if TYPE_CHECKING:
    from .dial_fork import DialForkController

_LOGGER = logging.getLogger(__name__)


class ForkControlArbitration:
    """Own control tickets and workers while the original Dial schedules the branches."""

    def __init__(self, dial: DialForkController, controls: tuple[DialCandidate, ...]) -> None:
        self.dial = dial
        self.controls = controls
        self.deadline = dial.clock.time() + dial.overall_timeout
        self.attempted = tuple(candidate.candidate_id for candidate in dial.candidates)
        self.branch_task = create_deferred_task(
            dial.run_branches(lambda _candidate, _outcome: True, deadline=self.deadline),
            name="voip-dial-fork-branches",
        )
        self.control_tasks = {
            self._start_control(candidate): candidate for candidate in controls
        }
        dial.before_adopt = lambda: self.priority_result() is None
        self.termination = create_deferred_task(
            dial.session.termination_started.wait(), name="voip-dial-fork-control-termination",
        )
        self.closed_controls: set[DialCandidate] = set()
        self.branches_stopped = False
        self.retirement: ForkRetirement | None = None

    @staticmethod
    def _start_control(candidate: DialCandidate) -> asyncio.Task[DialOutcome]:
        return create_deferred_task(candidate.dial(), name=f"voip-dial-fork-control-{candidate.candidate_id}")

    async def close_controls(
        self, candidates: Iterable[DialCandidate] | None = None, mode: LegCloseMode = LegCloseMode.CLOSE,
    ) -> None:
        selected = self.controls if candidates is None else candidates
        remaining = tuple(candidate for candidate in selected if candidate not in self.closed_controls)
        self.closed_controls.update(remaining)
        await self.dial.close_candidates(remaining, mode)

    async def stop_branches(self) -> None:
        if self.branches_stopped:
            return
        self.branches_stopped = True
        if self.branch_task.done() and not self.branch_task.cancelled():
            result = self.branch_task.result()
            if result.winner is not None:
                await self.dial.close_candidates((result.winner,), LegCloseMode.BYE)
            return
        self.branch_task.cancel()
        settled, = await async_wait_for_cleanup(asyncio.gather(self.branch_task, return_exceptions=True))
        # Cancellation before the worker starts leaves its prepared offers
        # undrained. The shared Dial memoizes the exact closer per candidate.
        await self.dial.close_candidates(self.dial.branches, LegCloseMode.CANCEL_OR_BYE)
        if isinstance(settled, BaseException) and not isinstance(settled, asyncio.CancelledError):
            raise settled

    async def drain_workers(self) -> None:
        workers = (self.termination, self.branch_task, *self.control_tasks)
        for task in workers:
            if not task.done():
                task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        self.dial.before_adopt = None

    async def drain_retired(
        self, candidates: Iterable[DialCandidate], mode: LegCloseMode = LegCloseMode.CLOSE,
    ) -> None:
        errors: list[BaseException] = []
        try:
            await self.stop_branches()
        except BaseException as error:
            errors.append(error)
        try:
            await self.close_controls(candidates, mode)
        except BaseException as error:
            errors.append(error)
        finally:
            await self.drain_workers()
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Retired Dial workers failed to drain", errors)

    def priority_result(self) -> DialOutcome | None:
        ready = [
            task.result() for task in self.control_tasks
            if task.done() and not task.cancelled() and task.exception() is None
        ]
        for disposition in (DialDisposition.SOURCE_CANCELLED, DialDisposition.REROUTE):
            for outcome in ready:
                if outcome.disposition is disposition:
                    return outcome
        return None

    async def finish_control(self, outcome: DialOutcome) -> ForkResult:
        if outcome.disposition is DialDisposition.REROUTE and self.dial.retire is not None:
            self.retirement = self.dial.retire(lambda: self.drain_retired(self.controls))
            if self.retirement is not None:
                return ForkResult(outcome, attempted=self.attempted, retirement=self.retirement)
        await self.stop_branches()
        await self.close_controls()
        return ForkResult(outcome, attempted=self.attempted)

    async def run(self, commit_winner: WinnerCommit) -> ForkResult:
        dial = self.dial
        deadline = self.deadline
        attempted = self.attempted
        branch_task = self.branch_task
        control_tasks = self.control_tasks
        pending_controls = set(control_tasks)
        branch_result: ForkResult | None = None
        control_failures: list[DialOutcome] = []
        try:
            while pending_controls:
                if not dial.session.owns(dial.token):
                    await self.stop_branches()
                    await self.close_controls()
                    return ForkResult(DialOutcome(DialDisposition.CANCELLED), attempted=attempted)
                if branch_result is None and branch_task.done():
                    branch_result = branch_task.result()
                if (dial.branches and branch_result is not None and branch_result.winner is None
                        and not any(task.done() or control_tasks[task].keeps_offer_open for task in pending_controls)):
                    break
                timeout = max(0.0, deadline - dial.clock.time())
                if timeout <= 0 and not any(task.done() for task in pending_controls):
                    break
                waiters: set[asyncio.Task[object]] = {*pending_controls, self.termination}
                if branch_result is None or branch_result.winner is not None:
                    waiters.add(branch_task)
                done, _ = await wait_until(
                    waiters, deadline, clock=dial.clock,
                )
                if self.termination in done:
                    await self.stop_branches()
                    await self.close_controls()
                    return ForkResult(DialOutcome(DialDisposition.CANCELLED), attempted=attempted)
                if branch_task in done:
                    branch_result = branch_task.result()
                control = self.priority_result()
                if control is not None:
                    return await self.finish_control(control)
                answered_control = None
                for task, candidate in control_tasks.items():
                    if task not in done or task not in pending_controls:
                        continue
                    if task.cancelled():
                        pending_controls.discard(task)
                        continue
                    try:
                        outcome = task.result()
                    except Exception:
                        pending_controls.discard(task)
                        _LOGGER.debug("PBX route-control candidate failed", exc_info=True)
                        continue
                    if not outcome.answered:
                        pending_controls.discard(task)
                        control_failures.append(outcome)
                    elif answered_control is None:
                        pending_controls.discard(task)
                        answered_control = candidate, outcome
                    # Other same-turn answers remain ready. If this selection
                    # loses admission they still get their turn before timeout.
                if answered_control is not None:
                    winner, winner_outcome = answered_control
                    confirmed = (winner.confirm is None or await dial.confirm_candidate(winner, deadline))
                    if confirmed and self.priority_result() is None:
                        adoption = await dial.adopt_candidate(winner)
                        confirmed = adoption.answered
                        if not confirmed and adoption.disposition is DialDisposition.PROTOCOL_ERROR:
                            control_failures.append(adoption)
                    if not confirmed:
                        await dial.close_candidates((winner,), LegCloseMode.CLOSE)
                        for completed in tuple(control_tasks):
                            if control_tasks[completed] is winner and completed.done():
                                control_tasks.pop(completed)
                        dial.reopen_control(winner)
                        retry = self._start_control(winner)
                        control_tasks[retry] = winner
                        pending_controls.add(retry)
                        continue
                    control = self.priority_result()
                    if control is not None:
                        return await self.finish_control(control)
                    await self.stop_branches()
                    await self.close_controls(candidate for candidate in self.controls if candidate is not winner)
                    control = self.priority_result()
                    if control is not None:
                        return await self.finish_control(control)

                    if not dial.session.owns(dial.token) or not commit_winner(
                        winner,
                        winner_outcome,
                    ):
                        await self.close_controls((winner,))
                        return ForkResult(
                            DialOutcome(DialDisposition.CANCELLED),
                            attempted=attempted,
                        )
                    return ForkResult(
                        winner_outcome,
                        winner=winner,
                        attempted=attempted,
                    )
                if branch_result is not None and branch_result.winner is not None:
                    break
            result = branch_result or await branch_task
            if not dial.branches:
                if dial.clock.time() >= deadline:
                    await dial.prepare_timeout()
                result = ForkResult(reduce_dial_failures(
                    control_failures or [DialOutcome(DialDisposition.TIMEOUT, cause=TerminalReason.NO_ANSWER)]
                ), attempted=attempted)
            control = self.priority_result()
            if control is not None:
                return await self.finish_control(control)
            await self.close_controls()
            control = self.priority_result()
            if control is not None:
                return await self.finish_control(control)
            if result.winner is not None and (not dial.session.owns(dial.token) or not commit_winner(
                result.winner,
                result.outcome,
            )):
                await self.stop_branches()
                return ForkResult(
                    DialOutcome(DialDisposition.CANCELLED),
                    attempted=result.attempted,
                )
            return result
        except BaseException as failure:
            # Publication and cleanup failures can occur with live offers on
            # either side. Drain both inventories before reporting the error.
            cleanup = dial.session.create_cleanup_task(
                self.drain_retired(self.controls, LegCloseMode.CANCEL_OR_BYE), name="voip-dial-control-abort",
            )
            try:
                await async_wait_for_cleanup(cleanup)
            except BaseException as cleanup_failure:
                if cleanup_failure is not failure:
                    raise BaseExceptionGroup("Dial control and cleanup failed", [failure, cleanup_failure]) from None
            raise
        finally:
            if self.retirement is None:
                cleanup = dial.session.create_cleanup_task(self.drain_workers(), name="voip-dial-fork-drain")
                await async_wait_for_cleanup(cleanup)
