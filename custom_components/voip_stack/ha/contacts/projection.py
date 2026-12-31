# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Projections of synced contacts into the shapes clients consume."""

from __future__ import annotations

from dataclasses import replace
from functools import lru_cache
import hashlib
from itertools import chain
import json
from typing import Any

from ...core.sip import parse_sip_uri
from ...pbx.contacts.book import ContactBook, ldap_contact_uid
from ...pbx.contacts.model import MANUAL_SOURCE, Contact
from ...pbx.contacts.numbers import dialable
from ...pbx.plan.roster import RosterEntry, RosterError, parse_roster_json, roster_field_allowed


def valid_sip_uri(value: str) -> bool:
    """True for a parseable ``sip:``/``sips:`` URI.

    Remote SIP URIs come straight from vCard ``X-SIP``/``IMPP`` values, so an
    unparseable one is never published or dialed.
    """
    text = (value or "").strip()
    if not text or any(ord(ch) < 32 or ch.isspace() for ch in text) or len(text.encode()) > 512:
        return False
    try:
        parse_sip_uri(text)
    except ValueError:
        return False
    return True


def remote_dial_target(contact: Contact) -> tuple[str, str]:
    """``(number, sip_uri)`` clients dial for a remote contact.

    The preferred number wins. A contact with no dialable number falls back to
    its first SIP URI. ``("", "")`` means there is nothing to publish.
    """
    preferred = contact.preferred_number()
    number = dialable(preferred.raw) if preferred is not None else ""
    if number:
        return number, ""
    uri = next((u.strip() for u in contact.sip_uris if valid_sip_uri(u)), "")
    return "", uri


@lru_cache(maxsize=8192)
def publishable_target(contact: Contact) -> tuple[str, str] | None:
    """What a listed contact dials. Contacts never change in place, so the answer is kept."""
    name = contact.display_name()
    if not name or not roster_field_allowed("name", name):
        return None
    number, uri = remote_dial_target(contact)
    if not (number or uri) or not roster_field_allowed("number", number):
        return None
    return number, uri


def is_publishable(contact: Contact) -> bool:
    return publishable_target(contact) is not None


def number_labels(contact: Contact) -> dict[str, str]:
    """Labels only for dialable public numbers, with the first duplicate winning."""
    choices = {"cell", "home", "work", "fax", "other"}
    return {value: n.label if n.label in choices else "other" for n in reversed(contact.numbers)
            if not n.private and (value := dialable(n.raw))}


def remote_numbers(contact: Contact) -> tuple[str, ...]:
    """Dialable numbers, the preferred one first, without duplicates."""
    preferred = contact.preferred_number()
    ordered = ([preferred] if preferred is not None else []) + [
        n for n in contact.numbers if n is not preferred
    ]
    return tuple(dict.fromkeys(d for d in (dialable(n.raw) for n in ordered) if d))


def listed_row(row, book: ContactBook | None):
    """Apply the same public alternatives to manual roster rows as to file contacts.

    The PBX keeps its original routes. Only the sensor, card and LDAP views
    drop TEL fields that already belong to an explicitly linked SIP line.
    """
    if book is None or row.metadata.get("contact_source") != MANUAL_SOURCE:
        return row
    contact = book.linked_listing(row.id)
    if contact is None:
        return row
    if not contact.has_directory_target():
        return None
    metadata = {**row.metadata, "contact_numbers": [n.raw for n in contact.numbers],
                "number_labels": number_labels(contact), "quick_dial": contact.quick_dial}
    preferred = contact.preferred_number()
    return replace(row, metadata=metadata, number=preferred.raw if preferred else "")


def remote_roster_entry(contact: Contact, target=None) -> dict[str, Any]:
    """A roster-shaped dict that clients dial by number, or by SIP URI without one.

    It has no ``extension`` or ``address``, so a card's dial target falls
    through to ``number`` (or ``sip_uri`` for a contact without a number). The
    row is a presentation record only and is never installed in the routing
    directory.
    """
    number, sip_uri = target or remote_dial_target(contact)
    return {
        "id": ldap_contact_uid(contact),
        "name": contact.display_name(),
        "number": number,
        "sip_uri": sip_uri,
        "enabled": True,
        "metadata": {
            "endpoint_kind": "contact",
            "contact_source": contact.source_id,
            **({"number_labels": labels} if (labels := number_labels(contact)) else {}),
            **({"contact_numbers": list(remote_numbers(contact))} if len(contact.numbers) > 1 else {}),
            **({"categories": sorted(contact.categories)} if contact.categories else {}),
            **({"quick_dial": False} if not contact.quick_dial else {}),
        },
    }


@lru_cache(maxsize=8192)
def remote_row(contact: Contact) -> RosterEntry | None:
    """The published row of a synced contact, or None when it cannot be listed."""
    if not (target := publishable_target(contact)):
        return None
    try:
        return parse_roster_json([remote_roster_entry(contact, target)])[0]
    except RosterError:
        return None


def quick_destination(row) -> str:
    """An extension without a SIP binding cannot forward a call to a public number."""
    if (row.metadata.get("contact_source") == "manual" and row.number
            and not row.sip_address.request_uri()):
        return row.number
    return row.extension or row.number or row.sip_uri or row.name


def pinned_file_numbers(directory):
    """Offer pinned numbers as literals. No contact name becomes a dial plan alias."""
    from ...pbx.plan.router import looks_public_number

    book = getattr(directory, "contact_book", None)
    if book is None:
        return
    for contact in book.shared():
        if not (contact.directory_only and contact.quick_dial and is_publishable(contact)):
            continue
        number, _ = remote_dial_target(contact)
        if looks_public_number(number) and directory.resolve(number) is None:
            yield number, contact.display_name()


def public_number_choices(contact: Contact):
    """The visible numbers, labels and explicit preference for phone and voice choices."""
    labels = number_labels(contact)
    preferred = {dialable(n.raw) for n in contact.numbers if n.preferred and not n.private}
    return [(number, labels[number], preferred == {number})
            for number in remote_numbers(contact) if number in labels]


def shared_set_signature(book: ContactBook | None, esp_reserve: int, viewer: str = "", *,
                         selected=None, shared=None) -> str:
    """Hash only the fields delivered to an ESP. Order has its own account revision."""
    if selected is not None:
        from .quick import card_key, destination_key, recipients

        cards = {key.rsplit(".", 1)[0] if key.count(".") == 2 else key for key in selected if key.startswith("c")}
        rows = []
        for owner, contact in book.listed_contacts(viewer) if book and selected else ():
            # A SIP BLF can carry a card's alternatives without a starred TEL.
            # Only the public, audience-checked projection supplies number data.
            for link in owner.account_links:
                key = destination_key(link.subentry_id)
                if link.subentry_id != viewer and key in selected and contact.numbers:
                    rows.append([key, public_number_choices(contact)])
            if cards and card_key(owner) in cards:
                choices = public_number_choices(contact)
                rows.extend([item["key"], item["name"], item["number"], item["sip_uri"], item["extension"],
                             contact.photo, sorted(contact.categories), choices]
                            for item in recipients(owner, contact) if item["key"] in selected)
        rows.sort()
    else:
        # An automatic line can reuse the public digest and add just its private rows.
        contacts = chain(() if shared else book.shared(), book.personal(viewer)) if book else ()
        rows = [[c.source_id, c.id, c.display_name(), *remote_dial_target(c), public_number_choices(c),
                 c.photo, sorted(c.categories), c.quick_dial] for c in contacts]
    payload = json.dumps([int(esp_reserve), shared, rows], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()
