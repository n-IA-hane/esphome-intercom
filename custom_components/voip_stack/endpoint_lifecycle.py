"""SIP endpoint lifecycle helpers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

from homeassistant.core import HomeAssistant

from .call_projection import project_session_termination
from .pbx_runtime import SipEndpointRuntime
from .runtime_data import (
    require_runtime_data,
)
from .session_cleanup import async_wait_for_cleanup

_LOGGER = logging.getLogger(__name__)



def create_runtime_task(hass: HomeAssistant, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
    """Create a detached integration task that is cancelled on endpoint reload."""

    tasks = require_runtime_data(hass).tasks
    task = hass.async_create_background_task(
        coro,
        "voip-stack-runtime",
        eager_start=False,
    )
    tasks.add(task)
    task.add_done_callback(tasks.discard)
    return task


async def cancel_runtime_tasks(hass: HomeAssistant) -> None:
    runtime = require_runtime_data(hass)
    tasks = set(runtime.tasks)
    runtime.tasks.clear()
    current = asyncio.current_task()
    for task in tasks:
        if task is not current:
            task.cancel()
    if tasks:
        await asyncio.gather(*(task for task in tasks if task is not current), return_exceptions=True)


def call_registry(hass: HomeAssistant) -> SipEndpointRuntime:
    runtime = require_runtime_data(hass)
    if runtime.sip is None:
        runtime.sip = SipEndpointRuntime()
    if not runtime.sip.has_termination_signaler:
        from .sip_runtime import async_signal_termination

        async def _signal_termination(call_id, intent) -> None:
            await async_signal_termination(hass, call_id, intent)

        runtime.sip.bind_termination_signaler(_signal_termination)
    if not runtime.sip.has_termination_observer:
        runtime.sip.bind_termination_observer(
            lambda session, intent: project_session_termination(
                hass, session, intent
            )
        )
    runtime.sip.bind_endpoint_registry(runtime.endpoints)
    from .media_signaling import ensure_leg_signaling
    runtime.sip.media_signaling_factory = lambda client: ensure_leg_signaling(hass, client)
    from .call_projection import bind_state_publisher

    bind_state_publisher(hass, runtime.sip)
    return runtime.sip


async def async_stop_sip_endpoint(hass: HomeAssistant) -> None:
    runtime = require_runtime_data(hass)
    task = runtime.shutdown_task
    if not isinstance(task, asyncio.Task) or task.done():
        task = asyncio.create_task(
            _async_stop_sip_endpoint(hass),
            name="voip-sip-endpoint-runtime-stop",
        )
        runtime.shutdown_task = task
    try:
        await async_wait_for_cleanup(task)
    finally:
        if task.done() and runtime.shutdown_task is task:
            runtime.shutdown_task = None


async def _async_stop_sip_endpoint(hass: HomeAssistant) -> None:
    registry = call_registry(hass)
    runtime = require_runtime_data(hass)
    pbx_runtime = runtime.sip

    if pbx_runtime is not None:
        leases = pbx_runtime.component("registrar_leases")
        if leases is not None:
            try:
                await leases.async_close()
            except Exception:
                _LOGGER.exception("Could not persist SIP leases before shutdown")

    await cancel_runtime_tasks(hass)
    if pbx_runtime is not None:
        pbx_runtime.forward_call = None

    if pbx_runtime is not None:
        try:
            await pbx_runtime.shutdown()
        except Exception:
            _LOGGER.debug("Ignoring authoritative PBX runtime stop error", exc_info=True)
    registry.clear_runtime()
    if runtime.sip is pbx_runtime:
        runtime.sip = None
