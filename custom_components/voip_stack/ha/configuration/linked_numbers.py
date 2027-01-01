"""Use the current contact link and the exact selected number for an account."""
from __future__ import annotations

from collections import Counter
from typing import NamedTuple

from ...pbx.contacts.model import dialable
from ...pbx.contacts.numbers import normalize_number
from ...pbx.plan.feature_address import PersonRoute
from .account_records import phone_subentry_by_endpoint_id


class LinkedNumber(NamedTuple):
    number_id: str
    number: str
    kind: str
    raw: str
    private: bool
    owner: str


def linked_numbers(entry, runtime, subentry_id):
    """Every number of the account's own contact that an outside line can dial."""
    store = getattr(runtime, "contacts", None)
    if not subentry_id or store is None or entry is None:
        return {}
    owner = store.contact_for_account(entry.entry_id, subentry_id)
    if owner is None or not owner.enabled:
        return {}
    region = store.settings().home_region
    result = {}
    for row in owner.numbers:
        # Only a literal public number is an outside route. Never parse an alias,
        # feature code, SIP address or arbitrary text.
        if (row.number_id and all(c in "0123456789+().- " for c in row.raw)
                and "+" not in row.raw.strip().removeprefix("+")
                and normalize_number(row.raw, region)):
            # The public type is safe in call results and history. It never carries the digits.
            result[row.number_id] = LinkedNumber(
                row.number_id, dialable(row.raw), PersonRoute.of(row.label).value, row.raw.strip(), row.private,
                owner.display_name())
    return result


def linked_number_usage(entry, subentry_id):
    """Count even orphaned selections so a stale rule remains repairable."""
    from .phone_config import persisted_phone_policy

    record = entry.subentries.get(subentry_id)
    if record is None or record.subentry_type != "phone":
        return {}
    return dict(Counter(d.target for _, d in persisted_phone_policy(record.data).destinations()
                        if d is not None and d.kind == "mobile"))


def selected_number(entry, runtime, endpoint_id, number_id):
    """A missing or unlinked number can never fall through to a different one."""
    record = phone_subentry_by_endpoint_id(entry, endpoint_id) if entry is not None else None
    if record is None:
        return None
    return linked_numbers(entry, runtime, record.subentry_id).get(number_id)
