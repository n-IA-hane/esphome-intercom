# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Logical destination policy, independent of signaling and Home Assistant."""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging
from typing import TYPE_CHECKING, Callable

from ..call.causes import TerminalReason
from ..account.phone_endpoint import EndpointAvailability, PhoneEndpoint
from .routing import RouteAction, RouteReason
from ..account.phone_policy import DestinationKind, PhoneDestination
from ...core.trace import trace_call

if TYPE_CHECKING:
    from ..account.endpoint_registry import EndpointRegistry
    from ..call.route_selection import RouteChoice
    from .roster import RosterEntry
    from .routing import RouteDecision

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TargetRefusal:
    cause: TerminalReason
    detail: str = ""


@dataclass(frozen=True, slots=True)
class TargetResolution:
    decision: RouteDecision
    endpoint: PhoneEndpoint | None
    failure: TargetRefusal | None = None
    forwarded_endpoint_ids: tuple[str, ...] = ()


def route_rejection_cause(decision: RouteDecision) -> TerminalReason:
    if decision.refusal is not None:
        return decision.refusal
    if decision.action is RouteAction.BUSY:
        return TerminalReason.BUSY
    return {
        RouteReason.TARGET_DISABLED: TerminalReason.FORBIDDEN,
        RouteReason.TARGET_UNREACHABLE: TerminalReason.UNAVAILABLE,
        RouteReason.TRUNK_UNAVAILABLE: TerminalReason.UNAVAILABLE,
        RouteReason.AMBIGUOUS_EXTENSION: TerminalReason.AMBIGUOUS_DESTINATION,
        RouteReason.AMBIGUOUS_DESTINATION: TerminalReason.AMBIGUOUS_DESTINATION,
        RouteReason.MEDIA_INCOMPATIBLE: TerminalReason.MEDIA_INCOMPATIBLE,
    }.get(decision.reason, TerminalReason.NOT_FOUND)


def phone_refusal(
    endpoint: PhoneEndpoint | None, call_id: str, *, availability_precedes_busy: bool = False,
) -> TargetRefusal | None:
    if endpoint is None:
        return None
    if endpoint.dnd:
        return TargetRefusal(TerminalReason.DND, "dnd")
    if (endpoint.active_call_id and endpoint.active_call_id != call_id
            and (not availability_precedes_busy or endpoint.availability is EndpointAvailability.AVAILABLE)):
        return TargetRefusal(TerminalReason.BUSY, "busy")
    if endpoint.availability is EndpointAvailability.UNAVAILABLE:
        return TargetRefusal(TerminalReason.UNAVAILABLE, "target_disabled")
    if endpoint.availability is EndpointAvailability.OFFLINE:
        return TargetRefusal(TerminalReason.UNAVAILABLE, "target_unreachable")
    return None


def _decision_endpoint(
    endpoint_registry: EndpointRegistry | None,
    decision: RouteDecision,
) -> PhoneEndpoint | None:
    if endpoint_registry is None or decision.entry is None:
        return None
    endpoint_id = str((decision.entry.metadata or {}).get("endpoint_id") or "").strip()
    return endpoint_registry.get(endpoint_id) if endpoint_id else None


def initial_phone_fallback(
    choice: RouteChoice, decision: RouteDecision, endpoints: EndpointRegistry, call_id: str,
) -> RouteChoice:
    """Select one alternative before Dial, never on a busy, declined or forbidden call."""
    from ..call.route_selection import RouteChoice

    endpoint = _decision_endpoint(endpoints, decision)
    if (endpoint is None or endpoint.availability is EndpointAvailability.UNAVAILABLE
            or decision.reason is RouteReason.TARGET_DISABLED
            or (decision.action is RouteAction.REJECT and decision.reason is not RouteReason.TARGET_UNREACHABLE)):
        return choice
    refusal = phone_refusal(endpoint, call_id)
    if refusal is not None and refusal.cause is not TerminalReason.UNAVAILABLE:
        return choice
    if refusal is None and decision.reason is not RouteReason.TARGET_UNREACHABLE:
        return choice
    if choice.fallback_to_original:
        return RouteChoice(ringing_timeout=choice.ringing_timeout)
    if choice.fallback_destination:
        return replace(choice, selection=choice.selection.redirected(choice.fallback_destination),
            fallback_destination="")
    return choice


def _policy_route(rule: PhoneDestination, endpoints: EndpointRegistry | None,
                  roster_entries: list[RosterEntry],
                  route_resolver: Callable[[str, list[RosterEntry]], RouteDecision]) -> RouteDecision:
    """Resolve a saved rule to its current public alias before using the dial plan."""
    from ..call.route_selection import DestinationSelection

    target = f"voicemail.{rule.target}" if rule.kind is DestinationKind.VOICEMAIL else rule.target
    # Persisted endpoint references survive display-name/extension changes.
    endpoint = endpoints.get(target) if endpoints is not None else None
    if endpoint is not None:
        target = endpoint.username
    return replace(route_resolver(target, roster_entries), selection=DestinationSelection.configured(target))


def external_blocked_route(
    caller: PhoneEndpoint | None, denied: str, *, endpoint_registry: EndpointRegistry | None,
    roster_entries: list[RosterEntry],
    route_resolver: Callable[[str, list[RosterEntry]], RouteDecision],
) -> RouteDecision | None:
    """Select the caller's own alternative to an external call it may not make.

    A restriction inherited from a forwarding phone keeps its plain refusal.
    """
    rule = caller.policy.external_blocked if caller is not None and denied == caller.endpoint_id else None
    if rule is None or rule.kind not in {DestinationKind.CONTACT, DestinationKind.VOICEMAIL}:
        return None
    return _policy_route(rule, endpoint_registry, roster_entries, route_resolver)


def resolve_phone_target(
    *,
    decision: RouteDecision,
    endpoint_registry: EndpointRegistry | None,
    roster_entries: list[RosterEntry],
    route_resolver: Callable[[str, list[RosterEntry]], RouteDecision],
    linked_number_resolver: Callable[[PhoneEndpoint, str], RouteDecision] | None = None,
    call_id: str = "",
    apply_policy: bool = True,
) -> TargetResolution:
    """Resolve phone defaults before creating any transport or browser leg.

    Explicit automation decisions can bypass defaults. Permissions still belong
    to the caller and must be checked against the final route by the caller.
    """

    visited_endpoint_ids: set[str] = set()
    while True:
        candidate = _decision_endpoint(endpoint_registry, decision)
        if candidate is None or not apply_policy:
            return TargetResolution(decision, candidate, forwarded_endpoint_ids=tuple(sorted(visited_endpoint_ids)))
        if decision.reason is RouteReason.TARGET_DISABLED:
            return TargetResolution(decision, candidate, forwarded_endpoint_ids=tuple(sorted(visited_endpoint_ids)))
        fallback = candidate.policy.before_ringing(
            busy=bool(candidate.dnd or (candidate.active_call_id and candidate.active_call_id != call_id)),
            unavailable=candidate.availability is not EndpointAvailability.AVAILABLE,
        )
        if fallback is None:
            return TargetResolution(decision, candidate, forwarded_endpoint_ids=tuple(sorted(visited_endpoint_ids)))
        policy_reason = (
            "unconditional forwarding" if candidate.policy.always is not None
            else "do not disturb" if candidate.dnd
            else "busy" if candidate.active_call_id and candidate.active_call_id != call_id
            else "unavailable"
        )
        if fallback.kind is DestinationKind.HANGUP:
            trace_call(_LOGGER, call_id, "Phone %s policy rejects the call: %s",
                candidate.name, policy_reason)
            return TargetResolution(decision, candidate, TargetRefusal(TerminalReason.BUSY, "phone_policy"))
        if fallback.kind is DestinationKind.MOBILE:
            visited_endpoint_ids.add(candidate.endpoint_id)
            selected = linked_number_resolver(candidate, fallback.target) if linked_number_resolver else None
            if selected is None or selected.action is not RouteAction.TRUNK:
                cause = route_rejection_cause(selected) if selected else TerminalReason.UNAVAILABLE
                return TargetResolution(decision, None, TargetRefusal(cause, "linked_number_unavailable"))
            return TargetResolution(selected, None, forwarded_endpoint_ids=tuple(sorted(visited_endpoint_ids)))
        if candidate.endpoint_id in visited_endpoint_ids:
            _LOGGER.warning(
                "Phone forward loop rejected call_id=%s endpoint=%s visited=%s",
                call_id,
                candidate.endpoint_id,
                sorted(visited_endpoint_ids),
            )
            return TargetResolution(
                decision,
                candidate,
                TargetRefusal(TerminalReason.ROUTE_FAILED, "forward_loop"),
            )
        visited_endpoint_ids.add(candidate.endpoint_id)
        decision = _policy_route(fallback, endpoint_registry, roster_entries, route_resolver)
        trace_call(
            _LOGGER, call_id,
            "Phone %s redirects to %s: %s policy, route=%s",
            candidate.name,
            decision.entry.display_name if decision.entry is not None else decision.target,
            policy_reason, decision.action.value,
        )
