# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Install the contacts websocket commands with the layers they borrow from."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from ...pbx.contacts.model import AccountLink
from ...pbx.plan.roster import parse_roster_json
from ..configuration.account_records import (
    account_identity, phone_endpoint_id, route_account_identity, sip_account_subentries, validate_account_person,
)
from ..configuration.contact_rules import bulk_namespace_conflicts
from ..configuration.contact_config import contact_subentries, contact_subentry_identity
from ..configuration.const import DOMAIN
from ..configuration.contact_destination_import import check_destination, prepare_destination
from ..configuration.destination_visibility import destination_owners
from ..configuration.mobile import mobile_route_usage
from ..configuration.store import manual_roster_entries
from ..contacts.websocket import ContactCommandPorts, async_register_contact_commands
from ..directory.directory_runtime import directory_uri
from ..services import phonebook_services


def _subentry_contacts(entry) -> list[tuple[str, dict[str, Any], str]]:
    rows = []
    for subentry in contact_subentries(entry):
        identity = contact_subentry_identity(subentry)
        rows.append((identity, {**subentry.data, "id": identity}, subentry.subentry_id))
    return rows


def _accounts(entry, *, usage=True) -> dict[str, dict[str, Any]]:
    """Only public identity labels and local associations. Never copy a phone's data."""
    store = entry.runtime_data.contacts
    result = {}
    for row in sip_account_subentries(entry):
        contact = store.contact_for_account(entry.entry_id, row.subentry_id)
        person, allowed = account_identity(entry, row)
        result[row.subentry_id] = {
            "entry_id": entry.entry_id, "subentry_id": row.subentry_id,
            "name": str(row.data.get("name") or row.title),
            "username": str(row.data.get("username") or ""),
            "extension": str(row.data.get("extension") or ""),
            "enabled": bool(row.data.get("enabled", True)),
            **({"person": person, "allow_presence": allowed} if person else {}),
            **({"usage": mobile_route_usage(entry, row.subentry_id)} if usage else {}),
            **({"contact_id": contact.id, "contact_name": contact.display_name()} if contact else {}),
        }
    return result


def _save_identity(hass, entry, row, person, allowed):
    validate_account_person(hass, person, current=row.data.get("person"))
    data = dict(row.data)
    if person:
        data["person"] = person
    else:
        data.pop("person", None)
    route_account_identity(entry, row, data, allow_presence=allowed)
    if data != row.data:
        hass.config_entries.async_update_subentry(entry, row, data=data)
    return bool(data.get("allow_presence"))


async def _start_account(hass, entry, contact, person, extension, allow_presence=None):
    """Stage a contact until HA accepts a new phone through its normal account editor."""
    from dataclasses import replace

    from homeassistant.config_entries import SOURCE_USER
    from homeassistant.helpers import entity_registry as er

    from ...pbx.contacts.legacy import roster_record_from_contact
    from ..configuration.config_validation import route_namespace_conflicts
    from ..configuration.phone_flow import PendingAccountContact

    store = entry.runtime_data.contacts
    revision = store.revision
    record = roster_record_from_contact(contact) if contact.has_route() else None
    store.check_manual(contact, person=person)

    def person_identity():
        # Reject replacement of the initially selected entity while the editor is open.
        if not person:
            return None
        if row := er.async_get(hass).async_get(person):
            return ("registry", row.id, row.unique_id)
        if state := hass.states.get(person):
            return ("state", state.attributes.get("id") or state.context.id)
        return None

    selected = person_identity()
    initial_links = {link.subentry_id: account_identity(entry, entry.subentries[link.subentry_id])
                     for link in contact.account_links if link.subentry_id in entry.subentries}
    if person and selected is None:
        raise ValueError("Select an existing Home Assistant person")

    def valid(username: str, account_extension: str) -> bool:
        if (getattr(getattr(entry, "runtime_data", None), "contacts", None) is not store
                or store.revision != revision or person_identity() != selected):
            return False
        if record:
            try:
                _check_namespace(hass, [record], {contact.id})
            except ValueError:
                return False
            if route_namespace_conflicts(
                candidate_routes=(contact.id, contact.name, contact.extension, record["number"]),
                existing=[{"username": username, "extension": account_extension}],
            ):
                return False
        current = _accounts(entry, usage=False)
        return all(link.subentry_id in current and
                   account_identity(entry, entry.subentries[link.subentry_id]) == initial_links.get(link.subentry_id)
                   for link in contact.account_links)

    def attach(subentry_id: str, selected_person: str) -> None:
        link = AccountLink(entry.entry_id, subentry_id)
        store.upsert_manual([replace(contact, account_links=(*contact.account_links, link))], person=selected_person,
                            allow_presence=allow_presence if selected_person == person else False)

    draft = PendingAccountContact(contact.name, extension, valid, attach, email=contact.email, person=person or "")
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "phone"), context={"source": SOURCE_USER}, data={"contact_draft": draft},
    )
    if result["type"] != "form":
        raise ValueError("The account editor could not be opened.")
    return result["flow_id"]


def _check_namespace(hass: HomeAssistant, records: list[dict[str, Any]], replacing: set[str]) -> None:
    """The service layer's namespace rule, against every contact the records do not replace."""
    wanted = parse_roster_json(records)
    others = [item for item in manual_roster_entries(hass) if item.id not in replacing]
    phonebook_services._validate_contact_namespace(hass, wanted, existing_manual=others)


def _bulk_check_namespace(
    hass: HomeAssistant, records: list[dict[str, Any]], replacing: set[str]
) -> list[tuple[int, str, str]]:
    """``(index, field, owner)`` for each record that shadows a route, in one linear pass."""
    try:
        parsed: list[tuple[int, Any]] = list(enumerate(parse_roster_json(records)))
        unreadable: list[int] = []
    except ValueError:
        parsed, unreadable = [], []
        for index, record in enumerate(records):
            try:
                parsed.append((index, parse_roster_json([record])[0]))
            except ValueError:
                unreadable.append(index)
    others = [item for item in manual_roster_entries(hass) if item.id not in replacing]
    found = bulk_namespace_conflicts(
        [entry for _index, entry in parsed],
        existing=phonebook_services._runtime_route_mappings(hass),
        existing_manual=others,
    )
    conflicts = [(parsed[i][0], field, owner) for i, field, owner in found]
    conflicts.extend((index, "id", "") for index in unreadable)
    return sorted(conflicts)


def _prepare_group_release(hass: HomeAssistant, entry, removed_ids: list[str], remaining: list[dict[str, Any]]):
    """The services' rule: a removed contact leaves every conference group it was in."""
    from ..configuration.group_config import prepare_contact_group_commands

    return prepare_contact_group_commands(
        hass, entry, [("conference", contact_id, ()) for contact_id in removed_ids], contacts=remaining)


def async_register_contact_websocket(hass: HomeAssistant) -> None:
    from ..configuration.ringtones import ringtone_options
    from ..configuration.quick_contacts import assign_quick, save_quick
    from .contact_mailbox import async_mailbox_options, async_remove_recipient, async_set_voicemail
    async_register_contact_commands(
        hass,
        ContactCommandPorts(domain=DOMAIN, subentry_contacts=_subentry_contacts, check_namespace=_check_namespace,
            bulk_check_namespace=_bulk_check_namespace, prepare_group_release=_prepare_group_release,
            directory_uri=directory_uri, directory_owners=destination_owners,
            check_destination=check_destination, prepare_destination=prepare_destination,
            account_key=phone_endpoint_id, save_identity=_save_identity, validate_person=validate_account_person,
            accounts=_accounts, assign_quick=assign_quick, save_quick=save_quick, start_account=_start_account, ringtones=ringtone_options,
            mailbox_options=async_mailbox_options, set_voicemail=async_set_voicemail,
            remove_recipient=async_remove_recipient,
        ),
    )
