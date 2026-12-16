# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native HA keypad commands dispatched to the active call's media owner."""

from __future__ import annotations

import asyncio
from functools import partial

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..runtime.entry import require_runtime_data
from .automation_call import AutomationCall
from ...pbx.input.output import ConversationKeypad, send_dtmf_sequence


async def _send_application_digits(call: ServiceCall) -> dict:
    """Share the Automation action's authorization, generation and cleanup."""
    from ..web.authorization import async_require_service_admin
    from .automation_call import resolve_application_action

    await async_require_service_admin(call.hass, call)
    application, call = await resolve_application_action(call)
    try:
        return await application.send_dtmf(call)
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        raise ServiceValidationError("The call ended before keypad input completed") from None


async def async_send_dtmf(call: ServiceCall) -> dict:
    """Send from the existing application or one authorized phone's media."""
    runtime = require_runtime_data(call.hass)
    registry = runtime.sip
    if registry is None:
        raise ServiceValidationError("VoIP Stack is not running")
    call_id = str(call.data.get("call_id") or "").strip()
    if call_id and not call.data.get("device_id"):
        from .automation_context import current_execution

        execution = current_execution.get()
        selected = registry.control_session(call_id)
        if selected is None or not selected.live:
            raise ServiceValidationError("The selected call has ended or was absorbed")
        if (isinstance(selected.control.application, AutomationCall)
                or (execution is not None and selected is not None
                    and selected.state in {"ringing", "remote_ringing"})):
            return await _send_application_digits(call)
        if execution is not None:
            device_id = execution.snapshot.get("account_device_id") or execution.snapshot.get("device_id")
            if device_id:
                call = ServiceCall(call.hass, call.domain, call.service,
                    {**call.data, "device_id": device_id},
                    context=call.context, return_response=call.return_response)
    phone = await runtime.phones.resolve_source(call)
    endpoint_id = phone.endpoint_id
    if call_id:
        session = registry.control_session(call_id)
    else:
        matches = [item for item in registry.sessions.values()
                   if item.live and endpoint_id in item.endpoint_claims]
        if len(matches) != 1:
            raise ServiceValidationError("Select one active call using call_id")
        session = matches[0]
    if session is None or not session.live:
        raise ServiceValidationError("Sending keypad input requires an established call")
    claim = registry.endpoint_claim_receipt(session.call_id, endpoint_id)
    if claim is None or claim.role not in {"source", "destination"}:
        raise ServiceValidationError("The selected call does not belong to this phone")
    if isinstance(session.control.application, AutomationCall):
        # A manually selected phone may have an Automation contact on its
        # other end. Use that application's actual peer, not a fabricated leg.
        return await _send_application_digits(call)
    if session.state != "in_call":
        raise ServiceValidationError("Sending keypad input requires an established call")
    expected = call.data.get("expected_generation")
    if expected is not None and session.generation != int(expected):
        raise ServiceValidationError("The selected call has ended or changed generation")
    control = session.control
    owner = registry.resource_for(session.call_id, "relay")
    if control.application is not None and owner is not None and control.application.application_media is owner:
        raise ServiceValidationError("This local application is not controlled by an Automation contact")
    if not isinstance(owner, ConversationKeypad):
        raise ServiceValidationError("This call has no active media owner that can send keypad input")
    destination = "right" if claim.role == "source" else "left"

    def require_current() -> None:
        if (not claim.current or session.control is not control or session.state != "in_call"
                or registry.resource_for(session.call_id, "relay") is not owner):
            raise ServiceValidationError("The call or its media owner changed while sending keypad input")

    name = f"send_dtmf:{endpoint_id}"
    previous = registry.task_for(session.call_id, name)
    if previous is not None and not previous.done():
        raise ServiceValidationError("Keypad input is already being sent from this phone")
    digits = str(call.data["digits"]).upper()
    duration_ms = int(call.data.get("duration_ms", 160))
    gap_ms = int(call.data.get("gap_ms", 100))

    async def send_sequence() -> dict:
        if not await send_dtmf_sequence(digits, duration_ms=duration_ms, gap_ms=gap_ms,
                schedule=partial(owner.schedule_dtmf, destination), require_current=require_current,
                clock=registry.clock):
            raise ServiceValidationError("The negotiated media owner could not send keypad input")
        return {"call_id": session.call_id, "generation": session.generation,
                "digits": digits, "sent": len(digits)}

    operation = session.create_task(send_sequence(), name=name)
    try:
        return await operation
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        raise ServiceValidationError("The call ended before keypad input completed") from None
