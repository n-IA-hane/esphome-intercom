"""Admission of a destination selected from a caller's collected keypad input."""

from __future__ import annotations

from .router import RouteAction
from .service_errors import service_error


def collected_route_is_external(hass, decision) -> bool:
    """Inspect the canonical route, including saved aliases to provider URIs."""
    if decision.action is RouteAction.TRUNK:
        return True
    if not decision.sip_uri:
        return False
    from .runtime_data import require_runtime_data
    from .trunk_policy import is_any_trunk_uri

    return is_any_trunk_uri(require_runtime_data(hass), decision.sip_uri)


def validate_collected_route(hass, decision, *, local_only: bool) -> None:
    """Check caller selection before applying the owner's local target policies."""
    if local_only and collected_route_is_external(hass, decision):
        raise service_error(
            "Collected keypad input cannot select an outgoing trunk without explicit permission",
            "collected_external_destination_denied",
        )


def validate_pending_collected_route(hass, data, *, trunk_id: str) -> None:
    """Reject before publishing a pending-route decision or retiring a ring fork."""
    if not data.get("_collected_local_only"):
        return
    from .directory_runtime import routing_snapshot
    from .endpoint_routing import EndpointRouteResolver
    from .runtime_data import require_runtime_data

    runtime = require_runtime_data(hass)
    config = runtime.transport_config
    resolver = EndpointRouteResolver(
        hass, str(config.get("advertise_host") or ""), int(config["sip_port"])
    ).for_call(str(data["call_id"]), trunk_id=trunk_id)
    validate_collected_route(
        hass, resolver.route(data["destination"], routing_snapshot(runtime)),
        local_only=True,
    )
