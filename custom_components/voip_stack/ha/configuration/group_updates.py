# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare and persist native group membership declarations from any HA editor."""

from homeassistant.config_entries import ConfigSubentry

from ...pbx.account.identity import normalize_roster_key
from ...pbx.account.membership import membership_names
from .group_config import normalize_group_data, reconcile_group_records, validate_group_namespace
from .group_memberships import sync_group_membership_projection
from .group_records import GROUP_MEMBERSHIP_FIELDS, group_records, resolve_membership_references


def prepare_membership_updates(hass, entry, updates, *, reconcile=True, legacy_policy=False, allow_create=True):
    """Preflight the complete command before any membership is persisted."""
    if not allow_create:
        updates = {identity: {field: resolve_membership_references(entry, field, value)
                             for field, value in fields.items()} for identity, fields in updates.items()}
    if reconcile:
        reconcile_group_records(hass, entry)
    proposals = {}
    creations = []
    for endpoint_id, fields in updates.items():
        for field, value in fields.items():
            if field not in GROUP_MEMBERSHIP_FIELDS.values():
                raise ValueError("Unsupported phone membership field")
            kind = next(kind for kind, owned in GROUP_MEMBERSHIP_FIELDS.items() if field == owned)
            wanted = {normalize_roster_key(name): name for name in membership_names(field, value)}
            records = group_records(entry, kind)
            occupied = {normalize_roster_key(record["name"]): identity for identity, record in records.items()}
            for identity, original in records.items():
                record = proposals.get(identity, original)
                members = [member for member in record.get("members", ()) if member != endpoint_id]
                if normalize_roster_key(record["name"]) in wanted:
                    members = list(record.get("members", ())) if endpoint_id in record.get("members", ()) else [*members, endpoint_id]
                if members != record.get("members", []):
                    proposals[identity] = normalize_group_data({**record, "members": members}, identity=identity,
                        legacy_policy=legacy_policy)
            for key, name in wanted.items():
                if key in occupied:
                    continue
                existing = next((record for record in creations if record["kind"] == kind
                                 and normalize_roster_key(record["name"]) == key), None)
                if existing is not None:
                    if endpoint_id not in existing["members"]:
                        existing["members"].append(endpoint_id)
                    continue
                if any(normalize_roster_key(record["name"]) == key for record in creations):
                    raise ValueError("The same destination cannot be both a queue and a ring group")
                record = normalize_group_data({"kind": kind, "name": name, "members": [endpoint_id], "origin": "auto",
                    "extension": name if name.isascii() and name.isdigit() else ""})
                validate_group_namespace(hass, entry, record)
                creations.append(record)
    return creations, proposals


def apply_membership_updates(hass, entry, updates, *, allow_create=True):
    """Apply phone-level edits through the native group membership owner."""
    creations, proposals = prepare_membership_updates(hass, entry, updates, allow_create=allow_create)
    for record in creations:
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(subentry_type="group", title=record["name"],
            unique_id=f"group:{record['group_id']}", data=record))
    for row in tuple(entry.subentries.values()):
        if row.subentry_type == "group" and row.data.get("group_id") in proposals:
            hass.config_entries.async_update_subentry(entry, row, data=proposals[row.data["group_id"]])
    sync_group_membership_projection(hass, entry)


def set_phone_memberships(hass, entry, endpoint_id, field, value, *, allow_create=True):
    """Persist a phone's membership using the same native group editor contract."""
    apply_membership_updates(hass, entry, {endpoint_id: {field: value}}, allow_create=allow_create)
