# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Committed route outcomes and cancellation-safe continuation ownership."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

from ...core.task_cleanup import async_wait_for_cleanup

if TYPE_CHECKING:
    from ..call.session import CallSession


from ..call.route_receipt import ForwardAdmissionReceipt, TransferResult


async def await_forward_admission(
    session: CallSession, admission: asyncio.Task[ForwardAdmissionReceipt],
) -> ForwardAdmissionReceipt:
    """Settle a command's admission and drain its exact route if the command is cancelled."""
    try:
        return await async_wait_for_cleanup(admission)
    except asyncio.CancelledError:
        if admission.done() and not admission.cancelled() and admission.exception() is None:
            receipt = admission.result()
            if receipt.session is session:
                await cancel_forward_result(receipt.task)
        raise
    except Exception:
        waiter = asyncio.current_task()
        if waiter is not None and waiter.cancelling():
            raise asyncio.CancelledError from None
        raise


async def await_forward_result(task: asyncio.Task[TransferResult | None]) -> TransferResult | None:
    """Await the same session's configured route chain, including its fallback."""
    visited = set()
    try:
        while task is not None:
            if task in visited:
                raise RuntimeError("Forward continuation cycle")
            visited.add(task)
            result = await asyncio.shield(task)
            if result is None or result.continuation is None:
                return result
            task = result.continuation
    except asyncio.CancelledError:
        await cancel_forward_result(task)
        raise
    return None

async def cancel_forward_result(task: asyncio.Task[TransferResult | None]) -> None:
    """Cancel the exact live continuation and drain its owned cleanup."""
    visited = {task}
    while task.done() and not task.cancelled() and task.exception() is None:
        result = task.result()
        if result is None or result.continuation is None or result.continuation in visited:
            break
        task = result.continuation
        visited.add(task)
    if not task.done():
        task.cancel()
    await async_wait_for_cleanup(asyncio.gather(task, return_exceptions=True))
