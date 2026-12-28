# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Launch one ordered or parallel offer tier against the same deadline and acceptance policy."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
import logging

from ...core.clock import Clock, wait_until
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.worker_tasks import WorkerTasks
from ..call.causes import TerminalReason
from ..call.session import CallSession, CallToken
from .live import LiveInventory, LiveStep
from .offers import (
    DialAcceptance, DialCandidate, DialDisposition, DialOutcome, ForkAllResult, LegCloseMode, WinnerCommit,
    reduce_dial_failures,
)

_LOGGER = logging.getLogger(__name__)
type CandidateCleanup = Callable[[Iterable[DialCandidate], LegCloseMode], Awaitable[None]]


def _expiry_reason(failures: list[DialOutcome]) -> TerminalReason:
    reason = reduce_dial_failures(failures).terminal_reason
    assert reason is not None  # Accepted and rerouted branches never expire.
    return reason


class AcceptedCandidates:
    """Result policy used by the same launch engine as a first-answer call."""

    def __init__(self, candidates: tuple[DialCandidate, ...], current: Callable[[], bool],
                 close: CandidateCleanup, commit: WinnerCommit, policy: DialAcceptance) -> None:
        self.candidates = candidates
        self.current = current
        self.close_candidates = close
        self.commit = commit
        self.policy = policy
        self.outcomes: dict[str, tuple[DialCandidate, DialOutcome]] = {}
        self.accepted: set[DialCandidate] = set()
        self.closed: set[DialCandidate] = set()

    async def record(self, candidate: DialCandidate, outcome: DialOutcome) -> bool:
        if outcome.answered:
            try:
                if (not self.current()
                        or not self.commit(candidate, outcome)):
                    outcome = DialOutcome(DialDisposition.CANCELLED)
            except Exception:
                _LOGGER.debug("Dial adoption failed candidate=%s", candidate.candidate_id, exc_info=True)
                outcome = DialOutcome(DialDisposition.PROTOCOL_ERROR)
        self.outcomes[candidate.candidate_id] = (candidate, outcome)
        if outcome.answered:
            self.accepted.add(candidate)
        else:
            await self.close((candidate,))
        return (outcome.answered and self.policy.limit is not None
            and len(self.accepted) >= self.policy.limit)

    async def close(self, candidates: Iterable[DialCandidate]) -> None:
        pending = set(candidates) - self.closed
        self.closed.update(pending)
        await self.close_candidates(pending, LegCloseMode.CANCEL_OR_BYE)

    def result(self, missing: DialOutcome) -> ForkAllResult:
        return ForkAllResult(tuple(self.outcomes.get(candidate.candidate_id,
            (candidate, missing)) for candidate in self.candidates))


@dataclass(frozen=True, slots=True)
class TierSchedule:
    session: CallSession
    token: CallToken
    clock: Clock
    deadline: float
    step_timeout: float | None
    prepare_timeout: Callable[[TerminalReason], Awaitable[None]]
    close_candidates: CandidateCleanup
    prepare_answer: Callable[[DialCandidate, float], Awaitable[DialOutcome]]
    live: LiveInventory | None = None

    async def parallel(
        self,
        candidates: tuple[DialCandidate, ...],
        deadline: float,
        accepted: AcceptedCandidates | None = None,
    ) -> tuple[DialCandidate | None, DialOutcome | None, list[DialOutcome]]:
        if not self.session.owns(self.token):
            return None, DialOutcome(DialDisposition.CANCELLED), []
        tasks: dict[asyncio.Task[DialOutcome], DialCandidate] = {}
        failures: list[DialOutcome] = []
        tier = WorkerTasks()
        live = None
        placeholders: set[asyncio.Task[DialOutcome]] = set()
        exhausted = False
        try:
            termination = tier.start(self.session.termination_started.wait(),
                name="voip-dial-fork-termination-wait")

            async def hold_for_refresh() -> DialOutcome:
                # Retain this endpoint and tier only through the current refresh.
                pending_refresh: asyncio.Future[DialOutcome] = asyncio.get_running_loop().create_future()
                return await pending_refresh

            async def dial_added(candidate: DialCandidate, step: LiveStep) -> DialOutcome:
                outcome = await candidate.dial()
                # A second move can revoke the replacement before it sends INVITE.
                # Admit the update already in flight without waiting for a future one.
                if outcome.disposition is DialDisposition.CANCELLED and (step.changed.is_set() or step.refreshing):
                    task = asyncio.current_task()
                    if task is not None and not task.cancelling():
                        placeholders.add(task)
                        return await hold_for_refresh()
                return outcome

            for candidate in candidates:
                stale = self.live is not None and self.live.stale(candidate)
                worker = tier.start(hold_for_refresh() if stale else candidate.dial(),
                    name=f"voip-dial-fork-{candidate.candidate_id}")
                if stale:
                    placeholders.add(worker)
                tasks[worker] = candidate
            pending = set(tasks)
            if self.live is not None and any(item.endpoint_id for item in candidates):
                live = LiveStep(self.live, tasks)
            while pending:
                if not self.session.owns(self.token):
                    return None, DialOutcome(DialDisposition.CANCELLED), failures
                timeout = max(0.0, deadline - self.clock.time())
                if timeout <= 0:
                    failures.extend(tasks[task].expired() for task in pending)
                    if deadline == self.deadline:
                        await self.prepare_timeout(_expiry_reason(failures))
                    exhausted = True
                    return None, None, failures
                waiters = {*pending, termination}
                if live is not None:
                    waiters.add(live.worker)
                done, _ = await wait_until(waiters, deadline, clock=self.clock)
                if self.session.termination_started.is_set():
                    return None, DialOutcome(DialDisposition.CANCELLED), failures
                completed = [
                    task for task in tasks if task in done
                ]
                batch: list[tuple[DialCandidate, DialOutcome]] = []
                pending.difference_update(completed)
                for task in completed:
                    candidate = tasks[task]
                    try:
                        outcome = task.result()
                    except asyncio.CancelledError:
                        outcome = DialOutcome(DialDisposition.CANCELLED)
                    except Exception:
                        _LOGGER.debug(
                            "PBX fork dial failed candidate=%s",
                            candidate.candidate_id,
                            exc_info=True,
                        )
                        outcome = DialOutcome(DialDisposition.PROTOCOL_ERROR)
                    batch.append((candidate, outcome))
                for control_disposition in (
                    DialDisposition.SOURCE_CANCELLED,
                    DialDisposition.REROUTE,
                ):
                    control = next(
                        (
                            outcome
                            for _candidate, outcome in batch
                            if outcome.disposition is control_disposition
                        ),
                        None,
                    )
                    if control is not None:
                        return None, control, failures
                for candidate, outcome in batch:
                    if outcome.answered:
                        adoption = await self.prepare_answer(candidate, deadline)
                        if adoption.answered:
                            if accepted is not None:
                                if await accepted.record(candidate, outcome):
                                    return candidate, outcome, failures
                                continue
                            for loser in tasks.values():
                                if loser is not candidate and loser.before_close is not None:
                                    loser.before_close(LegCloseMode.ANSWERED_ELSEWHERE)
                            return candidate, outcome, failures
                        if live is not None:
                            live.inventory.begin_close(candidate, LegCloseMode.CLOSE, None)
                        elif accepted is None:
                            await self.close_candidates((candidate,), LegCloseMode.CLOSE)
                        outcome = adoption
                    if accepted is not None:
                        await accepted.record(candidate, outcome)
                    failures.append(outcome)
                if (live is not None and live.worker in done and pending
                        and self.clock.time() < deadline and self.session.owns(self.token)):
                    for item in live.take():
                        new = item.candidate
                        for previous in tuple(pending):
                            old = tasks[previous]
                            if (not previous.done() and old.endpoint_id == new.endpoint_id
                                    and item.try_retire_leg(old.candidate_id)):
                                pending.remove(previous)
                                tasks.pop(previous)
                                live.retire(old, previous)
                        worker = tier.start(dial_added(new, live), name=f"voip-dial-fork-{new.candidate_id}")
                        tasks[worker] = new
                        pending.add(worker)
                    # A placeholder made no attempt and contributes no failure.
                    for placeholder in placeholders.intersection(pending):
                        pending.remove(placeholder)
                        live.retire(tasks.pop(placeholder), placeholder)
                    placeholders.clear()
            exhausted = True
            return None, None, failures
        finally:
            tier.cancel()
            try:
                if live is not None:
                    await live.close()
            finally:
                if exhausted and live is not None:
                    # A cancelled redirect can still be joining its child Dial.
                    # Its result no longer participates in answer selection.
                    # The next slot may start while the Call drains these workers.
                    self.session.create_cleanup_task(tier.close(), name="voip-dial-tier-drain")
                    for worker, candidate in tasks.items():
                        live.retire(candidate, worker)
                else:
                    await tier.close()

    async def sequential(
        self,
        candidates: tuple[DialCandidate, ...],
        deadline: float,
        accepted: AcceptedCandidates | None = None,
    ) -> tuple[DialCandidate | None, DialOutcome | None, list[DialOutcome]]:
        assert self.step_timeout is not None
        failures: list[DialOutcome] = []
        for candidate in candidates:
            if not self.session.owns(self.token):
                return None, DialOutcome(DialDisposition.CANCELLED), failures
            remaining = max(0.0, deadline - self.clock.time())
            if remaining <= 0:
                break
            if self.live is not None and candidate.endpoint_id:
                # The subscriber owns one sequential slot. Its additional
                # contacts compete in parallel within that same slot.
                expires = min(deadline, self.clock.time() + self.step_timeout)
                winner, control, results = await self.parallel((candidate,), expires)
                failures.extend(results)
                if winner is not None or control is not None:
                    return winner, control, failures
                continue
            expired = None
            try:
                pending = self.session.create_task(candidate.dial(),
                    name=f"dial-step:{id(self):x}:{candidate.candidate_id}")
                expires = min(deadline, self.clock.time() + self.step_timeout)
                try:
                    done, _ = await wait_until((pending,), expires, clock=self.clock)
                    if not done:
                        expired = candidate.expired()
                        if expires == self.deadline:
                            await self.prepare_timeout(_expiry_reason([*failures, expired]))
                        raise TimeoutError
                    outcome = pending.result()
                finally:
                    if not pending.done():
                        pending.cancel()
                    await async_wait_for_cleanup(asyncio.gather(pending, return_exceptions=True))
            except asyncio.TimeoutError:
                outcome = expired or candidate.expired()
                if accepted is None:
                    await self.close_candidates((candidate,), LegCloseMode.CANCEL_OR_BYE)
            except Exception:
                _LOGGER.debug(
                    "PBX sequential dial failed candidate=%s",
                    candidate.candidate_id,
                    exc_info=True,
                )
                outcome = DialOutcome(DialDisposition.PROTOCOL_ERROR)
            if self.session.termination_started.is_set():
                if accepted is None:
                    await self.close_candidates((candidate,), LegCloseMode.CANCEL_OR_BYE)
                return None, DialOutcome(DialDisposition.CANCELLED), failures
            if outcome.disposition in {
                DialDisposition.SOURCE_CANCELLED,
                DialDisposition.REROUTE,
            }:
                return None, outcome, failures
            if outcome.answered:
                adoption = await self.prepare_answer(candidate, deadline)
                if adoption.answered:
                    if accepted is None or await accepted.record(candidate, outcome):
                        return candidate, outcome, failures
                    continue
                outcome = adoption
            failures.append(outcome)
            if accepted is not None:
                await accepted.record(candidate, outcome)
            else:
                await self.close_candidates((candidate,), LegCloseMode.CLOSE)
        return None, None, failures
