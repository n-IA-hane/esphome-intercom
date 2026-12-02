"""One automation decision window per stage on the existing call generation."""

import asyncio
import time

from .call_activity import CallActivityKind
from .automation_routing import route_window_snapshot
from .endpoint_lifecycle import call_registry
from .route_precedence import RouteProposalWindow
from .routing_selection import RouteChoice
from .runtime_data import registration_data

SIP_ROUTE_DECISION_TIMEOUT = 1.5


async def request_route_window(hass, session, *, invite=None, decision=None,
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
    if existing is not None and existing.get("initial_route_window"):
        result = await asyncio.shield(existing["task"])
        if existing["decision_scope"] == scope:
            return result
        return await request_route_window(hass, session, invite=invite, decision=decision,
            timeout=timeout, stage=stage, timeout_result=timeout_result)
    if existing is not None:
        raise RuntimeError("Another route operation owns this call's decision")
    future = asyncio.get_running_loop().create_future()
    now = time.time()
    deadline = now + float(timeout)
    default_destination = str(getattr(decision, "target", "") or session.callee)
    facts = route_window_snapshot(invite, decision,
        trunk_invite=session.metadata.get("ingress") == "trunk",
        default_destination=default_destination) if invite is not None else {}
    route = {"future": future, "invite": invite, "decision": decision,
             "created_at": now, "expires_at": deadline, "decision_deadline": deadline,
             "initial_route_window": True, "decision_scope": scope,
             "fallback_destination": default_destination}
    registry.set_pending_route(session.call_id, route)

    def valid():
        return (session.live and not future.done()
                and registry.get_session(session.call_id, generation=session.generation) is session
                and registry.artifact_for(session.call_id, "pending_route") is route)

    def ambiguous():
        if valid():
            registry.record_route(session.call_id, action="decline", source="automation:ambiguous")
            future.set_result(RouteChoice(action="decline", status=485, reason="Ambiguous",
                                          decline_reason="ambiguous_destination"))

    proposals = RouteProposalWindow(dict(registration_data(hass).route_trigger_filters),
                                    valid=valid, ambiguous=ambiguous)
    route["proposals"] = proposals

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
                registry.take_pending_route(session.call_id)

    route["task"] = session.create_task(settle(), name="route-decision")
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
    return await asyncio.shield(route["task"])
