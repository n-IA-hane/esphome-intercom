# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve phone-only permissions against the same directory as the PBX."""
from __future__ import annotations

from ...pbx.account.phone_policy import DestinationKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.route_selection import DestinationSource
from ...pbx.plan.directory import DirectoryService, GroupKind
from ...pbx.plan.errors import PlanAdmissionError
from ...pbx.plan.router import resolve_ha_router
from ...pbx.plan.routing import RouteAction


def _phone_key(runtime, endpoint):
    # A configured account retains its native identity across a login rename.
    identity = runtime.endpoints.subentry_ids.get(endpoint.endpoint_id, endpoint.endpoint_id)
    return "phone:" + identity


def destination_key(runtime, row):
    """Only configured local phones, named ring groups and queues can be selected."""
    if row is None:
        return ""
    if row.service is not None:
        if row.service.kind is DirectoryService.QUEUE and row.service.identity:
            return "queue:" + row.service.identity
        return ""
    if row.group is not None:
        if row.group.kind is GroupKind.RING and row.group.identity:
            return "ring:" + row.group.identity
        return ""
    endpoint = runtime.endpoints.get(row.reference.endpoint_id)
    return _phone_key(runtime, endpoint) if endpoint is not None else ""


def destination_choices(runtime):
    if runtime is None or runtime.directory is None:
        return {}
    return {key: (row.display_name, row.extension or row.display_name)
            for row in runtime.directory.snapshot() if (key := destination_key(runtime, row))}


def transfer_allowed(runtime, decision, selected: frozenset[str]) -> bool:
    """Check the resolved route, including every member and configured diversion."""
    if not selected or runtime.directory is None:
        return False
    entries = list(runtime.directory.snapshot())

    def safe_redirect(value, visited):
        if not value:
            return True
        endpoint = runtime.endpoints.get(value)
        target = endpoint.username if endpoint is not None else value
        return allowed(resolve_ha_router(target, entries, trunk_ready=False), visited)

    def safe_member(endpoint, visited):
        if endpoint is None:
            return False
        for _, destination in endpoint.policy.destinations():
            if destination is None or destination.kind is DestinationKind.HANGUP:
                continue
            if destination.kind is not DestinationKind.CONTACT or not safe_redirect(destination.target, visited):
                return False
        return True

    def allowed(route, visited):
        row = route.entry
        if row is None or not row.enabled or len(visited) >= 8:
            return False
        key = destination_key(runtime, row)
        # A PBX-created queue attempt contains a subset of its reserved members,
        # never a new address selected by the caller or conversation agent.
        selection = route.selection
        attempt = (route.action is RouteAction.GROUP and row.group is not None
                   and row.group.kind is GroupKind.RING and not row.group.identity
                   and selection is not None and selection.source is DestinationSource.CONFIGURATION
                   and selection.queue_id and not selection.queue_exit_reason)
        if attempt:
            key = "queue:" + selection.queue_id
        if not key or key not in selected or key in visited:
            return False
        visited = visited | {key}
        if key.startswith("phone:"):
            # The account planner expands the same approved account into a
            # transport fork after the first plan admission.
            account_fork = (route.action is RouteAction.GROUP and route.account is not None
                            and route.account.endpoint_id == row.reference.endpoint_id)
            return ((route.action in {RouteAction.FORWARD, RouteAction.ANSWER_HA} or account_fork)
                    and safe_member(runtime.endpoints.get(row.reference.endpoint_id), visited))
        if key.startswith("ring:"):
            return (route.action is RouteAction.GROUP and bool(row.group.members)
                    and all(safe_member(runtime.endpoints.get(member), visited) for member in row.group.members)
                    and safe_redirect(row.fallback, visited))
        if not attempt and route.action is not RouteAction.QUEUE:
            return False
        manager = runtime.queues
        identity = key.removeprefix("queue:")
        queue = manager.resolve(identity) if manager is not None else None
        if queue is None or queue.queue_id != identity or not queue.members:
            return False
        if attempt and (not row.group.members or any(
                (member := runtime.endpoints.by_username(username)) is None or member.endpoint_id not in queue.members
                for username in row.group.members)):
            return False
        try:
            policy = manager.policy(identity)
        except (KeyError, ValueError):
            return False
        return (all(safe_member(runtime.endpoints.get(member), visited) for member in queue.members)
                and all(safe_redirect(target, visited) for target in policy.fallback_destinations()))

    return allowed(decision, frozenset())


def require_allowed_route(runtime, decision, permissions):
    if permissions.allowed_routes is not None and not transfer_allowed(runtime, decision, permissions.allowed_routes):
        raise PlanAdmissionError(TerminalReason.FORBIDDEN,
            "The destination is outside this call's permitted routes", code="destination_not_allowed")
