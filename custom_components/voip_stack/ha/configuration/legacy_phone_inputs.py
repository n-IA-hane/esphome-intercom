# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Stage saved and discovered phone accounts before migrating any HA identity."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from types import MappingProxyType

from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .account_records import PhoneIdentityConflict
from .account_migration_records import rewrite_account_record
from .const import DOMAIN
from .managed_phones import ManagedPhone


@dataclass(slots=True)
class AccountMigrationInputs:
    rows: dict[str, ConfigSubentry]
    creations: set[str] = field(default_factory=set)
    legacy_keys: dict[str, str] = field(default_factory=dict)
    invalid_managed: dict[str, str | dict[str, str]] = field(default_factory=dict)
    pending_esphome: list[str] = field(default_factory=list)
    legacy_memberships: dict[str, dict[str, object]] = field(default_factory=dict)


def referenced_native_phones(hass, entry, retained):
    """Find native phones whose saved HA-owned references predate SIP accounts."""
    devices, entities = dr.async_get(hass), er.async_get(hass)
    managed = {str(row.data.get('device_id') or '') for row in entry.subentries.values()
               if row.subentry_type == 'phone'}
    managed.update(entry.data.get('managed_esphome_phones', {}))
    for origin in hass.config_entries.async_entries('esphome'):
        for device in dr.async_entries_for_config_entry(devices, origin.entry_id):
            if device.id in managed:
                continue
            old = 'esphome:' + device.id
            owned = old in retained or any(old in entry.data.get(field, {}) for field in
                ('esphome_phone_policies', 'esphome_mailboxes', 'esphome_phone_memberships'))
            owned |= old in entry.data.get('external_call_blocked_endpoints', ())
            owned |= entry.data.get('parking', {}).get('return_destination') == old
            owned |= any(rewrite_account_record(row.data, row.subentry_type, {old: ''}) != dict(row.data)
                         for row in entry.subentries.values())
            owned |= devices.async_get_device_by_identifier((DOMAIN, 'phone_endpoint:' + old), entry.entry_id) is not None
            owned |= any(row.unique_id.startswith('phone_endpoint_' + old + '_')
                         for row in er.async_entries_for_config_entry(entities, entry.entry_id))
            if owned:
                yield origin, device, old


def _legacy_esphome_settings(hass, origin, device, mac):
    """Snapshot native settings only before this hardware owns a SIP account."""
    from ..runtime.esphome_inventory import entity_role
    from ..runtime.esphome_inventory import verified_action_names

    # A complete native inventory distinguishes an absent optional control
    # from platforms which have not been forwarded yet. MAIN firmware is valid
    # input even when it has no managed-account provisioning actions.
    if verified_action_names(origin, mac) is None:
        return None
    roles = {"voip_extension": "extension", "voip_ring_groups": "ring_group",
             "voip_queues": "queues", "voip_conference_groups": "conference_group",
             "voip_conference_ring": "conference_ring"}
    settings = {}
    for entity in er.async_entries_for_device(er.async_get(hass), device.id):
        field = roles.get(entity_role(entity))
        if entity.platform != "esphome" or field is None:
            continue
        state = hass.states.get(entity.entity_id)
        if state is None or state.state in {"unknown", "unavailable"}:
            return None
        value = state.state.strip()
        if field == "conference_ring":
            if value not in {"on", "off"}:
                raise ValueError("Legacy conference ring control has no boolean state")
            settings[field] = value == "on"
        else:
            # An available empty Text value is an explicit empty setting.
            settings[field] = value
    return settings


def _stage_saved_managed(entry, inputs: AccountMigrationInputs) -> None:
    """Join verified saved hardware to its exact login or stage a new native account."""
    for hardware, raw in entry.data.get('managed_esphome_phones', {}).items():
        try:
            if not isinstance(raw, Mapping):
                raise ValueError('The saved account record is not an object')
            phone = ManagedPhone(**{key: value for key, value in raw.items() if key in ManagedPhone.__dataclass_fields__})
            if phone.device_id != hardware:
                raise ValueError('The saved hardware association does not match the record')
        except (ValueError, TypeError) as error:
            inputs.invalid_managed[hardware] = type(error).__name__
            continue
        existing = next((row for row in inputs.rows.values() if row.subentry_type == 'phone'
                         and str(row.data.get('username') or '').casefold() == phone.username.casefold()), None)
        old = str(raw.get('endpoint_id') or 'esphome:' + hardware)
        inputs.legacy_keys[old] = phone.username
        if existing is not None:
            if (existing.data.get('username') != phone.username or existing.data.get('password') != phone.password
                    or (existing.data.get('device_id') and existing.data['device_id'] != hardware)):
                raise PhoneIdentityConflict(existing.title, phone.username, old, subentry_id=existing.subentry_id)
            native = {key: value for key, value in phone.record().items() if key in {
                'device_id', 'origin_entry_id', 'mac', 'route_id', 'api_host', 'active'}}
            inputs.rows[existing.subentry_id] = replace(existing, data=MappingProxyType({**existing.data, **native,
                'managed_esphome': True, 'managed_exclusive': bool(existing.data.get('managed_esphome'))}))
        else:
            row = ConfigSubentry(subentry_type='phone', title=phone.display_name or phone.username,
                unique_id='phone:' + old, data=MappingProxyType({**raw, **phone.record(), 'endpoint_id': old, 'kind': 'esphome',
                    **({'username_source': raw['username_source']} if raw.get('username_source') == 'user' else {})}))
            inputs.rows[row.subentry_id] = row
            inputs.creations.add(row.subentry_id)


def _stage_discovered_esphome(hass, entry, inputs: AccountMigrationInputs, retained: set[str]) -> None:
    """Read live declarations only for hardware referenced by legacy HA data."""
    from ..runtime.esphome_inventory import device_info, normalize_mac, runtime_for_entry
    from .managed_phones import managed_device_username, managed_phone_mode
    from ...drivers.sip.sip_registrar import generate_password
    for origin, device, old in referenced_native_phones(hass, entry, retained):
        native = runtime_for_entry(origin)
        info = device_info(native)
        try:
            mac = normalize_mac(info.mac_address if info is not None else '')
            if not any(kind == dr.CONNECTION_NETWORK_MAC and normalize_mac(value) == mac for kind, value in device.connections):
                raise ValueError('The native phone MAC is not verified')
            username = managed_device_username(native)
        except (ValueError, TypeError):
            inputs.pending_esphome.append(device.id)
            continue
        membership = entry.data.get('esphome_phone_memberships', {}).get(old, {})
        membership = membership if isinstance(membership, Mapping) else {}
        try:
            native_settings = _legacy_esphome_settings(hass, origin, device, mac)
            if native_settings is None:
                inputs.pending_esphome.append(device.id)
                continue
            membership = {**native_settings, **membership}
            phone = ManagedPhone(device_id=device.id, origin_entry_id=origin.entry_id, mac=mac,
                username=username, password=generate_password(), endpoint_id=old, display_name=username,
                route_id=str(info.name), api_host=str(origin.data.get('host') or ''),
                extension=str(membership.get('extension', '')),
                conference_group=str(membership.get('conference_group', '')),
                conference_ring=bool(membership.get('conference_ring', False)),
                queues=membership.get('queues', ()), ring_group=str(membership.get('ring_group') or ''),
                active=managed_phone_mode(hass, origin, device.id, mac) is True)
        except (ValueError, TypeError) as error:
            inputs.invalid_managed[device.id] = {'error': type(error).__name__, 'membership_reference': old}
            continue
        inputs.legacy_memberships[username] = {field: membership[field] for field in ('queues', 'ring_group') if field in membership}
        row = ConfigSubentry(subentry_type='phone', title=username, unique_id='phone:' + old,
            data=MappingProxyType({**membership, **phone.record(), 'kind': 'esphome', 'username_source': 'esphome'}))
        inputs.rows[row.subentry_id] = row
        inputs.creations.add(row.subentry_id)


def stage_account_inputs(hass, entry, *, account_updates, physical_bindings, retained: set[str]) -> AccountMigrationInputs:
    """Capture edited rows, preserved provisioning credentials and legacy device declarations."""
    rows = dict(entry.subentries)
    for identity, updates in (account_updates or {}).items():
        row = rows[identity]
        if row.subentry_type != 'phone':
            raise PhoneIdentityConflict(row.title, 'phone', row.subentry_type)
        rows[identity] = replace(row, data=MappingProxyType(dict(updates)))
    for row, values in physical_bindings:
        if entry.subentries.get(row.subentry_id) is not row or row.subentry_type != 'physical_phone':
            raise PhoneIdentityConflict(row.title, 'unchanged physical phone owner', row.subentry_id)
        values = {**values, **{key: row.data[key] for key in ('pnp_enrollment', 'provisioning_token') if key in row.data}}
        rows[row.subentry_id] = replace(row, data=MappingProxyType(values))
    inputs = AccountMigrationInputs(rows)
    _stage_saved_managed(entry, inputs)
    _stage_discovered_esphome(hass, entry, inputs, retained)
    return inputs
