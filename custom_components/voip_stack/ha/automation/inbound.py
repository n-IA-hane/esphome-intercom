# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Adapt inbound SIP and logical origination to the shared PBX route window."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable, Protocol

from homeassistant.core import HomeAssistant

from .routing_automation import request_route_window
from ...pbx.call.route_selection import RouteChoice as AutomationRoute
from .routing_automation import SIP_ROUTE_DECISION_TIMEOUT as SIP_ROUTE_DECISION_TIMEOUT
from ..runtime.entry import call_runtime_artifacts as call_registry
from ...pbx.call.observations import CallState
from ...core.trace import trace_call

if TYPE_CHECKING:
    from ...pbx.plan.routing import RouteDecision
    from ...drivers.sip.sip_listener import SipInvite

_LOGGER = logging.getLogger(__name__)


class AutomationRouteRuntime(Protocol):
    """Dependencies used by the route decision window."""

    hass: HomeAssistant
    ha_peer_name: Callable[..., str]


async def request_route_override(
    *,
    runtime: AutomationRouteRuntime,
    invite: SipInvite,
    decision: RouteDecision,
    authenticated_account: bool,
    caller_is_trusted_endpoint: bool,
    automation_routing_enabled: bool,
    trunk_invite: bool,
    native_override: bool = False,
) -> AutomationRoute:
    """Open one bounded automation window or keep the dialplan default."""

    event_override = automation_routing_enabled and not authenticated_account
    if not caller_is_trusted_endpoint or not (native_override or event_override):
        trace_call(
            _LOGGER, invite.call_id,
            "Using the central dialplan without a routing-action window: %s",
            "authenticated SIP account" if authenticated_account and not native_override
            else "caller is not trusted for routing actions" if not caller_is_trusted_endpoint
            else "routing actions are disabled",
        )
        return AutomationRoute()

    hass = runtime.hass
    registry = call_registry(hass)
    session = registry.upsert(
        invite.call_id, state=CallState.CONNECTING.value,
        caller=invite.caller, callee=decision.target or invite.target,
        route_kind=decision.action.value,
    )
    if session is None:
        return AutomationRoute()
    payload = await request_route_window(hass, session, invite=invite, decision=decision,
                                         wait_for_event_routing=event_override)
    return AutomationRoute.from_payload(payload)
