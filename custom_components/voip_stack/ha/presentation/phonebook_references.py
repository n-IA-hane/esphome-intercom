"""Keep a phonebook row from revealing another destination's private aliases."""

from collections.abc import Mapping
from dataclasses import replace

from ...core.sip import SipError, parse_sip_uri
from ...pbx.account.identity import normalize_roster_key
from ...pbx.plan.feature_address import FeatureCodes
from ...pbx.plan.mailbox_address import parse_mailbox_address


def _reference_keys(rows, book, viewer):
    hidden = set()

    def add(*values):
        for value in values:
            if value and isinstance(value, str):
                hidden.add(normalize_roster_key(value))

    for row in rows:
        if row.visible_to:
            if viewer in row.visible_to:
                continue
        elif row.metadata.get("directory_shared", True):
            continue
        add(row.id, row.name, row.extension, row.number, row.sip_uri, row.reference.endpoint_id,
            row.group.identity if row.group else "", row.service.identity if row.service else "")
    if book is not None:
        for contact in book.all():
            visible = book.is_shared(contact) or (contact.share_override == "share" and viewer in contact.visible_to)
            if not visible:
                add(contact.id, contact.display_name(), contact.extension, *contact.sip_uris)
            for number in contact.numbers:
                if not visible or number.private:
                    add(number.raw, number.e164)
    hidden.discard("")
    return hidden


def visible_references(published, rows, book, viewer="", *, codes=FeatureCodes()):
    """Detach group members and routing metadata only at the publication boundary."""
    # Resolve links only against rows actually being delivered to this audience.
    from ...pbx.contacts.model import MANUAL_SOURCE
    from ..contacts.projection import listed_row

    published = [item for row in published if (item := listed_row(row, book)) is not None]
    listed = {row.id for row in published if row.enabled and row.metadata.get("contact_source") in (MANUAL_SOURCE, "imported")}
    first_line = {}

    def link(row):
        contact = row.linked_contact_id
        if not row.enabled or not contact:
            return row
        identity = book.linked_row_id(contact, viewer) if book else contact
        if identity in listed:
            return replace(row, metadata={**row.metadata, "linked_contact_id": identity})
        if book and row.addressing.managed_account and book.group_lines(contact, viewer):
            # Use a public SIP row as the heading. No contact identifier,
            # private number or contact label is needed on the wire.
            anchor = first_line.setdefault(contact, row.id)
            if anchor != row.id:
                return replace(row, metadata={**row.metadata, "linked_account_id": anchor})
        return row

    published = [link(row) for row in published]
    hidden = _reference_keys(rows, book, viewer)
    if not hidden:
        return published

    def restricted(value):
        if not isinstance(value, str) or not value:
            return False
        if normalize_roster_key(value) in hidden:
            return True
        if mailbox := parse_mailbox_address(value, codes):
            return normalize_roster_key(mailbox[1]) in hidden
        if value.casefold().startswith(("sip:", "sips:")):
            try:
                return normalize_roster_key(parse_sip_uri(value).user) in hidden
            except SipError:
                return False
        return False

    def filtered(data):
        result = dict(data)
        for key in ("members", "ring_members", "ring_group", "conference_group", "queues"):
            values = data.get(key)
            if isinstance(values, str) and any(map(restricted, values.split(","))):
                result[key] = ", ".join(v.strip() for v in values.split(",") if not restricted(v))
            elif isinstance(values, (tuple, list)) and any(map(restricted, values)):
                result[key] = [v for v in values if not restricted(v)]
        for key in ("fallback_destination", "offline_forward_target"):
            if restricted(data.get(key)):
                result.pop(key)
        if isinstance(policy := data.get("call_policy"), Mapping):
            result["call_policy"] = {slot: rule for slot, rule in policy.items()
                                     if not (isinstance(rule, Mapping) and restricted(rule.get("target")))}
        if isinstance(tiers := data.get("member_tiers"), Mapping):
            result["member_tiers"] = {key: value for key, value in tiers.items() if not restricted(key)}
        elif isinstance(tiers, (tuple, list)):
            result["member_tiers"] = [pair for pair in tiers if isinstance(pair, (list, tuple))
                                      and len(pair) == 2 and not restricted(pair[0])]
        if isinstance(policy := data.get("ring_policy"), Mapping):
            result["ring_policy"] = filtered(policy)
        return result

    result = []
    for row in published:
        data = filtered(row.metadata)
        # Reconstruct the group's typed view from the redacted member list.
        # Passing the old group would restore those members in __post_init__.
        result.append(row if data == row.metadata else replace(row, metadata=data, group=None))
    return result
