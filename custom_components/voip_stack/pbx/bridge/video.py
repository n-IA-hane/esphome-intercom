# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One optional video negotiation owned by an accepted connection."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Protocol, TYPE_CHECKING, runtime_checkable

from ...core.task_cleanup import async_wait_for_cleanup
from ...core.transactions import preserve

if TYPE_CHECKING:
    from ..call.session import CallSession


class ConnectionVideoUpgrade:
    """Keep the elected upgrade attached to its original Call's task supervisor."""

    def __init__(self) -> None:
        self._task: asyncio.Task[object] | None = None
        self._closed = False

    @property
    def task(self) -> asyncio.Task[object] | None:
        """Expose the selected task for callers joining the same negotiation."""
        return self._task

    def start(self, session: CallSession, work: Coroutine[object, object, object]) -> asyncio.Task[object]:
        if self._closed or self._task is not None:
            work.close()
            raise RuntimeError("The connection cannot acquire another video improvement")
        preserve(self, "_task")
        task = session.create_task(work, name=f"connection-video:{id(self):x}")
        self._task = task
        return task

    def close(self) -> asyncio.Task[object] | None:
        """Refuse future upgrades and return the exact one its driver must settle."""
        self._closed = True
        return self._task

    async def wait(self) -> None:
        task = self._task
        if task is not None and task is not asyncio.current_task():
            await async_wait_for_cleanup(task)


@runtime_checkable
class HasConnectionVideoUpgrade(Protocol):
    """Connection capability used when a camera command joins initial video negotiation."""

    @property
    def video_upgrade(self) -> ConnectionVideoUpgrade: ...
