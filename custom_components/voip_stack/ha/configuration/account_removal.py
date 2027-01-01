"""Retire only references to a deleted native phone owner."""

from __future__ import annotations

from collections.abc import Mapping

from ...pbx.plan.inbound_numbers import EXACT, UNASSIGNED
from ...pbx.plan.feature_address import FeatureCodes
from ...pbx.plan.mailbox_address import parse_mailbox_address
from ...pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS
from .account_records import phone_endpoint_id, phone_subentries


def _key(value):
    return value.strip().casefold() if isinstance(value, str) else ""


def deleted_accounts(entry, previous):
    """Renaming or disabling an account retains the subentry that owns its data."""
    live = {_key(phone_endpoint_id(row)) for row in phone_subentries(entry)}
    return {data["endpoint_id"]: data for owner, _title, data in previous or ()
            if owner not in entry.subentries and data.get("endpoint_id")
            and _key(data["endpoint_id"]) not in live}


def _aliases(data):
    return {_key(data.get(field)) for field in ("endpoint_id", "username", "name", "extension")} - {""}


def _without_routes(raw, matches):
    data = dict(raw)
    for field in ("fallback", "fallback_destination", "offline_forward_target"):
        if matches(data.get(field)):
            data.pop(field)
            if field == "offline_forward_target":
                data.pop("offline_policy", None)
    if isinstance(policy := data.get("call_policy"), Mapping):
        data["call_policy"] = {key: value for key, value in policy.items()
            if not (key in {"always", "busy", "unavailable", "no_answer", "external_blocked"}
                    and isinstance(value, Mapping) and value.get("kind", "contact") in {"contact", "voicemail"}
                    and matches(value.get("target")))}
    return data


def _without_members(raw, matches):
    data = dict(raw)
    for field in ("members", "ring_members", "agent_order", "member_update"):
        if isinstance(rows := raw.get(field), (list, tuple)) and any(map(matches, rows)):
            data[field] = [row for row in rows if not matches(row)]
    return data


def _updated_record(row, matches, identifiers):
    data = dict(row.data)
    kind = row.subentry_type
    if kind == "phone":
        data = _without_routes(data, matches)
    elif kind in {"group", "paging"}:
        data = _without_members(_without_routes(data, matches), matches)
        if isinstance(policy := data.get("policy"), Mapping):
            policy = _without_members(policy, matches)
            for key in ("fallback", "fallback_full", "fallback_timeout", "fallback_no_agents",
                        "fallback_disabled", "fallback_removed", "fallback_key", "fallback_join_empty"):
                if matches(policy.get(key)):
                    policy[key] = ""
            if "agent_levels" in policy:
                policy["agent_levels"] = [item for item in policy["agent_levels"] if not matches(item["phone"])]
            data["policy"] = policy
    elif kind == "contact" and isinstance(metadata := data.get("metadata"), Mapping):
        data["metadata"] = _without_members(_without_routes(metadata, matches), matches)
    elif kind == "physical_phone":
        slots = {str(line["slot"]) for line in data.get("lines", ())
                 if _key(line.get("endpoint_id")) in identifiers}
        if slots:
            data["lines"] = [line for line in data["lines"] if str(line["slot"]) not in slots]
            if (data.get("quick_keys") or {}).get("line") in slots:
                data.pop("quick_keys")
        if "keys" in data:
            data["keys"] = [key for key in data["keys"] if str(key.get("line", "1")) not in slots
                and not (key.get("function") in {"line", "blf", "speed_dial"} and matches(key.get("target")))]
    elif kind == "trunk":
        for key in ("trunk_inbound_default_target", "inbound_default_target", UNASSIGNED):
            if matches(data.get(key)):
                data[key] = ""
        if EXACT in data:
            data[EXACT] = [item for item in data[EXACT] if not matches(item.get("destination"))]
        if _key(data.get("trunk_inbound_account")) in identifiers:
            # Losing a Digest principal cannot grant ingress via an IP address.
            data.update(trunk_inbound_account="", trunk_enabled=False)
    return data


def retire_account_references(hass, entry, removed):
    """Remove exact saved account and dial references before refreshing their owners."""
    if not removed:
        return
    identifiers = {_key(key) for key in removed}
    aliases = set().union(*map(_aliases, removed.values()))
    for row in entry.subentries.values():
        if row.subentry_type in {"phone", "contact", "group", "paging"}:
            aliases.difference_update(_aliases(row.data), {_key(row.data.get("number")), _key(row.data.get("id"))})
    aliases.update(identifiers)

    codes = FeatureCodes.from_data(entry.data)

    def matches(value):
        if not isinstance(value, str) or not value:
            return False
        mailbox = parse_mailbox_address(value, codes)
        return _key(mailbox[1] if mailbox else value) in aliases

    for row in tuple(entry.subentries.values()):
        data = _updated_record(row, matches, identifiers)
        if data != row.data:
            hass.config_entries.async_update_subentry(entry, row, data=data)

    data = dict(entry.data)
    if EXTERNAL_CALL_BLOCKED_ENDPOINTS in data:
        data[EXTERNAL_CALL_BLOCKED_ENDPOINTS] = [key for key in data[EXTERNAL_CALL_BLOCKED_ENDPOINTS]
                                                 if _key(key) not in identifiers]
    if "legacy_phone_references" in data:
        data["legacy_phone_references"] = {key: value for key, value in data["legacy_phone_references"].items()
                                            if _key(value) not in identifiers}
    if isinstance(parking := data.get("parking"), Mapping) and matches(parking.get("return_destination")):
        data["parking"] = {**parking, "return_destination": ""}
    if data != entry.data:
        hass.config_entries.async_update_entry(entry, data=data)
