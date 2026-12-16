# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Preflight native device and entity keys before committing an account identity migration."""

from __future__ import annotations

from ...core.legacy_identifiers import (
    LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID,
)

from .device_identifiers import device_identifier_values
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from homeassistant.helpers import device_registry as dr, entity_registry as er

from .account_records import PhoneIdentityConflict
from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry


LEGACY_DEFAULT_STATE_ID = LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID


def planned_account_devices(
    devices: dr.DeviceRegistry, entry: ConfigEntry, mapping: Mapping[str, str],
) -> list[tuple[str, set[tuple[str, str]]]]:
    """Check current and proposed ownership of each HA device identifier."""
    device_updates = []
    future_device_owners: dict[tuple[str, str], dr.DeviceEntry] = {}
    for device in dr.async_entries_for_config_entry(devices, entry.entry_id):
        replacements = {
            (DOMAIN, value): (DOMAIN, 'phone_endpoint:' + mapping[old])
            for value in device_identifier_values(device, DOMAIN)
            if value.startswith('phone_endpoint:') and (old := value.removeprefix('phone_endpoint:')) in mapping
        }
        identifiers = {replacements.get(key, key) for key in device.identifiers}
        for identifier in identifiers:
            if len(identifier) != 2:
                continue
            previous = future_device_owners.setdefault(identifier, device)
            if previous.id != device.id:
                raise PhoneIdentityConflict(f'{device.name or entry.title} ({device.id})', identifier[1],
                    previous.id, subentry_id=device.config_subentry_id or '')
            existing = devices.async_get_device_by_identifier(identifier, entry.entry_id)
            if existing is not None and existing.id != device.id:
                raise PhoneIdentityConflict(device.name or entry.title, identifier[1], device.id)
        if identifiers != device.identifiers:
            device_updates.append((device.id, identifiers))
    return device_updates


def planned_account_entities(
    devices: dr.DeviceRegistry, entities: er.EntityRegistry, entry: ConfigEntry,
    native_entities: Sequence[er.RegistryEntry], mapping: Mapping[str, str],
    by_subentry: Mapping[str, tuple[str, str]],
) -> list[tuple[str, str]]:
    """Check the final key of every entity, including unchanged HA entries."""
    entity_updates = []
    for entity in native_entities:
        if entity.unique_id.startswith('queue_agent:'):
            device = devices.async_get(entity.device_id) if entity.device_id else None
            queue_ids = {value.removeprefix('group:') for value in device_identifier_values(device, DOMAIN)
                         if value.startswith('group:')} if device is not None else set()
            row = entry.subentries.get(entity.config_subentry_id) if entity.config_subentry_id is not None else None
            if row is not None and row.subentry_type == 'group':
                queue_ids.add(str(row.data.get('group_id') or row.subentry_id))
            for queue_id in queue_ids:
                prefix = f'queue_agent:{queue_id}:'
                if not entity.unique_id.startswith(prefix):
                    continue
                old = entity.unique_id[len(prefix):]
                unique_id = prefix + mapping.get(old, old)
                existing = entities.async_get_entity_id(entity.domain, entity.platform, unique_id)
                if existing is not None and existing != entity.entity_id:
                    raise PhoneIdentityConflict(entity.entity_id, unique_id, entity.unique_id)
                if unique_id != entity.unique_id:
                    entity_updates.append((entity.entity_id, unique_id))
                break
            continue
        if entity.unique_id == LEGACY_DEFAULT_STATE_ID:
            unique_id = 'phone_endpoint_' + mapping['default'] + '_call_state'
            existing = entities.async_get_entity_id(entity.domain, entity.platform, unique_id)
            if existing is not None and existing != entity.entity_id:
                raise PhoneIdentityConflict(entity.entity_id, unique_id, entity.unique_id)
            entity_updates.append((entity.entity_id, unique_id))
            continue
        owned = by_subentry.get(entity.config_subentry_id) if entity.config_subentry_id is not None else None
        if owned is None and entity.device_id:
            device = devices.async_get(entity.device_id)
            identifiers = device.identifiers if device is not None else ()
            matches = [(value.removeprefix('phone_endpoint:'), mapping[value.removeprefix('phone_endpoint:')])
                       for domain, value in identifiers if domain == DOMAIN and value.startswith('phone_endpoint:')
                       and value.removeprefix('phone_endpoint:') in mapping]
            if len(matches) == 1:
                owned = matches[0]
        # Old entities without a native owner still have an unambiguous longest
        # account key. Match before replacing, so desk cannot consume desk_phone.
        references = (owned,) if owned is not None else tuple(sorted(mapping.items(), key=lambda item: len(item[0]), reverse=True))
        for old, username in references:
            prefix = 'phone_endpoint_' + old + '_'
            if entity.unique_id.startswith(prefix):
                unique_id = 'phone_endpoint_' + username + '_' + entity.unique_id[len(prefix):]
                existing = entities.async_get_entity_id(entity.domain, entity.platform, unique_id)
                if existing is not None and existing != entity.entity_id:
                    raise PhoneIdentityConflict(entity.entity_id, unique_id, entity.unique_id)
                if unique_id != entity.unique_id:
                    entity_updates.append((entity.entity_id, unique_id))
                break
    # Looking up current registry keys alone misses two different old keys
    # which this same batch would collapse onto one future native identity.
    future_entity_ids = dict(entity_updates)
    future_entity_owners: dict[tuple[str, str, str], er.RegistryEntry] = {}
    for entity in native_entities:
        unique_id = future_entity_ids.get(entity.entity_id, entity.unique_id)
        key = entity.domain, entity.platform, unique_id
        previous = future_entity_owners.setdefault(key, entity)
        if previous.entity_id != entity.entity_id:
            raise PhoneIdentityConflict(entity.entity_id, unique_id, previous.entity_id,
                subentry_id=entity.config_subentry_id or '')
    return entity_updates
