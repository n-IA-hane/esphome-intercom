# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Cancellation-safe waiting for already owned cleanup tasks."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from .task_runtime import create_deferred_task

_T = TypeVar("_T")


async def async_wait_for_owned_task(task: asyncio.Future[_T]) -> _T:
    """Wait without transferring the already-owned task to this caller.

    Cancelling this waiter leaves the task with its existing supervisor.
    Its result is forwarded unchanged to a live waiter; the supervisor still
    observes completion after a waiter disconnects. No anonymous shield task
    or detached exception callback becomes another owner of that result.
    """
    if not isinstance(task, asyncio.Future):
        raise TypeError("The operation must already be an owned task or future")
    if task.done():
        return task.result()
    waiter: asyncio.Future[_T] = task.get_loop().create_future()

    def completed(result: asyncio.Future[_T]) -> None:
        if waiter.done():
            return
        if result.cancelled():
            waiter.cancel()
        elif (error := result.exception()) is not None:
            waiter.set_exception(error)
        else:
            waiter.set_result(result.result())

    task.add_done_callback(completed)
    try:
        return await waiter
    finally:
        task.remove_done_callback(completed)
        # Completion and caller cancellation can become runnable together.
        # The task owner retains the error even if the cancelled waiter no
        # longer receives an exception already placed in this local future.
        if waiter.done() and not waiter.cancelled():
            waiter.exception()


async def async_wait_for_cleanup(task: asyncio.Future[_T]) -> _T:
    """Wait for owned cleanup through any number of caller cancellations.

    A second ``cancel()`` must not hit an unprotected recovery await and cancel
    the cleanup itself. Keep every wait separate, remember cancellation, and propagate it
    only after the owned cleanup reaches a terminal state.
    """

    caller_cancelled = False
    while True:
        try:
            result = await async_wait_for_owned_task(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                # Cancellation originated inside the owned operation rather
                # than from its waiter, so it remains the operation's result.
                raise
            caller_cancelled = True
    if caller_cancelled:
        raise asyncio.CancelledError
    return result


async def run_cleanup(operation: Callable[[], Awaitable[_T]], *, name: str) -> _T:
    """Own a finite finalization through completion, including repeated caller cancellation."""
    async def finish() -> _T:
        return await operation()

    return await async_wait_for_cleanup(create_deferred_task(finish(), name=name))
