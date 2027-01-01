"""Resolve a number of the account's own contact directly onto an authorized SIP line."""
from __future__ import annotations

from ...pbx.plan.router import explicit_trunk_route
from ...pbx.plan.routing import RouteAction, RouteDecision
from ...pbx.call.causes import TerminalReason
from ...pbx.call.route_selection import DestinationSelection
from ...pbx.plan.trunk_policy import external_call_denied
from ..configuration.entry import config_entry
from ..configuration.linked_numbers import selected_number
from ..runtime.entry import require_runtime_data
from .trunk_selection import select_call_trunk


def linked_number_resolver(hass, inherited=""):
    """Resolve at the policy boundary. No contact alias or extension lookup follows."""
    def resolve(endpoint, number_id):
        from dataclasses import replace

        runtime = require_runtime_data(hass)
        endpoint_id = endpoint.endpoint_id
        linked = selected_number(config_entry(hass), runtime, endpoint_id, number_id)
        if linked is None or runtime.endpoints.get(endpoint_id) is not endpoint:
            return RouteDecision(RouteAction.REJECT, refusal=TerminalReason.UNAVAILABLE)
        if external_call_denied(runtime.transport_config, endpoint_id, number=linked.number):
            return RouteDecision(RouteAction.REJECT, refusal=TerminalReason.FORBIDDEN)
        trunk = select_call_trunk(hass, inherited=inherited, endpoint_id=endpoint_id)
        decision = explicit_trunk_route(linked.number, [], trunk.identity, trunk_ready=trunk.available)
        return replace(decision, selection=DestinationSelection.configured(
            linked.number, number_kind=linked.kind, number_owner=linked.owner))

    return resolve
