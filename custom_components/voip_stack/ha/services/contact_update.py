# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Change parts of one saved contact, for actions and entities alike.

The Contacts panel sends a complete contact. Here only the given fields change
and the result passes the same checks before it is saved.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceEntry

from ...pbx.contacts.model import MANUAL_SOURCE, Contact
from ...pbx.contacts.numbers import dialable
from ...pbx.plan.feature_address import PersonRoute
from ..configuration.contact_rules import ContactRouteConflict
from ..configuration.device_identifiers import contact_device_key
from ..contacts.quick import card_key
from ..contacts.websocket import admitted_contact
from ..runtime.entry import runtime_data
from ..runtime.errors import service_error

NUMBER_TYPES = tuple(route for route in PersonRoute if route is not PersonRoute.EXTENSION)


def update_contact(hass, entry, runtime, contact: Contact, changes: Mapping[str, Any]) -> None:
    """Save the given fields or raise a translated error. Private numbers never change here."""
    require_manual(contact)
    raw = contact.to_dict()
    raw.update({field: changes[field] for field in ("name", "organization", "email") if field in changes})
    for route in NUMBER_TYPES:
        if route.value in changes:
            _set_number(contact, raw["numbers"], route, changes[route.value].strip())
    if wanted := changes.get("default_number"):
        _set_default(contact, raw["numbers"], wanted.strip())
    try:
        updated, _links, _accounts = admitted_contact(hass, entry, runtime, raw, contact)
        runtime.contacts.upsert_manual([updated])
    except ContactRouteConflict as err:
        raise service_error(str(err), "contact_route_conflict", **err.placeholders) from err
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err


def device_contact(hass: HomeAssistant, device: DeviceEntry) -> Contact | None:
    """The saved contact behind a phonebook device."""
    store = getattr(runtime_data(hass), "contacts", None)
    key = contact_device_key(device)
    return next((c for c in store.contacts() if card_key(c) == key), None) if store is not None and key else None


def require_manual(contact: Contact) -> None:
    if contact.source_id != MANUAL_SOURCE:
        raise service_error(f"{contact.display_name()} is synced from an address book",
                            "contact_read_only", contact=contact.display_name())


def _one(contact: Contact, rows: list[dict[str, Any]], wanted: str) -> dict[str, Any]:
    if len(rows) == 1:
        return rows[0]
    name = contact.display_name()
    if rows:
        raise service_error(f"{name} has several numbers of type {wanted}",
                            "contact_number_ambiguous", contact=name, number=wanted)
    raise service_error(f"{name} has no {wanted} number", "contact_number_missing", contact=name, number=wanted)


def _public(numbers: list[dict[str, Any]], route: PersonRoute) -> list[dict[str, Any]]:
    return [n for n in numbers if not n.get("private") and PersonRoute.of(n["label"]) is route]


def _set_number(contact: Contact, numbers: list[dict[str, Any]], route: PersonRoute, value: str) -> None:
    """Replace, add or remove the only public number of one type."""
    if not (rows := _public(numbers, route)):
        if value:
            numbers.append({"raw": value, "label": route.label, "private": False, "number_id": ""})
        return
    row = _one(contact, rows, route.value)
    if value:
        row["raw"] = value
    else:
        numbers.remove(row)


def _set_default(contact: Contact, numbers: list[dict[str, Any]], wanted: str) -> None:
    """Prefer one public number by type, or by its digits when two share a type."""
    public = [n for n in numbers if not n.get("private")]
    if wanted == PersonRoute.EXTENSION:
        if not contact.account_links:
            _one(contact, [], wanted)
        for row in public:
            row["preferred"] = False
        return
    rows = (_public(numbers, PersonRoute(wanted)) if wanted in PersonRoute
            else [n for n in public if dialable(n["raw"]) == dialable(wanted)])
    if len({dialable(n["raw"]) for n in rows}) == 1:
        rows = rows[:1]  # The same number saved under two types is one choice.
    chosen = _one(contact, rows, wanted)
    for row in numbers:
        row["preferred"] = row is chosen
