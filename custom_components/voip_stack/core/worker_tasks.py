# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Finite groups of workers with independent completion and failure policies."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import TypeVar

from .task_cleanup import async_wait_for_cleanup
from .task_runtime import create_deferred_task

_T = TypeVar("_T")


class WorkerTasks:
    """Retain every admitted child through the owner's first-completion race and drain."""

    def __init__(self) -> None:
        self._tasks: list[asyncio.Task[object]] = []
        self._closed = False

    def start(self, operation: Coroutine[object, object, _T], *, name: str) -> asyncio.Task[_T]:
        if self._closed:
            operation.close()
            raise RuntimeError("The worker group has closed")
        try:
            task = create_deferred_task(operation, name=name)
        except BaseException:
            operation.close()
            raise
        self._tasks.append(task)
        return task

    async def first(self) -> set[asyncio.Task[object]]:
        done, _ = await asyncio.wait(self._tasks, return_when=asyncio.FIRST_COMPLETED)
        return done

    def cancel(self) -> None:
        if self._closed:
            return
        self._closed = True
        for task in self._tasks:
            if not task.done():
                task.cancel()

    async def close(self) -> None:
        self.cancel()
        await async_wait_for_cleanup(asyncio.gather(*self._tasks, return_exceptions=True))
