"""Use the current contact link and exact selected cell number for an account."""
from __future__ import annotations

from collections import Counter

from ...pbx.contacts.numbers import dialable, normalize_number
from .account_records import phone_subentry_by_endpoint_id


def _numbers(entry, runtime, subentry_id):
    store = getattr(runtime, "contacts", None)
    if not subentry_id or store is None or entry is None:
        return {}
    owner = store.contact_for_account(entry.entry_id, subentry_id)
    if owner is None:
        return {}
    region = store.settings().home_region
    result = {}
    for row in owner.mobile_numbers():
        # A cell can only dial a literal public number. Never parse an alias,
        # feature code, SIP address or arbitrary text as an external route.
        if (row.number_id and all(c in "0123456789+().- " for c in row.raw)
                and "+" not in row.raw.strip().removeprefix("+")
                and normalize_number(row.raw, region)):
            result[row.number_id] = dialable(row.raw)
    return result


def mobile_route_choices(entry, runtime, subentry_id, label="Mobile"):
    """Only for account administrators. Never put these labels in the public roster."""
    return {"mobile:" + key: f"{label} ({value})"
            for key, value in _numbers(entry, runtime, subentry_id).items()}


def mobile_route_usage(entry, subentry_id):
    """Count even orphaned selections so a stale rule remains repairable."""
    from .phone_config import persisted_phone_policy

    record = entry.subentries.get(subentry_id)
    if record is None or record.subentry_type != "phone":
        return {}
    return dict(Counter(d.target for _, d in persisted_phone_policy(record.data).destinations()
                        if d is not None and d.kind == "mobile"))


def selected_mobile(entry, runtime, endpoint_id, number_id):
    """A missing or unlinked number can never fall through to a different cell."""
    record = phone_subentry_by_endpoint_id(entry, endpoint_id) if entry is not None else None
    if record is None:
        return ""
    return _numbers(entry, runtime, record.subentry_id).get(number_id, "")
