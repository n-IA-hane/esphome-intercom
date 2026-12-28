# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Drain the exact integration runtime that owns an endpoint lifetime."""

from __future__ import annotations

import asyncio
import logging

from homeassistant.core import HomeAssistant

from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from ..runtime.entry import require_runtime_data
from ..runtime.services import ServicePhase
from ..runtime.tasks import _cancel_runtime_tasks

_LOGGER = logging.getLogger(__name__)


async def async_stop_sip_endpoint(hass: HomeAssistant) -> None:
    runtime = require_runtime_data(hass)
    task = runtime.shutdown_task
    if not isinstance(task, asyncio.Task) or task.done():
        task = create_deferred_task(
            _async_stop_sip_endpoint(runtime, runtime.sip, runtime.services),
            name="voip-sip-endpoint-runtime-stop",
        )
        runtime.shutdown_task = task
    try:
        await async_wait_for_cleanup(task)
    finally:
        if task.done() and runtime.shutdown_task is task:
            runtime.shutdown_task = None


async def _async_stop_sip_endpoint(runtime, calls, services) -> None:
    # Capture all owners before cleanup first suspends. Reload can publish a
    # replacement entry meanwhile; no helper below resolves that new entry.
    if calls is None and services.phase is ServicePhase.CLOSED:
        return
    if runtime.sip is calls:
        runtime.forwarding = None
        runtime.phone_callback = None
        runtime.pickup_route = None
        runtime.parking_route = None
        runtime.queue_route = None
        runtime.application_route = None
        runtime.automation_commands = None
        runtime.blind_transfer_route = None
    leases = services.get("registrar_leases")
    if leases is not None:
        try:
            events = services.get("sip_application")
            if events is not None and services.phase is ServicePhase.RUNNING:
                await leases.async_close(dialogs=events.suspend_dialogs())
            else:
                await leases.async_close()
        except Exception:
            _LOGGER.exception("Could not persist SIP leases before shutdown")
    await _cancel_runtime_tasks(runtime)
    try:
        await services.shutdown(calls)
    except Exception:
        _LOGGER.debug("Ignoring authoritative PBX runtime stop error", exc_info=True)
    if calls is not None:
        calls.clear_runtime()
    if runtime.sip is calls:
        runtime.sip = None
