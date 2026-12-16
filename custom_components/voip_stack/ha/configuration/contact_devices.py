# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Manage the HA devices and event entity identities owned by native automation contacts."""

from __future__ import annotations

from .device_identifiers import device_identifier_values
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from ...pbx.plan.directory import DirectoryService
from ...pbx.plan.roster import RosterEntry, parse_roster_json
from .const import DOMAIN
from .contact_config import contact_dicts, contact_subentries, contact_subentry_identity


AUTOMATION_CONTACT_MODEL = "Automation contact"
_IDENTIFIER_PREFIX = "automation_contact:"
_EVENT_SUFFIX = ":call_event"


def automation_contact_records(entry) -> dict[str, RosterEntry]:
    """Read the canonical contact owner, including disabled records for identity."""
    return {contact.id: contact for contact in parse_roster_json(contact_dicts(entry))
            if contact.service is not None and contact.service.kind is DirectoryService.AUTOMATION}


def automation_contact_device_identifier(entry_id: str, contact_id: str) -> str:
    return f"{_IDENTIFIER_PREFIX}{entry_id}:{contact_id}"


def automation_contact_event_unique_id(entry_id: str, contact_id: str) -> str:
    return automation_contact_device_identifier(entry_id, contact_id) + _EVENT_SUFFIX


def automation_contact_subentry_id(entry, contact_id: str) -> str | None:
    return next((item.subentry_id for item in entry.subentries.values()
                 if item.subentry_type == "contact" and contact_subentry_identity(item) == contact_id), None)


@callback
def async_sync_automation_contact_devices(hass, entry) -> None:
    """Reconcile only this entry's real contact devices and event registrations."""
    contacts = automation_contact_records(entry)
    subentries = {contact_subentry_identity(item): item.subentry_id for item in contact_subentries(entry)}
    devices, entities = dr.async_get(hass), er.async_get(hass)
    prefix = f"{_IDENTIFIER_PREFIX}{entry.entry_id}:"
    wanted = {automation_contact_device_identifier(entry.entry_id, identity) for identity in contacts}
    for contact in contacts.values():
        devices.async_get_or_create(config_entry_id=entry.entry_id,
            config_subentry_id=subentries.get(contact.id),
            identifiers={(DOMAIN, automation_contact_device_identifier(entry.entry_id, contact.id))},
            name=contact.display_name, manufacturer="VoIP Stack", model=AUTOMATION_CONTACT_MODEL,
            entry_type=dr.DeviceEntryType.SERVICE)
    for entity in tuple(er.async_entries_for_config_entry(entities, entry.entry_id)):
        if (entity.platform == DOMAIN and entity.unique_id.startswith(prefix)
                and entity.unique_id.endswith(_EVENT_SUFFIX)
                and entity.unique_id.removesuffix(_EVENT_SUFFIX) not in wanted):
            entities.async_remove(entity.entity_id)
    for device in tuple(devices.devices):
        owned = {value for value in device_identifier_values(device, DOMAIN) if value.startswith(prefix)}
        if not owned or owned.intersection(wanted):
            continue
        if entry.entry_id not in device.config_entries and device.config_entries:
            continue
        for entity in tuple(er.async_entries_for_device(entities, device.id, include_disabled_entities=True)):
            if (entity.platform == DOMAIN and entity.config_entry_id == entry.entry_id
                    and entity.unique_id.startswith(prefix)):
                entities.async_remove(entity.entity_id)
        if device.config_entries - {entry.entry_id}:
            devices.async_update_device(device.id, remove_config_entry_id=entry.entry_id)
        else:
            devices.async_remove_device(device.id)


def _contact_for_identifier(hass, identifier: str, entry_id: str | None):
    if not identifier.startswith(_IDENTIFIER_PREFIX):
        return None
    owner, separator, identity = identifier[len(_IDENTIFIER_PREFIX):].partition(":")
    if not separator or not identity or (entry_id is not None and owner != entry_id):
        return None
    entry = hass.config_entries.async_get_entry(owner)
    if entry is None or entry.domain != DOMAIN:
        return None
    try:
        contact = automation_contact_records(entry).get(identity)
    except ValueError:
        return None
    return contact.id if contact is not None and contact.enabled else None


def automation_contact_id_for_device(hass, device_id: str, entry_id: str | None = None) -> str | None:
    """Resolve a native device to its enabled contact, never to a SIP endpoint."""
    device = dr.async_get(hass).async_get(device_id)
    if device is None or (entry_id is not None and entry_id not in device.config_entries):
        return None
    candidates = set()
    for identifier in device_identifier_values(device, DOMAIN):
        if not identifier.startswith(_IDENTIFIER_PREFIX):
            continue
        owner = identifier[len(_IDENTIFIER_PREFIX):].partition(":")[0]
        if owner not in device.config_entries:
            continue
        identity = _contact_for_identifier(hass, identifier, entry_id)
        if identity is not None:
            candidates.add((owner, identity))
    return next(iter(candidates))[1] if len(candidates) == 1 else None


def automation_contact_id_for_entity(hass, entity_id: str, entry_id: str | None = None) -> str | None:
    """Resolve the integration's event entity through its native device identity."""
    entity = er.async_get(hass).async_get(entity_id)
    if (entity is None or entity.platform != DOMAIN or entity.domain != "event"
            or entity.device_id is None or not entity.unique_id.endswith(_EVENT_SUFFIX)):
        return None
    owner = entity.config_entry_id
    if owner is None or (entry_id is not None and owner != entry_id):
        return None
    identity = automation_contact_id_for_device(hass, entity.device_id, owner)
    if identity is None:
        return None
    expected = automation_contact_event_unique_id(owner, identity)
    return identity if entity.unique_id == expected else None
