# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant command translation and process-wide service registration."""

from __future__ import annotations

from .terminal_inputs import command_termination
from ...pbx.call.causes import TerminalReason
import asyncio
import logging
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from ..runtime.phonebook import async_refresh_directory as _refresh_directory
from ..configuration.const import DOMAIN
from ..runtime.entry import call_runtime_artifacts as _call_registry
from .service_endpoints import async_require_phone_service_control as _require_phone_service_control, service_browser_endpoint as _service_browser_endpoint, service_configured_endpoint as _service_configured_endpoint
from ..runtime.call_guards import command_occurrence_error, require_command_occurrence
from ..runtime.phone_commands import CallControlRequest, OriginateRequest, PhoneOperation
from ..automation.route_decisions import set_pending_route_decision as _set_pending_route_decision
from ..runtime.entry import runtime_data as _runtime_data
from .account_policy import async_set_account_settings

_LOGGER = logging.getLogger(__name__)

async def _handle_sip_answer_service(call: ServiceCall) -> None:
    await _control_phone(call, PhoneOperation.ANSWER)


async def _handle_sip_decline_service(call: ServiceCall) -> None:
    await _control_phone(call, PhoneOperation.DECLINE)


async def _handle_sip_hangup_service(call: ServiceCall) -> None:
    from ..automation.automation_call import automation_call
    from ..automation.automation_context import current_execution
    from ..runtime.entry import call_runtime_artifacts as call_registry
    from ...core.task_cleanup import async_wait_for_cleanup

    call_id = str(call.data.get("call_id") or "")
    application = automation_call(call.hass, call_id) if call_id else None
    # An answering phone uses its own endpoint permissions and participation.
    # It cannot claim the originating automation's controller or its actions.
    if application is not None and (
        current_execution.get() is not None or not call.data.get("device_id")
        or (application.outgoing and application.source_driver is None)
    ):
        application.claim(call)
        barrier = call_registry(call.hass).request_termination(
            call_id, command_termination(str(call.data.get("reason") or "local_hangup")),
            generation=application.session.generation,
        )
        if barrier is not None:
            await async_wait_for_cleanup(barrier)
        return
    if "expected_generation" in call.data:
        registry = call_registry(call.hass)
        expected = int(call.data["expected_generation"])
        if (not registry.is_generation_current(call_id, expected)
                and not registry.is_terminated(call_id, generation=expected)):
            raise ServiceValidationError("The selected call has ended or changed generation")
    await _control_phone(call, PhoneOperation.HANGUP)


async def _control_phone(call: ServiceCall, operation: PhoneOperation) -> None:
    runtime = _runtime_data(call.hass)
    if runtime is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="phone_unavailable",
            translation_placeholders={"phone": "VoIP Stack"},
        )
    reason = str(
        call.data.get("reason")
        or call.data.get("decline_reason")
        or ("local_hangup" if operation is PhoneOperation.HANGUP else "")
    ).strip()
    await runtime.phones.control(
        call,
        operation,
        CallControlRequest(
            call_id=str(call.data.get("call_id") or "").strip(),
            reason=reason,
            context=call.context,
        ),
    )


async def _handle_set_dnd_service(call: ServiceCall) -> None:
    hass: HomeAssistant = call.hass
    endpoint_id, _endpoint = _service_configured_endpoint(hass, call)
    dnd_entities = tuple(
        entity_id
        for entity_id in getattr(_endpoint, "entity_ids", ())
        if str(entity_id).startswith("switch.")
    )
    await _require_phone_service_control(
        hass,
        call,
        endpoint=_endpoint,
        action_entity_ids=dnd_entities,
    )
    enabled = bool(call.data.get("dnd"))
    from .account_policy import async_set_endpoint_dnd

    await async_set_endpoint_dnd(hass, endpoint_id, enabled)
    _LOGGER.debug(
        "Browser phone endpoint=%s DND set to %s via service",
        endpoint_id,
        enabled,
    )


async def _handle_browser_preference_service(
    call: ServiceCall,
    *,
    preference: str,
) -> None:
    hass = call.hass
    endpoint_id, endpoint = _service_browser_endpoint(hass, call, strict=True)
    switch_entities = tuple(
        entity_id
        for entity_id in getattr(endpoint, "entity_ids", ())
        if str(entity_id).startswith("switch.")
    )
    await _require_phone_service_control(
        hass,
        call,
        endpoint=endpoint,
        action_entity_ids=switch_entities,
    )
    enabled = bool(call.data.get(preference))
    await async_set_account_settings(
        hass,
        endpoint_id=endpoint_id,
        **{preference: enabled},
        context=call.context,
        **_camera_selectors(call),
    )
    _LOGGER.debug(
        "Browser phone endpoint=%s %s set to %s via service",
        endpoint_id,
        preference,
        enabled,
    )


async def _handle_set_auto_answer_service(call: ServiceCall) -> None:
    await _handle_browser_preference_service(call, preference="auto_answer")


async def _handle_set_send_video_service(call: ServiceCall) -> None:
    await _handle_browser_preference_service(call, preference="send_video")


def _camera_selectors(call: ServiceCall) -> dict:
    return {key: call.data[key] for key in ("call_id", "expected_generation", "media_client_id")
        if key in call.data}


async def _handle_set_account_settings_service(call: ServiceCall) -> None:
    hass = call.hass
    endpoint_id, _endpoint = _service_browser_endpoint(hass, call, strict=True)
    await async_set_account_settings(
        hass,
        endpoint_id=endpoint_id,
        extension=call.data.get("extension"),
        person=(call.data["person"] or "") if "person" in call.data else None,
        ring_group=call.data.get("ring_group"),
        queues=call.data.get("queues"),
        conference_group=call.data.get("conference_group"),
        conference_ring=call.data.get("conference_ring"),
        auto_answer=call.data.get("auto_answer"),
        send_video=call.data.get("send_video"),
        context=call.context,
        **_camera_selectors(call),
    )
    if "send_video" not in call.data or any(field in call.data for field in (
            "extension", "person", "ring_group", "queues", "conference_group", "conference_ring")):
        await _refresh_directory(hass)


async def _handle_set_phone_settings_service(call: ServiceCall) -> None:
    from .phone_settings import async_set_phone_settings

    await async_set_phone_settings(call)


async def _handle_sip_call_target_service(
    call: ServiceCall,
    *,
    force_ha_bridge: bool = False,
) -> dict[str, object] | None:
    if "source_automation" in call.data:
        from ..automation.automation_originate import async_originate_automation_call

        return await async_originate_automation_call(call)
    if call.data.get("return_result"):
        from ..runtime.errors import service_error

        raise service_error("Return result requires an Automation contact as the caller",
                            "call_result_requires_automation")
    result = await _originate_phone_action(
        call,
        force_ha_bridge=force_ha_bridge,
    )
    if not call.return_response:
        return None
    response = result.as_service_response()
    return response


async def _originate_phone_action(
    call: ServiceCall,
    *,
    force_ha_bridge: bool = False,
):
    """Dispatch one originate action through the entry-owned phone registry."""

    runtime = _runtime_data(call.hass)
    if runtime is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="phone_unavailable",
            translation_placeholders={"phone": "VoIP Stack"},
        )
    result = await runtime.phones.originate(
        call,
        OriginateRequest(
            destination=str(call.data.get("destination") or "").strip(),
            send_video=bool(call.data.get("send_video", False)),
            force_ha_bridge=bool(force_ha_bridge or call.data.get("ha_bridge", False)),
            context=call.context,
        ),
    )
    return result


def _service_route_decision(call: ServiceCall, data: dict, *, selection=None) -> None:
    occurrence = None
    if "expected_generation" in data or "dial_id" in data:
        occurrence = require_command_occurrence(_call_registry(call.hass), str(data.get("call_id") or ""), data)
    _set_pending_route_decision(call.hass, data, selection=selection, occurrence=occurrence)


async def _handle_sip_route_service(call: ServiceCall) -> None:
    _service_route_decision(call, dict(call.data))


async def _handle_select_inbound_destination_service(call: ServiceCall, *, selection=None) -> None:
    """Select the initial destination of one pending inbound route request."""
    from homeassistant.exceptions import ServiceValidationError

    from ..automation.automation_routing import resolve_pending_route_call_id

    data = dict(call.data)
    registry = _call_registry(call.hass)
    try:
        call_id = resolve_pending_route_call_id(
            str(data.get("call_id") or ""),
            dict(registry.artifact_items("pending_route")),
        )
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    data["call_id"] = call_id
    data["action"] = "forward"
    _service_route_decision(call, data, selection=selection)


async def _handle_sip_forward_service(call: ServiceCall, *, selection=None) -> None:
    from ..automation.automation_context import current_execution
    from ..automation.automation_call import async_forward_automation_call
    execution = current_execution.get()
    if execution is not None and execution.route_window is not None:
        await _handle_select_inbound_destination_service(call, selection=selection)
        return
    if not await async_forward_automation_call(call, selection=selection):
        runtime = _runtime_data(call.hass)
        if call.data.get("device_id") or current_execution.get() is None:
            await runtime.phones.forward(call, selection=selection)
            return
        from ..web.authorization import async_require_service_admin
        await async_require_service_admin(call.hass, call)
        call_id = str(call.data.get("call_id") or "")
        registry = _call_registry(call.hass)
        expected = call.data.get("expected_generation")
        if expected is not None and not registry.is_generation_current(call_id, expected):
            raise ServiceValidationError("The selected call generation is no longer current")
        route = runtime.forwarding
        if route is None:
            raise ServiceValidationError("Call forwarding is unavailable")
        await route.forward(call_id=call_id, destination=call.data["destination"],
            on_failure=call.data.get("on_failure", "resume"),
            ringing_timeout=call.data.get("ringing_timeout"),
            trunk_id=str(call.data.get("trunk_id") or ""),
            expected_state=call.data.get("expected_state", ""),
            expected_sequence=int(call.data.get("expected_sequence") or 0),
            selection=selection,
            control_endpoint_id="")


async def _handle_sip_transfer_service(call: ServiceCall) -> dict[str, object]:
    """Translate the authorized HA command to the common PBX transfer."""

    from .transfer import CallTransferRequest, async_transfer_call
    from ...drivers.sip.transfer import transfer_result
    from ...core.trace import trace_call

    runtime = _runtime_data(call.hass)
    if runtime is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="phone_unavailable",
            translation_placeholders={"phone": "VoIP Stack"},
        )
    call_id = str(call.data.get("call_id") or "").strip()
    guarded = "expected_generation" in call.data or "dial_id" in call.data
    prior = None
    if guarded:
        from ...pbx.call.command_occurrence import CallCommandOccurrence

        # Do not expose a failed precondition before this phone's authorization.
        if runtime.sip is not None:
            prior = CallCommandOccurrence.resolve(runtime.sip, call_id,
                generation=call.data.get("expected_generation"), dial_id=call.data.get("dial_id"))
    phone = await runtime.phones.resolve_source(call)
    registry = _call_registry(call.hass)
    if guarded and prior is None:
        raise command_occurrence_error(call_id, call.data)
    occurrence = require_command_occurrence(registry, call_id, call.data, previous=prior)
    request = CallTransferRequest(
        call_id=str(call.data.get("call_id") or "").strip(),
        destination=str(call.data.get("destination") or "").strip(),
        replaces_call_id=str(call.data.get("replaces_call_id") or "").strip(),
        endpoint_id=phone.endpoint_id, occurrence=occurrence,
    )
    if not request.destination and not request.replaces_call_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="transfer_destination_required",
        )
    if registry.absorbed_into_call_id(request.call_id):
        raise ServiceValidationError("The consultation was absorbed into another call")
    source_session = registry.control_session(request.call_id)
    if call.data.get("device_id"):
        from ...pbx.call.call_scope import call_belongs_to_endpoint

        if not call_belongs_to_endpoint(registry, request.call_id, phone.endpoint_id):
            raise ServiceValidationError("The selected phone does not own this call")
        if source_session is None or not source_session.live or source_session.state != "in_call":
            raise ServiceValidationError("Transfer requires an established call")
    destination = request.destination or request.replaces_call_id
    trace_call(_LOGGER, request.call_id, "%s requested a %s transfer to %s", phone.name,
               "consultation" if request.replaces_call_id else "blind", destination)
    try:
        result = transfer_result(await async_transfer_call(runtime, request, hass=call.hass))
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        # The call owner cancelled a shielded route, not this HA command.
        # Complete the public request instead of cancelling its WS responder.
        from ...core.sip_transfer import SipTransferResult

        result = SipTransferResult(False, 487, "cancelled")
    except (ValueError, RuntimeError) as err:
        trace_call(_LOGGER, request.call_id, "Transfer to %s rejected: invalid target", destination)
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="transfer_target_invalid",
        ) from err
    trace_call(_LOGGER, request.call_id, "Transfer to %s: %s (status %s)",
               destination, result.state, result.status)
    if (
        result.accepted
        and not result.retained_call
        and source_session is not None
        and registry.is_generation_current(request.call_id, source_session.generation)
    ):
        from ..sip.endpoint_termination import EndpointTerminationHandler
        from ...pbx.call.termination import TerminationInitiator

        await EndpointTerminationHandler(call.hass).terminate_reason(
            request.call_id, TerminalReason.FORWARDED, TerminationInitiator.ROUTING,
        )
    return {
        "schema_version": 1,
        "success": result.accepted,
        "call_id": source_session.call_id if source_session is not None else request.call_id,
        "destination": request.destination,
        "replaces_call_id": request.replaces_call_id,
        "status": result.status,
        "state": result.state,
    }


async def _handle_sip_set_deadline_service(call: ServiceCall) -> None:
    from ..automation.call_deadlines import async_set_call_deadline

    await async_set_call_deadline(call.hass, dict(call.data))


async def _handle_sip_cancel_deadline_service(call: ServiceCall) -> None:
    from ..automation.call_deadlines import cancel_call_deadline

    call_id = str(call.data.get("call_id") or "")
    require_command_occurrence(_call_registry(call.hass), call_id, call.data)
    cancel_call_deadline(call.hass, call_id)


PHONE_COMMANDS = {
    "answer": _handle_sip_answer_service,
    "decline": _handle_sip_decline_service,
    "hangup": _handle_sip_hangup_service,
    "set_dnd": _handle_set_dnd_service,
    "set_auto_answer": _handle_set_auto_answer_service,
    "set_send_video": _handle_set_send_video_service,
    "set_account_settings": _handle_set_account_settings_service,
    "set_phone_settings": _handle_set_phone_settings_service,
    "call": _handle_sip_call_target_service,
    "forward": _handle_sip_forward_service,
    "transfer": _handle_sip_transfer_service,
    "route": _handle_sip_route_service,
    "select_inbound_destination": _handle_select_inbound_destination_service,
    "set_deadline": _handle_sip_set_deadline_service,
    "cancel_deadline": _handle_sip_cancel_deadline_service,
}
