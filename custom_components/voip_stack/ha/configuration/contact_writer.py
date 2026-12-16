# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Replace native contact records and reconcile their automation contact devices."""

from collections.abc import Mapping

from homeassistant.config_entries import ConfigSubentry

from ...pbx.plan.durations import configured_service_timeout
from .const import CONF_PHONEBOOK_CONTACTS
from .contact_config import CONTACT_SUBENTRY_TYPE, contact_subentries, contact_subentry_identity, materialize_contact_timeout


def replace_contacts(hass, entry, contacts: list[dict], *, automation_timeout=None) -> None:
    """Validate the entire replacement before the synchronous registry update."""
    from ...pbx.plan.roster import parse_roster_json

    if any(not isinstance(raw, Mapping) for raw in contacts):
        raise ValueError("Contact records must be mappings")
    if any(
        (raw.get("type") == "automation" or (raw.get("metadata") or {}).get("virtual_endpoint") == "automation")
        and "automation_timeout" not in (raw.get("metadata") or {})
        for raw in contacts
    ):
        if automation_timeout is None:
            automation_timeout = configured_service_timeout(entry.data, "automation_timeout")
        contacts = [materialize_contact_timeout(raw, automation_timeout) for raw in contacts]
    parsed = parse_roster_json(contacts)
    wanted = {item.id: {**raw, "id": item.id} for item, raw in zip(parsed, contacts, strict=True)}
    if len(wanted) != len(contacts):
        raise ValueError("Contact IDs must be unique")
    existing = {contact_subentry_identity(item): item for item in contact_subentries(entry)}
    for identity, data in wanted.items():
        title = str(data.get("name") or identity)
        if identity in existing:
            hass.config_entries.async_update_subentry(
                entry, existing[identity], data=data, title=title
            )
        else:
            hass.config_entries.async_add_subentry(
                entry,
                ConfigSubentry(
                    data=data,
                    subentry_type=CONTACT_SUBENTRY_TYPE,
                    title=title,
                    unique_id=f"contact:{identity}",
                ),
            )
    for identity in existing.keys() - wanted.keys():
        hass.config_entries.async_remove_subentry(entry, existing[identity].subentry_id)
    if CONF_PHONEBOOK_CONTACTS in entry.data:
        data = dict(entry.data)
        data.pop(CONF_PHONEBOOK_CONTACTS)
        hass.config_entries.async_update_entry(entry, data=data)

    from .contact_devices import async_sync_automation_contact_devices
    async_sync_automation_contact_devices(hass, entry)
