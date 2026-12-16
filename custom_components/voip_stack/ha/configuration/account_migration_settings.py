# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare entry settings, options and historical aliases for an account migration."""

from collections.abc import Mapping
from copy import deepcopy

from .account_migration_records import account_reference, rewrite_account_policy, rewrite_account_record
from .account_records import PhoneIdentityConflict, ha_reference_origins, legacy_account_source
from .legacy_phone_inputs import AccountMigrationInputs


def _rewrite_route_defaults(settings, mapping):
    if isinstance(settings.get('parking'), dict):
        parking = settings['parking']
        parking['return_destination'] = account_reference(parking.get('return_destination', ''), mapping)
    for field in ('trunk_inbound_default_target', 'inbound_default_target'):
        if field in settings:
            settings[field] = account_reference(settings[field], mapping)



def planned_entry_settings(entry, inputs: AccountMigrationInputs, accounts, mapping, account_sources):
    """Copy the entry and rewrite only its typed references, retaining repairable input."""
    data = deepcopy(dict(entry.data))
    retained_managed = {key: deepcopy(value) for key, value in
        data.get('managed_esphome_phones', {}).items() if key in inputs.invalid_managed}
    if retained_managed:
        data['managed_esphome_phones'] = retained_managed
    else:
        data.pop('managed_esphome_phones', None)
    if isinstance(data.get('external_call_blocked_endpoints'), (list, tuple)):
        data['external_call_blocked_endpoints'] = [account_reference(value, mapping)
                                                  for value in data['external_call_blocked_endpoints']]
    # Keep the first pre-upgrade HA key for event compatibility. A later GUI
    # rename updates destinations, never creates a public SIP alias.
    aliases = {old: account_reference(username, mapping) for old, username in
               data.get('legacy_phone_references', {}).items()}
    persistent_references = set(inputs.legacy_keys)
    for row, old, username in accounts:
        original = entry.subentries.get(row.subentry_id)
        original_username = str(original.data.get('username') or '') if original is not None else str(row.data.get('username') or '')
        origins = ha_reference_origins(row.data)
        persistent_references.update(origins)
        if old != original_username or old in origins or legacy_account_source(row) is not None:
            persistent_references.add(old)
        elif original_username != username:
            aliases.pop(original_username, None)
        previous_username = str(row.data.get('username') or '')
        if previous_username != username and account_sources[row.subentry_id] in {'ha_name', 'esphome'}:
            persistent_references.add(previous_username)
    for old, username in mapping.items():
        if old != username and old in persistent_references:
            aliases.setdefault(old, username)
    if 'default' in aliases:
        from .const import LEGACY_INITIAL_ACCOUNT_DEVICE_ID
        aliases[LEGACY_INITIAL_ACCOUNT_DEVICE_ID] = aliases['default']
    if aliases:
        data['legacy_phone_references'] = aliases
    else:
        data.pop('legacy_phone_references', None)
    _rewrite_route_defaults(data, mapping)
    if isinstance(data.get('phonebook_contacts'), list):
        data['phonebook_contacts'] = [rewrite_account_record(row, 'contact', mapping)
                                     for row in data['phonebook_contacts']]
    options = deepcopy(dict(entry.options))
    activate_registrar = any(row.subentry_id in inputs.creations and row.data.get('enabled', True)
                             for row, _old, _user in accounts)
    activate_registrar |= entry.version == 7 and entry.minor_version < 4 and any(
            row.data.get('enabled', True) and (
                legacy_account_source(row) is not None
                or row.data.get('managed_esphome') and row.data.get('active', True)
                or row.data.get('username_source') == 'ha_name'
                or any(isinstance(binding, Mapping) and binding.get('source') == 'migration'
                       for binding in row.data.get('ha_bindings') or ())) for row, _old, _user in accounts)
    if activate_registrar:
        from .const import CONF_REGISTRAR_ENABLED
        data[CONF_REGISTRAR_ENABLED] = True
        if CONF_REGISTRAR_ENABLED in options:
            options[CONF_REGISTRAR_ENABLED] = True
    _rewrite_route_defaults(options, mapping)
    for field in ('esphome_phone_policies', 'esphome_mailboxes', 'esphome_phone_memberships'):
        previous = data.get(field)
        if isinstance(previous, dict):
            future = {}
            for key, value in previous.items():
                target = account_reference(key, mapping)
                if target in future and future[target] != value:
                    raise PhoneIdentityConflict(entry.title, target, key)
                future[target] = deepcopy(value)
                if field == 'esphome_phone_policies' and isinstance(future[target], dict):
                    rewrite_account_policy(future[target], mapping)
            data[field] = future
    for receipt in data.get('esphome_sip_enrollments', {}).values():
        if isinstance(receipt, dict) and 'endpoint_id' in receipt:
            receipt['endpoint_id'] = account_reference(receipt['endpoint_id'], mapping)
    return data, options, activate_registrar
