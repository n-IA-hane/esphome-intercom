# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read canonical group subentries and project their ordered phone memberships."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ...pbx.account.membership import GROUP_MEMBERSHIP_VERSION
from ...pbx.account.membership import MEMBERSHIP_FIELDS, membership_names, membership_value
from ...pbx.account.identity import normalize_roster_key

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry

GROUP_SUBENTRY_TYPE = "group"
CONFERENCE_MEMBERSHIP_VERSION = "conference_membership_version"
GROUP_MEMBERSHIP_FIELDS = {**MEMBERSHIP_FIELDS, "conference": "conference_group"}


class InvalidGroupExtension(ValueError):
    """The group editor can identify the invalid extension without parsing a message."""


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


def membership_group_records(entry, kind):
    """Read configured choices, including conference upgrade input before migration."""
    records = group_records(entry, kind)
    version = CONFERENCE_MEMBERSHIP_VERSION if kind == "conference" else GROUP_MEMBERSHIP_VERSION
    if entry.data.get(version) != 1:
        from .account_records import phone_subentries
        from .store import manual_contact_dicts

        field = GROUP_MEMBERSHIP_FIELDS[kind]
        declarations = [row.data.get(field) for row in phone_subentries(entry)]
        if kind != "queue":
            declarations.extend((row.get("metadata") or {}).get(field) for row in manual_contact_dicts(entry))
        known = {normalize_roster_key(row["name"]) for row in records.values()}
        for value in declarations:
            for name in membership_names(field, value):
                if normalize_roster_key(name) not in known:
                    records[name] = {"kind": kind, "name": name}
                    known.add(normalize_roster_key(name))
    return records


def resolve_membership_references(entry, field, value):
    """Validate one interactive selection without creating or migrating a group."""
    kind = next((kind for kind, owned in GROUP_MEMBERSHIP_FIELDS.items() if owned == field), None)
    if kind is None:
        raise ValueError("Unsupported phone membership field")
    records = membership_group_records(entry, kind)
    aliases = {}
    for identity, record in records.items():
        for reference in (identity, record["name"], record.get("extension", "")):
            if key := normalize_roster_key(reference):
                aliases.setdefault(key, set()).add(record["name"])
    selected = []
    for reference in membership_names(field, value):
        names = aliases.get(normalize_roster_key(reference), ())
        if len(names) != 1:
            raise ValueError("Select existing groups; create new groups in the group editor")
        selected.append(next(iter(names)))
    return membership_value(field, selected)


def conference_membership_text(previous, names):
    """Keep the saved CSV order and spelling when the owner has not changed it."""
    names = tuple(names)
    desired = {normalize_roster_key(name): name for name in names}
    old = membership_names("conference_group", previous)
    old_keys = {normalize_roster_key(name) for name in old}
    if isinstance(previous, str) and old_keys == desired.keys():
        return previous
    retained = tuple(name for name in old if normalize_roster_key(name) in desired)
    ordered = (*retained, *(name for name in names if normalize_roster_key(name) not in old_keys))
    return previous if isinstance(previous, str) and old == ordered else ", ".join(ordered)


@dataclass(slots=True)
class PhoneMemberships:
    """Ordered names from the group records which declare one account."""

    queues: list[str] = field(default_factory=list)
    ring_groups: list[str] = field(default_factory=list)
    conference_groups: list[str] = field(default_factory=list)


def group_membership_index(entry: ConfigEntry, endpoint_ids: Iterable[str], *, records=None) -> dict[str, PhoneMemberships]:
    """Read each native group once for all requested account projections."""
    if getattr(entry, "data", {}).get(GROUP_MEMBERSHIP_VERSION) != 1:
        return {}
    memberships = {identity: PhoneMemberships() for identity in endpoint_ids}
    for record in (group_records(entry) if records is None else records).values():
        kind = record.get("kind")
        if kind not in GROUP_MEMBERSHIP_FIELDS:
            continue
        if kind == "conference" and entry.data.get(CONFERENCE_MEMBERSHIP_VERSION) != 1:
            continue
        for identity in dict.fromkeys(record.get("members", ())):
            account = memberships.get(identity)
            if account is not None:
                names = (account.queues if kind == "queue" else account.ring_groups
                         if kind == "ring" else account.conference_groups)
                names.append(record["name"])
    return memberships


def project_phone_memberships(entry, endpoint_id, data):
    """Project account and firmware fields from the native group owner."""
    result = dict(data)
    memberships = group_membership_index(entry, (endpoint_id,)).get(endpoint_id)
    if memberships is not None:
        result.update(queues=memberships.queues, ring_group=", ".join(memberships.ring_groups))
        if entry.data.get(CONFERENCE_MEMBERSHIP_VERSION) == 1 and (
                "conference_group" in result or memberships.conference_groups):
            result["conference_group"] = conference_membership_text(
                result.get("conference_group", ""), memberships.conference_groups)
    return result
