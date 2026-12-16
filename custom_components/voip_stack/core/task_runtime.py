# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Start an owned coroutine only after its task can be registered.

Home Assistant may install an eager task factory. Ownership and the task's
context must be assigned before application code can start, including on
Python versions whose ``asyncio.create_task`` has no eager-start option.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
import inspect
import sys
from typing import TypeVar

_T = TypeVar("_T")


def create_deferred_task(coroutine: Coroutine[object, object, _T], *, name: str) -> asyncio.Task[_T]:
    """Preserve the loop's task factory while deferring the coroutine body."""
    if sys.version_info >= (3, 14):
        return asyncio.create_task(coroutine, name=name, eager_start=False)

    gate: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    started = False

    async def admitted() -> _T:
        nonlocal started
        await gate
        started = True
        return await coroutine

    wrapper = admitted()
    try:
        task = asyncio.create_task(wrapper, name=name)
    except BaseException:
        wrapper.close()
        if inspect.iscoroutine(coroutine):
            coroutine.close()
        raise

    def close_unstarted(_completed: asyncio.Task[_T]) -> None:
        if not started and inspect.iscoroutine(coroutine):
            coroutine.close()

    task.add_done_callback(close_unstarted)
    gate.set_result(None)
    return task
