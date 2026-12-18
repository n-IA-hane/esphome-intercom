# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Projections of synced contacts into the shapes clients consume."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from ...core.sip import parse_sip_uri
from ...pbx.contacts.book import ContactBook, ldap_contact_uid
from ...pbx.contacts.model import Contact
from ...pbx.contacts.numbers import dialable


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


def is_publishable(contact: Contact) -> bool:
    return bool(contact.display_name()) and remote_dial_target(contact) != ("", "")


def remote_numbers(contact: Contact) -> tuple[str, ...]:
    """Dialable numbers, the preferred one first, without duplicates."""
    preferred = contact.preferred_number()
    ordered = ([preferred] if preferred is not None else []) + [
        n for n in contact.numbers if n is not preferred
    ]
    return tuple(dict.fromkeys(d for d in (dialable(n.raw) for n in ordered) if d))


def remote_roster_entry(contact: Contact) -> dict[str, Any]:
    """A roster-shaped dict that clients dial by number, or by SIP URI without one.

    It has no ``extension`` or ``address``, so a card's dial target falls
    through to ``number`` (or ``sip_uri`` for a contact without a number). The
    row is a presentation record only and is never installed in the routing
    directory.
    """
    number, sip_uri = remote_dial_target(contact)
    return {
        "id": ldap_contact_uid(contact),
        "name": contact.display_name(),
        "number": number,
        "sip_uri": sip_uri,
        "enabled": True,
        "metadata": {
            "endpoint_kind": "contact",
            "contact_source": contact.source_id,
        },
    }


def shared_set_signature(book: ContactBook | None, esp_reserve: int) -> str:
    """Stable digest of the contact set a managed ESP can see.

    It covers the shared contacts (identity, name, what is dialed, photo,
    categories) and the ESP reserve, so a delivery is repeated only when the
    visible set changes. It is deliberately not the book's rebuild counter: a
    no-op sync must not count.
    """
    rows = [] if book is None else [
        [c.source_id, c.id, c.display_name(), *remote_dial_target(c), list(remote_numbers(c)),
         c.photo, sorted(c.categories)]
        for c in book.shared()
    ]
    payload = json.dumps([int(esp_reserve), rows], separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(payload.encode()).hexdigest()
