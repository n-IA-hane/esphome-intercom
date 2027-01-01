# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One automation decision window per stage on the existing call generation."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
import time
from typing import TYPE_CHECKING

from ...core.sip import make_call_id
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.pending_route import PendingRoute
from ...pbx.call.route_selection import RouteChoice
from ...pbx.plan.route_precedence import RouteProposalWindow
from ..runtime.entry import call_runtime_artifacts as call_registry
from ..runtime.entry import registration_data
from ..sip.trunk_access import admit_selection
from .automation_routing import RouteRequest, has_native_route_window, route_window_snapshot

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...pbx.plan.routing import RouteDecision

_LOGGER = logging.getLogger(__name__)
SIP_ROUTE_DECISION_TIMEOUT = 1.5


def prepare_outgoing_route_request(
    hass: HomeAssistant, decision: RouteDecision, *, destination: str, caller_name: str,
    source_account_username: str, source_extension: str, fallback_number: str, trunk_id: str,
) -> RouteRequest | None:
    """Allocate a logical Call-ID only for a matching native route trigger."""
    request = RouteRequest("", caller_name, destination,
        caller_number=source_extension or fallback_number, caller_name=caller_name,
        called_number=str(getattr(decision.entry, "number", "") or destination),
        source_account_username=source_account_username, source_extension=source_extension,
        outbound_trunk_id=trunk_id)
    if not has_native_route_window(hass, request, decision):
        return None
    return replace(request, call_id=make_call_id("ha"))


def admit_outgoing_route_choice(
    hass: HomeAssistant, decision: RouteDecision, choice: RouteChoice,
) -> RouteDecision:
    """Check the selected destination and apply its ringing budget to the final route."""
    return admit_selection(hass, choice.selection, replace(decision, ringing_timeout=choice.ringing_timeout))


async def request_route_window(hass, session, *, invite=None, decision=None, wait_for_event_routing=False,
                               timeout=SIP_ROUTE_DECISION_TIMEOUT, stage="initial", timeout_result=None):
    """Share the original future, deadline and accepted result without a registry."""
    registry = call_registry(hass)
    if registry.get_session(session.call_id, generation=session.generation) is not session or not session.live:
        return RouteChoice(action="cancel")
    scope = (stage, str(getattr(invite, "call_id", "") or session.call_id))
    cached = session.artifacts.routing_decisions
    if scope in cached:
        return RouteChoice.from_payload(cached[scope])
    existing = registry.artifact_for(session.call_id, "pending_route")
    if existing is not None and existing.decision_scope is not None:
        result = await asyncio.shield(existing.task)
        if existing.decision_scope == scope:
            return result
        return await request_route_window(hass, session, invite=invite, decision=decision,
            wait_for_event_routing=wait_for_event_routing,
            timeout=timeout, stage=stage, timeout_result=timeout_result)
    if existing is not None:
        raise RuntimeError("Another route operation owns this call's decision")
    future = asyncio.get_running_loop().create_future()
    now = time.time()
    deadline = now + float(timeout)
    default_destination = str(getattr(decision, "target", "") or session.callee)
    facts = route_window_snapshot(invite, decision,
        trunk_invite=session.routing_origin.ingress == "trunk",
        default_destination=default_destination) if invite is not None else {}
    route = PendingRoute(future=future, invite=invite, decision_scope=scope)
    route.publish(registry, session.call_id)

    def valid():
        return (session.live and not future.done()
                and registry.get_session(session.call_id, generation=session.generation) is session
                and registry.artifact_for(session.call_id, "pending_route") is route)

    def ambiguous():
        if valid():
            registry.record_route(session.call_id, action="decline", source="automation:ambiguous")
            future.set_result(RouteChoice(action="decline", status=485, reason="Ambiguous",
                                          decline_reason="ambiguous_destination"))
            # A single repair across repeated calls. Do not retain caller data,
            # raw destinations, or user-supplied SIP URIs in the issue registry.
            from homeassistant.helpers import issue_registry as ir
            from ..configuration.const import DOMAIN

            issue_id = "ambiguous_call_routing"
            from homeassistant.helpers import entity_registry as er

            entities = er.async_get(hass)
            labels = []
            for rule_id in proposals.conflicting_rules:
                entity_id = entities.async_get_entity_id("automation", "automation", rule_id)
                state = hass.states.get(entity_id) if entity_id else None
                if state is not None:
                    labels.append(f"{state.name} ({entity_id})")
                elif entity_id:
                    labels.append(entity_id)
            placeholders = {"rules": ", ".join(sorted(labels)) or "?"}
            issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
            if issue is None or issue.translation_placeholders != placeholders:
                _LOGGER.warning("Conflicting VoIP routing automations rejected a call. Check routing priorities")
                ir.async_create_issue(hass, DOMAIN, issue_id, is_fixable=False, is_persistent=False,
                    severity=ir.IssueSeverity.WARNING, translation_key=issue_id,
                    translation_placeholders=placeholders)

    def exhausted():
        future.set_result(RouteChoice.from_payload(timeout_result))

    # Event Entity automations can still decide after all native triggers abstain.
    proposals = RouteProposalWindow(dict(registration_data(hass).route_trigger_filters),
                                    valid=valid, ambiguous=ambiguous,
                                    exhausted=None if wait_for_event_routing else exhausted)
    route.proposals = proposals

    async def settle():
        try:
            try:
                payload = await asyncio.wait_for(asyncio.shield(future), max(0, deadline - time.time()))
            except TimeoutError:
                proposals.expire()
                payload = future.result() if future.done() and not future.cancelled() else RouteChoice.from_payload(timeout_result)
                if not future.done():
                    future.set_result(payload)
            payload = RouteChoice.from_payload(payload)
            if session.live:
                session.artifacts.routing_decisions[scope] = payload
            return payload
        finally:
            proposals.close()
            if not future.done():
                future.cancel()
            if registry.artifact_for(session.call_id, "pending_route") is route:
                route.withdraw()

    route.task = session.create_task(settle(), name="route-decision")
    session.record_activity(CallActivityKind.ROUTE_REQUESTED,
        deadline=deadline, timeout_ms=int(float(timeout) * 1000),
        destination=facts.get("destination", default_destination),
        called_extension=facts.get("called_extension", ""),
        caller_route=str(getattr(invite, "routing_caller", "") or session.caller),
        target_route=str(getattr(invite, "routing_target", "") or session.callee),
        dialed_target=str(getattr(invite, "routing_target", "") or session.callee),
        target=default_destination, default_destination=default_destination,
        fallback_destination=default_destination,
        source_host=str(getattr(invite, "source_host", "") or ""),
        source_account_username=facts.get("source_account_username", ""),
        dest_account_username=facts.get("dest_account_username", ""),
        source_extension=facts.get("source_extension", ""),
        dest_extension=facts.get("dest_extension", ""))
    return await asyncio.shield(route.task)
