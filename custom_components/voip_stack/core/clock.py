# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Monotonic deadlines shared by I/O-independent orchestration.

The host supplies time and cancellable callbacks. Waiting and cancellation
retain asyncio's normal ownership; a test clock does not implement decisions.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
import math
from typing import Protocol, TypeVar

_Result = TypeVar("_Result")


class Timer(Protocol):
    def cancel(self) -> None: ...


class Clock(Protocol):
    def time(self) -> float: ...

    def call_later(self, delay: float, callback: Callable[[], None]) -> Timer: ...


class EventLoopClock:
    def time(self) -> float:
        return asyncio.get_running_loop().time()

    def call_later(self, delay: float, callback: Callable[[], None]) -> Timer:
        return asyncio.get_running_loop().call_later(delay, callback)


async def sleep_until(deadline: float, *, clock: Clock) -> None:
    """Suspend to a monotonic deadline without retaining a cancelled timer."""
    elapsed = asyncio.get_running_loop().create_future()
    def wake() -> None:
        if not elapsed.done():
            elapsed.set_result(None)
    handle = clock.call_later(max(0.0, deadline - clock.time()), wake)
    try:
        await elapsed
    finally:
        handle.cancel()


def _owned_future(value: Awaitable[object]) -> asyncio.Future[object]:
    if not isinstance(value, asyncio.Future):
        raise TypeError("A deadline wait requires already-owned futures or tasks")
    return value


async def wait_until[Waiter: Awaitable[object]](waiters: Iterable[Waiter], deadline: float, *,
                                               clock: Clock) -> tuple[set[Waiter], set[Waiter]]:
    """Return the first completed inputs, or an empty done set at expiry.

Inputs remain owned by the caller. Only this wait's timer is released, on
success, deadline, exception or caller cancellation. Infinite deadlines need
no timer. The synchronous timer callback merely wakes the ordinary scheduler.
"""
    inputs = set(waiters)
    if not inputs:
        raise ValueError("A deadline wait requires at least one future")
    if math.isnan(deadline):
        raise ValueError("A deadline cannot be NaN")
    native = {_owned_future(item) for item in inputs}
    if deadline == math.inf:
        done, _ = await asyncio.wait(native, return_when=asyncio.FIRST_COMPLETED)
        completed: set[Waiter] = {item for item in inputs if item in done}
        return completed, inputs - completed
    expired: asyncio.Future[object] = asyncio.get_running_loop().create_future()

    def expire() -> None:
        if not expired.done():
            expired.set_result(None)

    handle = clock.call_later(max(0.0, deadline - clock.time()), expire)
    try:
        done, _ = await asyncio.wait(native | {expired}, return_when=asyncio.FIRST_COMPLETED)
        completed = {item for item in inputs if item in done}
        return completed, inputs - completed
    finally:
        handle.cancel()
        expired.cancel()


async def result_until(task: asyncio.Future[_Result], deadline: float, *, clock: Clock) -> _Result:
    """Wait for a supervised operation and drain it when cancelled or expired."""
    try:
        done, _ = await wait_until((task,), deadline, clock=clock)
        if task in done:
            return task.result()
        raise TimeoutError
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        elif not task.cancelled():
            # Cancellation can win after the supervised task has already
            # failed, before the caller gets to read its result.
            task.exception()
