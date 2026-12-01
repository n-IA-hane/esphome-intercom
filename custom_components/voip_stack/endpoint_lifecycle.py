"""SIP endpoint lifecycle helpers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from typing import Any

from homeassistant.core import HomeAssistant

from .call_projection import publish_bridge_projection, publish_phone_projection
from .counterpart_display import counterpart_display
from .pbx_runtime import SipEndpointRuntime
from .endpoint_session import (
    EndpointCallSession,
    LegKind,
    SipTerminationDisposition,
    TerminationInitiator,
    TerminationIntent,
)
from .fsm import TerminalReason
from .runtime_data import (
    require_runtime_data,
    runtime_data,
)
from .session_cleanup import async_wait_for_cleanup

_LOGGER = logging.getLogger(__name__)


def project_session_termination(
    hass: HomeAssistant,
    session: EndpointCallSession,
    intent: TerminationIntent,
) -> None:
    """Project one terminal session without taking lifecycle ownership."""

    metadata = session.metadata
    runtime = runtime_data(hass)
    directory = runtime.directory if runtime is not None else None
    phone_endpoint_ids = {
        str(metadata.get("endpoint_id") or "").strip(),
        *(
            str(value or "").strip()
            for value in (metadata.get("ring_endpoint_ids") or ())
        ),
        *(
            leg.endpoint_id
            for leg in session.legs.values()
            if leg.endpoint_id and leg.kind is LegKind.BROWSER
        ),
    }
    staged_phone = dict(metadata.get("terminal_phone_projections") or {})
    phone_endpoint_ids.update(str(value).strip() for value in staged_phone)
    phone_endpoint_ids.discard("")
    remote = intent.initiator is TerminationInitiator.REMOTE_PEER
    event = (
        "SIP_RESPONSE"
        if intent.sip_disposition is SipTerminationDisposition.FINAL_RESPONSE
        else "CANCEL"
        if intent.reason == TerminalReason.CANCELLED.value
        else "BYE"
    )
    common = {
        "call_id": session.call_id,
        "reason": intent.reason,
        "origin": "remote" if remote else "self",
        "last_sip_event": event,
    }
    for key in ("connected_party", "connected_uri", "connected_display_name", "caller_name", "target_device_id", "sip_uri"):
        if value := str(metadata.get(key) or ""):
            common[key] = value
    if intent.response_status:
        common["sip_status_code"] = intent.response_status
    phone_projected = False
    for endpoint_id in phone_endpoint_ids:
        details = dict(staged_phone.get(endpoint_id) or {})
        peer_name = counterpart_display(
            details.pop("peer_name", "")
            or (
                (metadata.get("connected_party") or session.callee)
                if endpoint_id == metadata.get("source_endpoint_id")
                else session.caller
                if endpoint_id == metadata.get("dest_endpoint_id")
                else session.caller
                if str(details.get("direction") or metadata.get("direction") or "")
                == "incoming"
                else session.caller
                if remote
                else session.callee
            ),
            fallback=session.callee if endpoint_id == metadata.get("source_endpoint_id") else session.caller,
            directory=directory,
            updated=bool(metadata.get("connected_uri") and endpoint_id == metadata.get("source_endpoint_id")),
            display_name=metadata.get("connected_display_name" if endpoint_id == metadata.get("source_endpoint_id") else "caller_name", ""),
        )
        direction = str(
            details.pop("direction", "") or metadata.get("direction") or ""
        )
        phone_projected = publish_phone_projection(
            hass,
            session,
            endpoint_id,
            intent=intent,
            peer_name=peer_name,
            direction=direction or ("incoming" if remote else ""),
            **(common | details),
        ) or phone_projected
    # A phone already handed to another call cannot carry this old terminal.
    # Keep that occurrence on the existing call event path without its cache.
    if metadata.get("bridge_dest_call_id") or (
        not phone_projected and session.route_kind
    ):
        publish_bridge_projection(
            hass,
            session,
            intent=intent,
            peer_name=counterpart_display(metadata.get("connected_party"), fallback=session.callee,
                                          directory=directory, updated=bool(metadata.get("connected_uri")),
                                          display_name=metadata.get("connected_display_name", "")),
            target=session.callee,
            terminal_reason=intent.reason,
            route_kind=session.route_kind,
            **common,
        )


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
