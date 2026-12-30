# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Shared SIP runtime cleanup primitives."""

from __future__ import annotations

import asyncio
from builtins import BaseExceptionGroup
import contextlib
from dataclasses import dataclass
import logging
from typing import Any

from ...core.task_cleanup import run_cleanup


_LOGGER = logging.getLogger(__name__)




@dataclass(slots=True)
class SipRuntimeCleanupResult:
    """Result of an idempotent SIP runtime cleanup pass."""

    watcher_cancelled: bool = False
    client_closed: bool = False
    relay_stopped: bool = False


async def async_cleanup_sip_runtime(
    *,
    relay: Any = None,
    client: Any = None,
    watcher: asyncio.Task | None = None,
    terminate_client: bool = True,
    relay_first: bool = False,
    propagate_errors: bool = False,
) -> SipRuntimeCleanupResult:
    """Stop every SIP runtime resource before propagating caller cancellation."""

    # A dialog watcher may be the task that observed remote BYE and entered
    # bridge teardown.  Cleanup runs in a shielded child task, so comparing the
    # watcher only with the child would make it cancel and await its own caller.
    # Detach that self-owned watcher before crossing the task boundary.
    if watcher is asyncio.current_task():
        watcher = None

    return await run_cleanup(
        lambda: _async_cleanup_sip_runtime_impl(
            relay=relay, client=client, watcher=watcher,
            terminate_client=terminate_client, relay_first=relay_first, propagate_errors=propagate_errors,
        ), name="voip-sip-runtime-cleanup",
    )


async def _async_cleanup_sip_runtime_impl(
    *,
    relay: Any = None,
    client: Any = None,
    watcher: asyncio.Task | None = None,
    terminate_client: bool = True,
    relay_first: bool = False,
    propagate_errors: bool = False,
) -> SipRuntimeCleanupResult:
    """Perform one complete cleanup pass in a cancellation-isolated task."""

    result = SipRuntimeCleanupResult()
    errors: list[BaseException] = []

    async def _stop_relay() -> None:
        if relay is None or result.relay_stopped:
            return
        try:
            await relay.stop()
            result.relay_stopped = True
        except asyncio.CancelledError as error:
            errors.append(error)
            _LOGGER.debug("SIP RTP relay cleanup was internally cancelled")
        except Exception as error:
            errors.append(error)
            _LOGGER.debug("Ignoring SIP RTP relay cleanup error", exc_info=True)

    if relay_first:
        await _stop_relay()

    if watcher is not None:
        current_task = asyncio.current_task()
        if watcher is not current_task:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await watcher
            result.watcher_cancelled = True

    if client is not None:
        # A confirmed dialog's close() already requests termination and
        # joins its first BYE write. Early offers still require CANCEL.
        if terminate_client and getattr(client, "dialog", None) is None:
            try:
                await client.terminate()
            except asyncio.CancelledError as error:
                errors.append(error)
                _LOGGER.debug("SIP client terminate cleanup was internally cancelled")
            except Exception as error:
                errors.append(error)
                _LOGGER.debug("Ignoring SIP client terminate cleanup error", exc_info=True)
        try:
            await client.close()
            wait_media_closed = getattr(client, "wait_media_closed", None)
            if wait_media_closed is not None:
                await wait_media_closed()
            result.client_closed = True
        except asyncio.CancelledError as error:
            errors.append(error)
            _LOGGER.debug("SIP client close cleanup was internally cancelled")
        except Exception as error:
            errors.append(error)
            _LOGGER.debug("Ignoring SIP client close cleanup error", exc_info=True)

    if not relay_first:
        await _stop_relay()

    if propagate_errors and errors:
        if len(errors) == 1:
            raise errors[0]
        raise BaseExceptionGroup("SIP runtime cleanup failed", errors)
    return result
