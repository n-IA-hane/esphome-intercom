"""Resolve the selected account's cell directly onto an authorized SIP line."""
from __future__ import annotations

from ....pbx.plan.router import explicit_trunk_route
from ....pbx.plan.routing import RouteAction, RouteDecision
from ....pbx.call.causes import TerminalReason
from ....pbx.call.route_selection import DestinationSelection
from ....pbx.plan.trunk_policy import external_call_denied
from ...configuration.entry import config_entry
from ...configuration.mobile import selected_mobile
from ...runtime.entry import require_runtime_data
from ...sip.trunk_selection import select_call_trunk


def mobile_resolver(hass, inherited=""):
    """Resolve at the policy boundary. No contact alias or extension lookup follows."""
    def resolve(endpoint, number_id):
        from dataclasses import replace

        runtime = require_runtime_data(hass)
        endpoint_id = endpoint.endpoint_id
        number = selected_mobile(config_entry(hass), runtime, endpoint_id, number_id)
        if not number or runtime.endpoints.get(endpoint_id) is not endpoint:
            return RouteDecision(RouteAction.REJECT, refusal=TerminalReason.UNAVAILABLE)
        if external_call_denied(runtime.transport_config, endpoint_id, number=number):
            return RouteDecision(RouteAction.REJECT, refusal=TerminalReason.FORBIDDEN)
        trunk = select_call_trunk(hass, inherited=inherited, endpoint_id=endpoint_id)
        decision = explicit_trunk_route(number, [], trunk.identity, trunk_ready=trunk.available)
        return replace(decision, selection=DestinationSelection.configured(number))

    return resolve
