"""Read canonical group subentries and project their ordered phone memberships."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ...pbx.account.membership import GROUP_MEMBERSHIP_VERSION

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

GROUP_SUBENTRY_TYPE = "group"


def group_subentries(entry):
    return [item for item in entry.subentries.values() if item.subentry_type == GROUP_SUBENTRY_TYPE]


def group_records(entry, kind=None):
    records = {}
    for item in group_subentries(entry):
        if kind is not None and item.data.get("kind") != kind:
            continue
        data = dict(item.data)
        if data.get("kind") == "queue" and "members" in data:
            data["policy"] = {**data.get("policy", {}), 'enabled': bool(data.get('enabled', True)),
                              "agent_order": list(data["members"])}
        records[str(data.get("group_id") or item.subentry_id)] = data
    return records


@dataclass(slots=True)
class PhoneMemberships:
    """Ordered names from the group records which declare one account."""

    queues: list[str] = field(default_factory=list)
    ring_groups: list[str] = field(default_factory=list)


def group_membership_index(entry: ConfigEntry, endpoint_ids: Iterable[str]) -> dict[str, PhoneMemberships]:
    """Read each native group once for all requested account projections."""
    if getattr(entry, "data", {}).get(GROUP_MEMBERSHIP_VERSION) != 1:
        return {}
    memberships = {identity: PhoneMemberships() for identity in endpoint_ids}
    for record in group_records(entry).values():
        kind = record.get("kind")
        if kind not in {"queue", "ring"}:
            continue
        for identity in dict.fromkeys(record.get("members", ())):
            account = memberships.get(identity)
            if account is not None:
                names = account.queues if kind == "queue" else account.ring_groups
                names.append(record["name"])
    return memberships


def project_phone_memberships(entry, endpoint_id, data):
    """Project account and firmware fields from the native group owner."""
    result = dict(data)
    memberships = group_membership_index(entry, (endpoint_id,)).get(endpoint_id)
    if memberships is not None:
        result.update(queues=memberships.queues, ring_group=", ".join(memberships.ring_groups))
    return result
