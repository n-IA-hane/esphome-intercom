# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Install the contacts websocket commands with the layers they borrow from."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant

from ...pbx.plan.roster import parse_roster_json
from ..configuration.contact_rules import bulk_namespace_conflicts
from ..configuration.contact_config import contact_subentries, contact_subentry_identity
from ..configuration.const import DOMAIN
from ..configuration.store import manual_roster_entries
from ..contacts.websocket import ContactCommandPorts, async_register_contact_commands
from ..services import phonebook_services


def _subentry_contacts(entry) -> list[tuple[str, dict[str, Any], str]]:
    rows = []
    for subentry in contact_subentries(entry):
        identity = contact_subentry_identity(subentry)
        rows.append((identity, {**subentry.data, "id": identity}, subentry.subentry_id))
    return rows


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
    async_register_contact_commands(
        hass,
        ContactCommandPorts(domain=DOMAIN, subentry_contacts=_subentry_contacts, check_namespace=_check_namespace,
            bulk_check_namespace=_bulk_check_namespace, prepare_group_release=_prepare_group_release,
        ),
    )
