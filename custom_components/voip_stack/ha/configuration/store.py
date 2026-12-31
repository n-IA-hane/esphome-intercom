# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Config-entry backed storage helpers for VoIP Stack."""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError

from .entry import config_entry
from ..runtime.entry import sip_registrar

_LOGGER = logging.getLogger(__name__)


def sip_account_dicts(hass: HomeAssistant) -> list[dict]:
    entry = config_entry(hass)
    if entry is None:
        return []
    from .phone_config import sip_account_dicts_from_subentries

    return sip_account_dicts_from_subentries(entry)


def sip_accounts(hass: HomeAssistant):
    from ...drivers.sip.sip_registrar import account_from_mapping

    accounts = []
    for raw in sip_account_dicts(hass):
        try:
            accounts.append(account_from_mapping(raw))
        except ValueError as err:
            _LOGGER.warning("Ignoring invalid SIP account in config entry: %s", err)
    return accounts


def _contact_store(entry):
    """The entry's contact store, or None before setup has attached one."""
    return getattr(getattr(entry, "runtime_data", None), "contacts", None)


def manual_contact_dicts(entry) -> list[dict]:
    """Subentry contacts plus the manual contacts held in the contact store."""
    from ...pbx.contacts.legacy import roster_record_from_contact
    from ...pbx.contacts.model import MANUAL_SOURCE
    from .contact_config import contact_dicts

    rows = contact_dicts(entry)
    store = _contact_store(entry)
    if store is not None:
        from ..contacts.runtime import current_book, with_contact_photo

        book = current_book(entry)
        rows.extend(
            roster_record_from_contact(
                with_contact_photo(store, contact), shared=True if book is None else book.is_shared(contact)
            )
            for contact in store.contacts(MANUAL_SOURCE) if contact.has_route()
        )
    return rows


def phonebook_contact_dicts(hass: HomeAssistant) -> list[dict]:
    entry = config_entry(hass)
    if entry is None:
        return []
    return manual_contact_dicts(entry)


def _manual_rows(hass):
    from dataclasses import replace
    from ...pbx.plan.roster import parse_roster_json
    from .account_records import person_account

    entry = config_entry(hass)
    store = _contact_store(entry)
    rows = parse_roster_json(phonebook_contact_dicts(hass))
    if not store:
        return rows
    return [replace(row, name_is_label=person_account(entry, contact)[1], choose_number=contact.needs_number_choice())
            if row.metadata.get("contact_source") == "manual" and (contact := store.manual_contact(row.id)) else row
            for row in rows]


def manual_roster_entries_strict(hass: HomeAssistant):
    """The current manual contacts; raises ValueError/TypeError when any is invalid."""
    store = _contact_store(config_entry(hass))
    if store is not None and not store.manual_readable:
        raise ValueError("Unreadable manual contacts")
    return _manual_rows(hass)


def manual_roster_entries(hass: HomeAssistant):
    from ...pbx.plan.roster import RosterError

    try:
        return _manual_rows(hass)
    except (RosterError, ValueError, TypeError) as err:
        _LOGGER.warning("Ignoring invalid manual phonebook contacts in config entry: %s", err)
        return []


def store_manual_roster_entries(hass: HomeAssistant, entries, *, preserve_profiles: bool = False,
                                removed_name: str = "") -> None:
    from ...pbx.plan.roster import dump_roster_json, parse_roster_json

    entry = config_entry(hass)
    if entry is None:
        raise ConfigEntryError("VoIP Stack config entry is required for phonebook contacts")
    contacts = parse_roster_json(dump_roster_json(list(entries)))
    payload = [
        {
            "id": item.id,
            "name": item.name,
            "address": item.address,
            "sip_uri": item.sip_uri,
            "extension": item.extension,
            "number": item.number,
            "port": item.port,
            "ha_bridge": item.ha_bridge,
            "enabled": item.enabled,
            "metadata": item.metadata,
        }
        for item in contacts
    ]
    from .contact_writer import replace_contacts

    store = _contact_store(entry)
    if store is None:
        # No contact store before setup: every contact stays a subentry.
        replace_contacts(hass, entry, payload)
        return
    from ...pbx.contacts.legacy import contact_from_roster_record, is_address_book_record
    from ...pbx.contacts.model import MANUAL_SOURCE

    region = store.settings().home_region
    previous = {contact.id: contact for contact in store.contacts(MANUAL_SOURCE)}
    # Native Add contact and roster services keep creating native subentries.
    # Only an existing panel contact can round-trip through the panel store.
    if len({row["id"] for row in payload}) != len(payload):
        raise ValueError("Contact IDs must be unique")
    book = [row for row in payload if row["id"] in previous and is_address_book_record(row)]
    converted = [
        contact_from_roster_record(row, region=region, previous=previous.get(row["id"]))
        for row in book
    ]
    # Add/remove rewrite a list which does not contain private-only profiles.
    # Explicit set/clear operations still replace the complete manual list.
    if preserve_profiles:
        private = {key: c for key, c in previous.items() if not c.has_route()}
        if private.keys() & {row["id"] for row in payload}:
            raise ValueError("This contact is managed in Contacts")
        for contact in private.values():
            if removed_name and removed_name in {
                contact.id.casefold(), contact.name.casefold(), *(n.raw.casefold() for n in contact.numbers),
            }:
                continue
            converted.append(contact)
    panel_ids = {contact.id for contact in converted}
    replace_contacts(hass, entry, [row for row in payload if row["id"] not in panel_ids])
    if previous or not store.manual_readable:
        store.replace_manual(converted)


def update_sip_accounts(hass: HomeAssistant, accounts: list[dict]) -> None:
    entry = config_entry(hass)
    if entry is None:
        raise ConfigEntryError("VoIP Stack config entry is required for SIP accounts")
    from .phone_config import replace_sip_account_subentries

    replace_sip_account_subentries(hass, entry, accounts)
    registrar = sip_registrar(hass)
    if registrar is not None:
        registrar.update_accounts(sip_accounts(hass))
