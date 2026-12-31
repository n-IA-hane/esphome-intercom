# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Split rule and conversions between roster records and manual contacts.

Plain "address-book" roster records move into the contact store. Records that
carry any endpoint, device-profile or membership data are SIP device contacts
or Automation contacts and keep their config subentry.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .model import MANUAL_SOURCE, Contact, ContactNumber
from .numbers import with_e164

ADDRESS_BOOK_FIELDS = frozenset(
    {"id", "name", "number", "extension", "sip_uri", "enabled", "type"}
)
_ADDRESS_BOOK_METADATA = frozenset(
    {"contact_source", "directory_shared", "quick_dial", "contact_numbers", "categories", "photo"}
)
# Top-level values that mean "not set" for a field outside the address book set.
_DEFAULTS: dict[str, Any] = {
    "address": "",
    "port": 0,
    "ha_bridge": False,
    "sip_profile": "auto",
    "dahua_audio": "auto",
}


def _is_empty(value: Any) -> bool:
    if value is None or value == "":
        return True
    return isinstance(value, (list, tuple, set, frozenset, dict)) and not value


def is_address_book_record(raw: Mapping[str, Any]) -> bool:
    """True when a roster record holds only plain address-book data."""
    if raw.get("type") not in (None, "", "contact"):
        return False
    for key, value in raw.items():
        if key in ADDRESS_BOOK_FIELDS or key == "metadata":
            continue
        if key in _DEFAULTS:
            if isinstance(value, str):
                value = value.strip().lower()
            if value == _DEFAULTS[key] or _is_empty(value):
                continue
            return False
        if not _is_empty(value):
            return False
    metadata = raw.get("metadata")
    if metadata is None or metadata == "":
        return True
    if not isinstance(metadata, Mapping):
        return False
    # An unset flag such as the service default ``conference_ring: False`` holds
    # no data, just like ``ha_bridge: False`` at the top level.
    return all(
        key in _ADDRESS_BOOK_METADATA or value is False or _is_empty(value)
        for key, value in metadata.items()
    )


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def contact_from_roster_record(
    raw: Mapping[str, Any],
    *,
    region: str,
    previous: Contact | None = None,
) -> Contact:
    """Build a manual contact from an address-book roster record.

    ``number`` becomes a single preferred number. A record that this module
    wrote earlier also carries its full number list and categories in
    ``metadata``, so a round trip keeps them. ``previous`` is the stored
    contact with the same id, if any; its organization, share override, photo
    and number labels survive an edit that touches only the roster fields.
    The roster's own ``metadata.photo`` is only published, never taken back.
    """
    name = _text(raw.get("name"))
    contact_id = _text(raw.get("id")) or name
    if not contact_id:
        raise ValueError("A contact needs an id or a name")
    raw_metadata = raw.get("metadata")
    metadata: Mapping[str, Any] = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    number = _text(raw.get("number"))
    listed = [
        _text(item)
        for item in (metadata.get("contact_numbers") or ())
        if _text(item)
    ]
    raws: list[str] = []
    if number:
        raws.append(number)
    raws.extend(item for item in listed if item not in raws)
    labels = {n.raw: n for n in previous.numbers} if previous is not None else {}
    # ``number`` is also filled when nobody chose a default. Only a different
    # number, or one named among several, is a choice.
    shown = previous.public_copy().preferred_number() if previous is not None else None
    unchanged = shown is not None and shown.raw == number
    chosen = "" if previous is None and len(raws) == 1 else number
    numbers = tuple(
        ContactNumber(
            raw=item,
            label=labels[item].label if item in labels else "other",
            preferred=labels[item].preferred if unchanged and item in labels else bool(chosen) and item == chosen,
        )
        for item in raws
    )
    sip_uri = _text(raw.get("sip_uri"))
    sip_uris: tuple[str, ...] = (sip_uri,) if sip_uri else ()
    if previous is not None and sip_uri and previous.sip_uris[:1] == (sip_uri,):
        sip_uris = previous.sip_uris
    categories = frozenset(_text(c) for c in (metadata.get("categories") or ()) if _text(c))
    contact = Contact(
        id=contact_id,
        source_id=MANUAL_SOURCE,
        name=name,
        organization=previous.organization if previous is not None else "",
        numbers=with_e164(numbers, region),
        sip_uris=sip_uris,
        extension=_text(raw.get("extension")),
        categories=categories,
        share_override=previous.share_override if previous is not None else "inherit",
        enabled=bool(raw.get("enabled", True)),
        photo=previous.photo if previous is not None else "",
    )
    return contact.retain_local_settings(previous) if previous is not None else contact


def roster_record_from_contact(contact: Contact, *, shared: bool = True) -> dict[str, Any]:
    """Project a manual contact into the roster record the directory consumes."""
    quick = contact.quick_dial and not contact.use_linked_quick_dial()
    contact = contact.public_copy()
    preferred = contact.preferred_number()
    metadata: dict[str, Any] = {
        "contact_source": MANUAL_SOURCE,
        "directory_shared": bool(shared),
        **({"quick_dial": False} if not quick else {}),
        "contact_numbers": [n.raw for n in contact.numbers],
        "categories": sorted(contact.categories),
    }
    if contact.photo:
        metadata["photo"] = contact.photo
    return {
        "id": contact.id,
        "name": contact.name,
        "extension": contact.extension,
        "number": preferred.raw if preferred is not None else "",
        "sip_uri": contact.sip_uris[0] if contact.sip_uris else "",
        "enabled": contact.enabled,
        "metadata": metadata,
    }
