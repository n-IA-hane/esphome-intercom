"""Shared composition inputs for tests of the real Plan and Dial route owner."""

from custom_components.voip_stack.ha.composition.application_composition import compose_plan
from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.ha.composition.forward_runtime import ForwardRuntime


def route_runtime(hass, runtime, *, browser_legs_for_member, prepare_outbound_leg):
    config = initialize_duration_config({
        **runtime.transport_config, "sip_port": 5060, "rtp_port": 48000,
        "advertise_host": "127.0.0.1"})
    runtime.transport_config.update(config)
    compose_call_runtime(hass, runtime)
    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    plan = compose_plan(hass, resolver, "127.0.0.1")
    runtime.plan = plan
    return ForwardRuntime(hass, config, "127.0.0.1", resolver,
        browser_legs_for_member, prepare_outbound_leg, plan)

async def dial_group(runtime, session, source_leg, entry, *, selection=None):
    """Submit an admitted group and its actual source to the ordinary route engine."""
    from custom_components.voip_stack.ha.composition.routing.forward_operation import execute_resolved_route
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision

    selected = selection or DestinationSelection(entry.id)
    decision = RouteDecision(RouteAction.GROUP, target=selected.destination, entry=entry, selection=selected)
    return await execute_resolved_route(runtime, session, decision, [], [], source_driver=source_leg.driver,
                                        selection=selected)
