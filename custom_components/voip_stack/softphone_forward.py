"""Home Assistant service boundary for forwarding one owned SIP call."""

from __future__ import annotations

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from .automation_routing import resolve_forward_call_id
from .call_scope import call_belongs_to_endpoint, pending_routes
from .runtime_data import call_runtime_artifacts
from .endpoint_lifecycle import call_registry
from .route_decisions import set_pending_route_decision
from .service_endpoints import (
    async_require_phone_service_control,
    service_browser_endpoint,
)


async def async_forward_browser_call(call: ServiceCall) -> None:
    """Forward one browser-owned call through the canonical PBX dispatcher."""

    hass = call.hass
    data = dict(call.data)
    registry = call_registry(hass)
    endpoint_id, endpoint = service_browser_endpoint(hass, call, strict=True)
    await async_require_phone_service_control(hass, call, endpoint=endpoint)
    owned_routes = {
        call_id: route
        for call_id, route in registry.artifact_items("pending_route")
        if call_belongs_to_endpoint(registry, call_id, endpoint_id)
    }
    owned_invites = {
        call_id: invite
        for call_id, invite in registry.artifact_items("pending_invite")
        if call_belongs_to_endpoint(registry, call_id, endpoint_id)
    }
    requested_call_id = str(data.get("call_id") or "").strip()
    if (not requested_call_id and not owned_routes and not owned_invites
            and getattr(endpoint, "active_call_id", "")):
        # Local HA calls have no pending SIP invite. Select the current owned
        # call through the same boundary as answer, decline and hangup.
        from .softphone_commands import async_resolve_browser_call_command

        command = await async_resolve_browser_call_command(hass, call,
            endpoint_id=endpoint_id, endpoint=endpoint)
        requested_call_id = command.call_id
    try:
        selected_call_id = resolve_forward_call_id(
            requested_call_id,
            owned_routes,
            owned_invites,
        )
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    if not call_belongs_to_endpoint(registry, selected_call_id, endpoint_id):
        raise ServiceValidationError(
            f"call_id {selected_call_id} belongs to another phone endpoint"
        )
    expected = data.get("expected_generation")
    if expected is not None and not registry.is_generation_current(selected_call_id, expected):
        raise ServiceValidationError("The selected call generation is no longer current")
    if not data.get("call_id"):
        context = registry.event_context(selected_call_id)
        data["call_id"] = selected_call_id
        if context is not None:
            data.setdefault("expected_state", context.state)
            data.setdefault("expected_sequence", context.sequence)

    routes = pending_routes(hass)
    if selected_call_id in routes:
        route = routes[selected_call_id]
        data["action"] = "forward"
        if not route.get("ring_group_endpoint_ids"):
            set_pending_route_decision(hass, data)
            return

        # Fork handoff belongs to the common forward operation, including
        # internal no-answer policies that do not enter through this service.

    callback = call_runtime_artifacts(hass).forward_call
    if callback is None:
        raise ServiceValidationError("SIP endpoint is not running")
    destination = str(data.get("destination") or "").strip()
    await callback(
        call_id=selected_call_id,
        destination=destination,
        on_failure=str(data.get("on_failure") or "resume"),
        expected_state=str(data.get("expected_state") or ""),
        expected_sequence=int(data.get("expected_sequence") or 0),
        **({"control_endpoint_id": endpoint_id} if call.data.get("expected_state") else {}),
        **({"trunk_id": str(data["trunk_id"])} if data.get("trunk_id") else {}),
        **({"ringing_timeout": data["ringing_timeout"]} if "ringing_timeout" in data else {}),
        **({"_collected_local_only": True} if data.get("_collected_local_only") else {}),
    )
