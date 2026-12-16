# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Step-scoped updates to a first-answer Dial's candidate inventory."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
from typing import Protocol

from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from .offers import DialCandidate, DialOutcome, LegCloseMode

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LiveAddition:
    candidate: DialCandidate
    supersedes: tuple[str, ...] = ()
    # Validate routing ownership synchronously at the point of admission.
    admit: Callable[[], bool] | None = field(default=None, compare=False, repr=False)
    try_retire: Callable[[str], bool] | None = field(default=None, compare=False, repr=False)

    def try_retire_leg(self, key: str) -> bool:
        """Mark a superseded leg for retirement unless it now owns a redirect."""
        if key not in self.supersedes:
            return False
        try:
            return self.try_retire is None or self.try_retire(key)
        except Exception:
            _LOGGER.exception("Could not verify the superseded Dial leg")
            return False


class LiveOffers(Protocol):
    """The provider owns preparation until refresh returns, including rollback."""

    def stale(self, candidate: DialCandidate) -> bool: ...

    def subscribe(self, wake: Callable[[], None]) -> Callable[[], None]: ...

    async def refresh(self, active: tuple[DialCandidate, ...]) -> list[LiveAddition]: ...


@dataclass(slots=True)
class LiveInventory:
    """Share ownership with the fork's normal winner and cancellation cleanup."""

    source: LiveOffers
    candidates: set[DialCandidate]
    attempted: list[str]
    ids: set[str]
    begin_close: Callable[[DialCandidate, LegCloseMode, asyncio.Task[DialOutcome] | None], asyncio.Task[None] | None]

    def stale(self, candidate: DialCandidate) -> bool:
        """A contact selected before an earlier step may have moved."""
        if not candidate.endpoint_id:
            return False
        try:
            return self.source.stale(candidate)
        except Exception:
            _LOGGER.exception("Could not verify the current Dial destination")
            return True


class LiveStep:
    """Coalesce updates without blocking an answer or keeping a finished step alive."""

    def __init__(self, inventory: LiveInventory, tasks: dict[asyncio.Task[DialOutcome], DialCandidate]) -> None:
        self.inventory = inventory
        self.tasks = tasks
        self.changed = asyncio.Event()
        self.unsubscribe = inventory.source.subscribe(self.changed.set)
        # Reconcile a registration that occurred before this step was launched.
        self.changed.set()
        self.arm()

    def arm(self) -> None:
        self.refreshing = False
        self.worker = create_deferred_task(self._refresh(), name="voip-dial-refresh")

    async def _refresh(self) -> list[LiveAddition]:
        await self.changed.wait()
        self.changed.clear()
        self.refreshing = True
        active = tuple(candidate for task, candidate in self.tasks.items()
                       if not task.done() and candidate.endpoint_id)
        if not active:
            return []
        try:
            additions = await self.inventory.source.refresh(active)
        except Exception:
            _LOGGER.exception("Unable to refresh active Dial contacts")
            return []

        # Own all prepared resources before yielding, even when an answer or
        # cancellation wins the race against consuming this task's result.
        fresh = []
        for item in additions:
            if item.candidate not in self.inventory.candidates:
                self.inventory.candidates.add(item.candidate)
                fresh.append(item)
        return fresh

    def retire(self, candidate: DialCandidate, task: asyncio.Task[DialOutcome] | None = None) -> None:
        if task is not None and not task.done() and not task.cancelling():
            task.cancel()
        self.inventory.begin_close(candidate, LegCloseMode.CANCEL_OR_BYE, task)

    def take(self) -> list[LiveAddition]:
        active = {(candidate.endpoint_id, candidate.tier) for task, candidate in self.tasks.items()
                  if not task.done() and candidate.endpoint_id}
        admitted = []
        for item in self.worker.result():
            candidate = item.candidate
            if (candidate.control or candidate.candidate_id in self.inventory.ids
                    or (candidate.endpoint_id, candidate.tier) not in active):
                self.retire(candidate)
                continue
            if item.admit is not None:
                try:
                    valid = item.admit()
                except Exception:
                    _LOGGER.exception("Live Dial candidate admission failed")
                    valid = False
                if not valid:
                    self.retire(candidate)
                    continue
            self.inventory.ids.add(candidate.candidate_id)
            self.inventory.attempted.append(candidate.candidate_id)
            admitted.append(item)
        self.arm()
        return admitted

    async def close(self) -> None:
        try:
            self.unsubscribe()
        finally:
            self.worker.cancel()
            # A refresh can still hand prepared resources to the inventory.
            await async_wait_for_cleanup(asyncio.gather(self.worker, return_exceptions=True))
