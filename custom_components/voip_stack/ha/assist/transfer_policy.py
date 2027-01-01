# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve phone-only permissions against the same directory as the PBX."""
from __future__ import annotations

from dataclasses import dataclass, field

from ...pbx.account.phone_policy import DestinationKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.route_selection import DestinationSource
from ...pbx.plan.directory import DirectoryService, GroupDestination, GroupKind, MailboxMode
from ...pbx.plan.errors import PlanAdmissionError
from ...pbx.plan.router import resolve_ha_router
from ...pbx.plan.routing import RouteAction


@dataclass(frozen=True, slots=True)
class AreaRing(GroupDestination):
    """Only a locally constructed Assist fork can use individual account approvals."""

    owners: tuple[str, ...] = field(default=(), repr=False)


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


def approved_account(runtime, target, selected, *, hass=None):
    """Match one approved extension or display name, never a SIP command or an entity ID."""
    from ...pbx.plan.roster import RosterError

    if not isinstance(target, str) or not target.strip() or not runtime.directory or runtime.directory.closed:
        return None
    target = target.strip()
    try:
        from .spoken_target import spoken_alternative
        row = runtime.directory.resolve(target)
        if row is None and (name := spoken_alternative(target)):
            target = name
            row = runtime.directory.resolve(name)
    except RosterError:
        return None
    if row is None and hass is not None:
        return approved_person(hass, runtime, target, selected)
    if (row is None or not row.enabled or row.service or row.group
            or target.casefold() not in (row.display_name.casefold(), row.extension.casefold())):
        return None
    endpoint = runtime.endpoints.get(row.reference.endpoint_id)
    return endpoint if endpoint and _phone_key(runtime, endpoint) in selected else None


def approved_person(hass, runtime, target, selected):
    """Match a unique name in the shared phonebook or the receptionist's approved lines."""
    from .account_commands import assigned_person_state

    if not target or not target[0].isalpha() or any(ch in target for ch in ".:@*#+/"):
        return None
    matches = {}
    for row in runtime.directory.snapshot():
        if not row.enabled or row.group or row.service:
            continue
        if selected is None:
            if row.visible_to or not row.metadata.get("directory_shared", True) or not runtime.directory.listing_current(row):
                continue
        elif destination_key(runtime, row) not in selected:
            continue
        endpoint = runtime.endpoints.get(row.reference.endpoint_id)
        if endpoint is None:
            continue
        state = assigned_person_state(hass, endpoint)
        if state and str(state.attributes.get("friendly_name") or "").strip().casefold() == target.casefold():
            matches[endpoint.endpoint_id] = endpoint
    return next(iter(matches.values())) if len(matches) == 1 else None


def transfer_allowed(runtime, decision, selected: frozenset[str]) -> bool:
    """Check direct choices and local membership. Queues own their exit policy."""
    if not selected or runtime.directory is None:
        return False
    entries = None

    def safe_redirect(value, visited):
        nonlocal entries
        if not value:
            return True
        if entries is None:
            entries = list(runtime.directory.snapshot())
        endpoint = runtime.endpoints.get(value)
        target = endpoint.username if endpoint is not None else value
        return allowed(resolve_ha_router(target, entries, trunk_ready=False), visited)

    def safe_member(endpoint, visited):
        if endpoint is None:
            return False
        for name, destination in endpoint.policy.destinations():
            # That rule acts on calls the phone makes, never on a transfer to it.
            if name == "external_blocked" or destination is None or destination.kind is DestinationKind.HANGUP:
                continue
            if destination.kind is not DestinationKind.CONTACT or not safe_redirect(destination.target, visited):
                return False
        return True

    def allowed(route, visited):
        row = route.entry
        if row is None or not row.enabled or len(visited) >= 8:
            return False
        if isinstance(row.group, AreaRing):
            # A local Assist fork must still own every individual approval
            # when the PBX admits the route. No group or queue grants access.
            group = row.group
            if (route.action is not RouteAction.GROUP or group.kind is not GroupKind.RING
                    or group.identity or row.fallback or not group.members or len(group.members) != len(group.owners)):
                return False
            return all(key in selected and key not in visited
                       and (endpoint := runtime.endpoints.by_username(member)) is not None
                       and _phone_key(runtime, endpoint) == key and safe_member(endpoint, visited | {key})
                       for member, key in zip(group.members, group.owners, strict=True))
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
            if route.action not in {RouteAction.FORWARD, RouteAction.ANSWER_HA} and not account_fork:
                return False
            # The account itself still needs approval. Only inspect personal
            # destinations when this explicit choice can actually reach them.
            if (selection is not None and selection.source is DestinationSource.ACTION
                    and not selection.follow_account_forwarding):
                return True
            return safe_member(runtime.endpoints.get(row.reference.endpoint_id), visited)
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
        # The assistant selects the queue. Its configured exits belong to
        # the PBX and are checked only if that specific exit actually runs.
        return all(runtime.endpoints.get(member) is not None for member in queue.members)

    return allowed(decision, frozenset())


def _queue_handoff(runtime, decision, selected):
    """Allow only an approved queue's own exit and its local HA continuation."""
    from ...apps.queue.policy import QUEUE_EXIT_REASONS

    choice = decision.selection
    row = decision.entry
    if (not choice or not choice.queue_id or "queue:" + choice.queue_id not in selected
            or not row or not row.enabled or decision.action is RouteAction.TRUNK):
        return False
    if choice.source is DestinationSource.CONFIGURATION:
        if choice.queue_exit_reason not in QUEUE_EXIT_REASONS or runtime.queues is None:
            return False
        try:
            policy = runtime.queues.policy(choice.queue_id)
        except (KeyError, ValueError):
            return False
        if not choice.destination or policy.fallback_for(choice.queue_exit_reason) != choice.destination:
            return False
        if decision.action is RouteAction.AUTOMATION:
            target = runtime.directory.resolve(choice.destination) if runtime.directory else None
            return bool(target and target.id == row.id and target.service == row.service)
    elif choice.source is not DestinationSource.QUEUE_AUTOMATION:
        return False
    if decision.action is RouteAction.VOICEMAIL:
        return row.mailbox is not None and row.mailbox.mode is MailboxMode.DEPOSIT
    key = destination_key(runtime, row)
    if key.startswith("ring:"):
        return (decision.action is RouteAction.GROUP and bool(row.group.members)
                and all(runtime.endpoints.get(member) is not None for member in row.group.members))
    if key.startswith("phone:"):
        return (decision.action in (RouteAction.FORWARD, RouteAction.ANSWER_HA)
                or (decision.action is RouteAction.GROUP and decision.account is not None
                    and decision.account.endpoint_id == row.reference.endpoint_id))
    return False


def require_allowed_route(runtime, decision, permissions, *, application=None):
    selected = permissions.allowed_routes
    if selected is not None and application is not None:
        from .assist_application import AssistCall
        from ..configuration.assist_profiles import profile_current

        # A failed offer can return to Reception and start another leg
        # without a new tool call. Its original profile must still be valid.
        if isinstance(application, AssistCall) and not profile_current(application.hass, application.profile):
            raise PlanAdmissionError(TerminalReason.FORBIDDEN,
                "The telephone assistant's permissions have changed", code="destination_not_allowed")
    if (selected and decision.action is RouteAction.VOICEMAIL and decision.entry
            and (mailbox := decision.entry.mailbox) and mailbox.mode is MailboxMode.DEPOSIT):
        owner = runtime.endpoints.subentry_ids.get(mailbox.endpoint_id)
        if owner and "voicemail:" + owner in selected:
            return
    if selected is not None and not (_queue_handoff(runtime, decision, selected)
                                     or transfer_allowed(runtime, decision, selected)):
        raise PlanAdmissionError(TerminalReason.FORBIDDEN,
            "The destination is outside this call's permitted routes", code="destination_not_allowed")
