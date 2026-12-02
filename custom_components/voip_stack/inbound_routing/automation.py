"""Adapt inbound SIP and logical origination to the shared PBX route window."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Callable, Protocol

from homeassistant.core import HomeAssistant

from ..routing_automation import request_route_window
from ..routing_selection import RouteChoice as AutomationRoute
from ..routing_automation import SIP_ROUTE_DECISION_TIMEOUT as SIP_ROUTE_DECISION_TIMEOUT
from ..endpoint_lifecycle import call_registry
from ..fsm import CallState, TerminalReason
from ..pbx_trace import trace_call
from ..sip_listener import SipInviteResult

if TYPE_CHECKING:
    from ..router import RouteDecision
    from ..sip_listener import SipInvite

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

    if (
        (authenticated_account and not native_override)
        or not caller_is_trusted_endpoint
        or not automation_routing_enabled
    ):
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
    payload = await request_route_window(hass, session, invite=invite, decision=decision)
    return AutomationRoute.from_payload(payload)


def automation_rejection(
    *,
    hass: HomeAssistant,
    invite: SipInvite,
    route: AutomationRoute,
) -> SipInviteResult | None:
    """Convert an automation decline, busy or cancel into one SIP result."""

    if route.action not in {"decline", "busy", "cancel"}:
        return None
    if route.action == "busy":
        status = route.status or 486
        reason = route.reason or "Busy Here"
        app_reason = TerminalReason.BUSY.value
    elif route.action == "cancel":
        status = route.status or 487
        reason = route.reason or "Request Terminated"
        app_reason = TerminalReason.CANCELLED.value
    else:
        status = route.status or 603
        reason = route.reason or "Decline"
        app_reason = route.decline_reason or TerminalReason.DECLINED.value
    return SipInviteResult(
        status,
        reason,
        to_tag="",
        decline_reason=app_reason,
    )
