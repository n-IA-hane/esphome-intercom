# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Transport-independent PBX routing primitives."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from .directory_aliases import peer_for_target, same_route_name
from ..account.phone_endpoint import EndpointAvailability, PhoneEndpoint

if TYPE_CHECKING:
    from .peer import Peer
    from .roster import RosterEntry


def unique_group_members(value: object) -> list[str]:
    """Return ordered, case-insensitively unique dial-group members."""

    members: list[str] = []
    seen: set[str] = set()
    raw_members = value.split(",") if isinstance(value, str) else (value or [])
    if not isinstance(raw_members, Iterable):
        raise TypeError("Group members must be iterable")
    for raw in raw_members:
        member = str(raw).strip()
        key = member.casefold()
        if member and key not in seen:
            seen.add(key)
            members.append(member)
    return members


def roster_entry_for_target(
    target: str,
    entries: list[RosterEntry],
) -> RosterEntry | None:
    """Resolve a public dial target through the canonical directory rules."""
    from .roster import find_entry

    return find_entry(entries, target, include_number=False)


def browser_endpoint_can_ring(endpoint: PhoneEndpoint | None) -> bool:
    """Admit an enabled, online account after Dial found its live document.

    This is account policy only. The caller must retain the exact document
    lease supplied by EndpointDialer; a saved binding is never a contact.
    """
    return bool(endpoint is not None
        and not endpoint.dnd
        and endpoint.availability is EndpointAvailability.AVAILABLE)


def caller_matches_group_member(
    caller: str,
    source_host: str,
    member: str,
    peers: list[Peer],
    *,
    source_endpoint_id: str = "",
) -> bool:
    """Return whether a group member is the originating endpoint.

    SIP identity wins over transport address. The host fallback is retained
    only for one uniquely identified legacy peer, because multiple phones may
    legitimately share an address through NAT.
    """

    if same_route_name(member, caller):
        return True
    peer = peer_for_target(member, peers)
    if source_endpoint_id:
        return bool(
            peer is not None
            and peer.endpoint_id
            and peer.endpoint_id == source_endpoint_id
        )
    if peer is None or not peer.host or peer.host != source_host:
        return False
    return sum(1 for candidate in peers if candidate.host == source_host) == 1
