# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Preflight and commit native account references using existing SIP logins."""

from ..runtime.entry import integration_services as _integration_services


from copy import deepcopy
from builtins import BaseExceptionGroup
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType, SimpleNamespace

from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import DOMAIN
from .account_registry_migration import (
    LEGACY_DEFAULT_STATE_ID, planned_account_devices, planned_account_entities,
)
from .account_records import PhoneIdentityConflict, ha_reference_origins, legacy_account_source, phone_endpoint_id
from .account_migration_settings import planned_entry_settings
from .legacy_phone_inputs import referenced_native_phones, stage_account_inputs
from .account_migration_records import account_reference, rewrite_account_record
from ...drivers.sip.sip_registrar import normalize_username
from ...pbx.account.phone_endpoint import EndpointKind

MIGRATION_PREVIOUS_USERNAME = "_migration_previous_username"


def _historical_ha_origins(data, identity, username):
    origins = [identity] if data.get('kind') == 'browser' else []
    for binding in data.get('ha_bindings') or ():
        if not isinstance(binding, Mapping) or binding.get('source') != 'migration':
            continue
        reference = binding.get('reference')
        if reference is None:
            origins.append(identity)
        elif isinstance(reference, str) and reference.startswith('legacy_ha_phone:'):
            origins.append(reference.removeprefix('legacy_ha_phone:'))
    matched = []
    for origin in dict.fromkeys(origins):
        if not origin:
            continue
        formulas = (('ha_', origin), ('ha_phone_', re.sub(r'^(?:browser|sip):', '', origin)))
        if any(re.fullmatch(re.escape(prefix + re.sub(r'[^A-Za-z0-9_.-]', '_', key)[:48])
                            + r'(?:_(?:[2-9]|[1-9][0-9]+))?', username) for prefix, key in formulas):
            matched.append(origin)
    return tuple(matched)


def _account_username_update(hass, entry, row):
    """Recognize historical automatic logins from their persisted owner evidence."""
    data = row.data
    source = str(data.get('username_source') or '')
    if source in {'user', 'existing'}:
        return None
    username = normalize_username(str(data.get('username') or ''))
    identity = phone_endpoint_id(row)
    if source in {'ha_name', 'esphome'} and data.get('kind') == 'sip_account' and identity == username:
        return None
    if _historical_ha_origins(data, identity, username):
        return {'username': normalize_username(str(data.get('name') or row.title)), 'username_source': 'ha_name'}
    managed = data.get('kind') == 'esphome' or (data.get('managed_esphome') and data.get('managed_exclusive', True))
    if not managed:
        return None
    from ..runtime.esphome_inventory import device_info, normalize_mac, runtime_for_entry, verified_action_names
    from ...drivers.sip.sip_registrar import validate_managed_username

    origin = hass.config_entries.async_get_entry(str(data.get('origin_entry_id') or ''))
    device = dr.async_get(hass).async_get(str(data.get('device_id') or ''))
    try:
        mac = normalize_mac(data.get('mac'))
    except ValueError:
        raise PhoneIdentityConflict(row.title, 'verified native hardware owner', username, subentry_id=row.subentry_id) from None
    historical = {'esp_' + mac, str(getattr(origin, 'data', {}).get('device_name') or '')}
    if (origin is None or origin.domain != 'esphome' or device is None or device.config_entry_id != origin.entry_id
            or not any(kind == dr.CONNECTION_NETWORK_MAC and normalize_mac(value) == mac for kind, value in device.connections)):
        return ({'username': username, 'username_source': 'esphome_pending'}
                if username in historical or source in {'esphome', 'esphome_pending'} else None)
    names = verified_action_names(origin, mac)
    if names is None:
        return {'username': username, 'username_source': source if source in {'esphome', 'esphome_pending'} else
                'esphome_pending' if username in historical else 'esphome_unresolved'}
    info = device_info(runtime_for_entry(origin))
    desired = validate_managed_username(info.friendly_name or info.name)
    anchors = {'esp_' + mac, str(origin.data.get('device_name') or ''), str(info.name), desired}
    if source not in {'esphome', 'esphome_pending'} and username not in anchors:
        return {'username': username, 'username_source': 'existing'}
    result = {'username': desired, 'username_source': 'esphome'}
    for field in ('name', 'display_name'):
        if not data.get(field) or data[field] == username:
            result[field] = desired
    return result


def managed_account_name_updates(hass, entry):
    """Resolve deferred automatic names once the verified native inventory exists."""
    updates = {}
    for row in entry.subentries.values():
        if row.subentry_type != 'phone' or not (row.data.get('managed_esphome') or row.data.get('kind') == 'esphome'):
            continue
        update = _account_username_update(hass, entry, row)
        if update is not None and any(row.data.get(key) != value for key, value in update.items()):
            updates[row.subentry_id] = {**row.data, **update}
    return updates


def _stored_esphome_references(value):
    """Read exact old HA references from existing integration-owned snapshots."""
    if isinstance(value, str):
        return {value} if value.startswith('esphome:') else set()
    if isinstance(value, Mapping):
        return set().union(*(_stored_esphome_references(item) for pair in value.items() for item in pair)) if value else set()
    if isinstance(value, (list, tuple)):
        return set().union(*map(_stored_esphome_references, value)) if value else set()
    return set()


def _runtime_legacy_references(entry):
    runtime = getattr(entry, 'runtime_data', None)
    if runtime is None:
        return set()
    values = []
    if runtime.queues is not None:
        values.append(runtime.queues._snapshot())
    if runtime.ha_bindings is not None:
        values.extend((runtime.ha_bindings._dashboards, runtime.ha_bindings._popups))
    if runtime.physical_phones is not None:
        values.append(runtime.physical_phones.states)
    archive = runtime.services.get('media_archive') if runtime.sip is not None else None
    if archive is not None:
        values.append(archive.mailbox_owners)
    return _stored_esphome_references(values)


def legacy_esphome_references(hass, entry, *, stored_references=()):
    """Combine stored and live-owned references before checking native hardware."""
    retained = set(stored_references) | _runtime_legacy_references(entry)
    return referenced_native_phones(hass, entry, retained)


@dataclass(frozen=True)
class AccountIdentityMigrationPlan:
    """One validated batch; HA observers run after its synchronous commit."""

    hass: object
    entry: object
    mapping: dict
    data: dict
    options: dict
    subentries: tuple
    devices: tuple
    entities: tuple
    creations: tuple = ()
    original_state: tuple = ()
    invalid_managed: tuple = ()
    pending_esphome: tuple = ()
    activate_registrar: bool = False

    def commit(self):
        """Commit through native HA owners without yielding between records."""
        devices, entities = dr.async_get(self.hass), er.async_get(self.hass)
        current = (dict(self.entry.data), dict(self.entry.options),
                   {key: row.as_dict() for key, row in self.entry.subentries.items()})
        if self.original_state and current != self.original_state:
            raise PhoneIdentityConflict(self.entry.title, 'unchanged native configuration', 'concurrent account change')
        runtime = getattr(self.entry, 'runtime_data', None)
        registry = getattr(runtime, 'endpoints', None)
        if runtime is not None and runtime.sip is not None and any(session.live for session in runtime.sip.sessions.values()):
            raise PhoneIdentityConflict(self.entry.title, 'inactive account ownership', 'active calls')
        if registry is not None:
            # Storage preparation yielded. Revalidate the live owner immediately
            # before the first native write; no call can start between these
            # checks and the synchronous native/runtime commit below.
            registry.rekey_accounts(self.mapping, apply=False)
            runtime_before = (registry.endpoints, dict(registry.subentry_ids), set(registry.pending_removals),
                              deepcopy(runtime.browser_phone_states), runtime.browser_documents.snapshot())
        snapshots = [(row, dict(row.data), row.unique_id, row.title) for row, _data, _identity in self.subentries]
        old_devices = [(identity, devices.async_get(identity).identifiers, devices.async_get(identity).config_subentry_id)
                       for identity, _values in self.devices]
        old_entities = [(identity, entities.async_get(identity).unique_id, entities.async_get(identity).config_subentry_id)
                        for identity, _value in self.entities]
        try:
            for row in self.creations:
                self.hass.config_entries.async_add_subentry(self.entry, row)
            for row, data, unique_id in self.subentries:
                inherited_title = row.title in {'', row.data.get('name'), row.data.get('display_name'),
                                                row.data.get('username')}
                title = str(data['name']) if inherited_title and data.get('name') and data.get('name') != row.data.get('name') else row.title
                self.hass.config_entries.async_update_subentry(self.entry, row, data=data, unique_id=unique_id, title=title)
            account_owners = {(DOMAIN, 'phone_endpoint:' + phone_endpoint_id(row)): row.subentry_id
                              for row in self.entry.subentries.values() if row.subentry_type == 'phone'}
            for identity, identifiers in self.devices:
                candidates = {account_owners[value] for value in identifiers if value in account_owners}
                ownership = ({'new_config_subentry_id': next(iter(candidates))}
                             if len(candidates) == 1 and devices.async_get(identity).config_subentry_id is None else {})
                devices.async_update_device(identity, new_identifiers=identifiers, **ownership)
            for identity, unique_id in self.entities:
                record = entities.async_get(identity)
                device = devices.async_get(record.device_id) if record.device_id else None
                ownership = ({'config_subentry_id': device.config_subentry_id} if device is not None
                             and device.config_subentry_id and record.config_subentry_id is None else {})
                entities.async_update_entity(identity, new_unique_id=unique_id, **ownership)
            self.hass.config_entries.async_update_entry(self.entry, data=self.data, options=self.options)
            if registry is not None:
                registry.subentry_ids = {phone_endpoint_id(row): row.subentry_id
                    for row in self.entry.subentries.values() if row.subentry_type == 'phone'}
                runtime.browser_phone_states = {self.mapping.get(key, key): {**value, 'endpoint_id': self.mapping.get(key, key)}
                                      for key, value in runtime.browser_phone_states.items()}
                runtime.browser_documents.rekey_accounts(self.mapping)
                registry.rekey_accounts(self.mapping)
                from .group_memberships import sync_group_membership_projection
                sync_group_membership_projection(self.hass, self.entry)
        except BaseException as error:
            failures = []
            def restore(callback):
                try:
                    callback()
                except BaseException as rollback_error:
                    failures.append(rollback_error)
            for identity, unique_id, subentry_id in reversed(old_entities):
                record = entities.async_get(identity)
                changes = {}
                if record.unique_id != unique_id:
                    changes['new_unique_id'] = unique_id
                if record.config_subentry_id != subentry_id:
                    changes['config_subentry_id'] = subentry_id
                if changes:
                    restore(lambda: entities.async_update_entity(identity, **changes))
            for identity, identifiers, subentry_id in reversed(old_devices):
                record = devices.async_get(identity)
                changes = {}
                if record.identifiers != identifiers:
                    changes['new_identifiers'] = identifiers
                if record.config_subentry_id != subentry_id:
                    changes['new_config_subentry_id'] = subentry_id
                if changes:
                    restore(lambda: devices.async_update_device(identity, **changes))
            for row, data, unique_id, title in reversed(snapshots):
                restore(lambda: self.hass.config_entries.async_update_subentry(self.entry, row, data=data, unique_id=unique_id, title=title))
            for row in self.creations:
                if row.subentry_id in self.entry.subentries:
                    restore(lambda: self.hass.config_entries.async_remove_subentry(self.entry, row.subentry_id))
            restore(lambda: self.hass.config_entries.async_update_entry(self.entry, data=current[0], options=current[1]))
            if registry is not None:
                def restore_runtime():
                    endpoints, subentries, pending, browser_phone_states, presence = runtime_before
                    reverse = {self.mapping.get(endpoint.endpoint_id, endpoint.endpoint_id): endpoint.endpoint_id
                               for endpoint in endpoints}
                    registry.rekey_accounts(reverse)
                    for endpoint in endpoints:
                        registry.upsert(endpoint)
                    registry.subentry_ids = subentries
                    registry.pending_removals.clear()
                    registry.pending_removals.update(pending)
                    runtime.browser_phone_states = browser_phone_states
                    runtime.browser_documents.restore(presence)
                restore(restore_runtime)
            if failures:
                raise BaseExceptionGroup('Account identity rollback could not restore every native record', [error, *failures])
            raise
        if self.activate_registrar:
            from .registration_policy import async_enable_registrar_for_new_account
            async_enable_registrar_for_new_account(self.hass, self.entry)
        from .account_issues import async_sync_managed_record_issues
        async_sync_managed_record_issues(self.hass, self.entry, dict(self.invalid_managed))
        from .account_issues import async_sync_esphome_account_setup_issue
        for device_id in self.pending_esphome:
            # Missing verified native information defers migration, not firmware support.
            async_sync_esphome_account_setup_issue(self.hass, self.entry, device_id, capability=None)


def account_identity_migration_plan(hass, entry, *, account_updates=None, stored_references=(), physical_bindings=()):
    """Resolve exact old keys from configured accounts, never from a label."""
    from homeassistant.config_entries import ConfigSubentry

    inputs = stage_account_inputs(
        hass, entry, account_updates=account_updates, physical_bindings=physical_bindings,
        retained=set(stored_references) | _runtime_legacy_references(entry),
    )
    mapping, owners = {}, {}
    accounts = []
    rows = inputs.rows
    creations = inputs.creations
    legacy_keys = inputs.legacy_keys
    invalid_managed = inputs.invalid_managed
    legacy_memberships = inputs.legacy_memberships
    account_sources, account_overrides = {}, {}
    for row in rows.values():
        if row.subentry_type != 'phone' or row.data.get('kind') not in {'sip_account', 'browser', 'esphome'}:
            continue
        old = phone_endpoint_id(row)
        previous_username = normalize_username(str(row.data.get('username') or ''))
        update = _account_username_update(hass, entry, row)
        if update is not None:
            account_overrides[row.subentry_id] = update
        username = update['username'] if update is not None else previous_username
        account_sources[row.subentry_id] = update.get('username_source') if update is not None else row.data.get('username_source', 'user')
        owner = owners.get(username.casefold())
        if owner is not None and owner.subentry_id != row.subentry_id:
            raise PhoneIdentityConflict(row.title, username, phone_endpoint_id(owner), subentry_id=row.subentry_id)
        owners[username.casefold()] = row
        accounts.append((row, old, username))
    for row, old, username in accounts:
        previous_username = normalize_username(str(row.data.get('username') or ''))
        original = entry.subentries.get(row.subentry_id)
        original_username = str(original.data.get('username') or '') if original is not None else ''
        references = (old, *ha_reference_origins(row.data),
                      *((row.data[MIGRATION_PREVIOUS_USERNAME],)
                        if row.data.get(MIGRATION_PREVIOUS_USERNAME) else ()),
                      *((previous_username,) if previous_username != username else ()),
                      *((original_username,) if original_username and original_username != username else ()))
        for legacy in references:
            current_owner = owners.get(legacy.casefold())
            if current_owner is not None and current_owner.subentry_id != row.subentry_id:
                continue
            existing = mapping.get(legacy)
            if existing is not None and existing != username:
                raise PhoneIdentityConflict(row.title, username, legacy, subentry_id=row.subentry_id)
            mapping[legacy] = username
    for old, username in legacy_keys.items():
        target = mapping.get(username, username)
        if old in mapping and mapping[old] != target:
            raise PhoneIdentityConflict(entry.title, target, old)
        mapping[old] = target
    native_entities = tuple(er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id))
    for entity in native_entities:
        if entity.unique_id != LEGACY_DEFAULT_STATE_ID:
            continue
        selected = [username for row, _old, username in accounts if row.subentry_id == entity.config_subentry_id]
        if not selected and 'default' not in mapping:
            selected = [username for row, _old, username in accounts if row.data.get('kind') == 'browser'
                        or row.data.get('username_source') == 'ha_name'
                        or any(isinstance(binding, Mapping) and binding.get('source') == 'migration'
                               for binding in row.data.get('ha_bindings') or ())]
        target = mapping.get('default') or (selected[0] if len(selected) == 1 else '')
        if not target:
            raise PhoneIdentityConflict(entity.entity_id, 'the original Home Assistant account', LEGACY_DEFAULT_STATE_ID)
        mapping['default'] = target
    if 'default' in mapping:
        from .const import LEGACY_INITIAL_ACCOUNT_DEVICE_ID
        mapping[LEGACY_INITIAL_ACCOUNT_DEVICE_ID] = mapping['default']
    runtime = getattr(entry, 'runtime_data', None)
    if (runtime is not None and getattr(runtime, 'sip', None) is not None
            and any(str(getattr(session, 'phase', '')) != 'terminated'
                    for session in runtime.sip.sessions.values())):
        raise PhoneIdentityConflict(entry.title, 'inactive account ownership', 'active calls')
    if runtime is not None and getattr(runtime, 'endpoints', None) is not None:
        runtime.endpoints.rekey_accounts(mapping, apply=False)
        runtime.browser_documents.rekey_accounts(mapping, apply=False)
        for values in (runtime.browser_phone_states,):
            future = {}
            for old, value in values.items():
                identity = account_reference(old, mapping)
                if identity in future and future[identity] != value:
                    raise PhoneIdentityConflict(entry.title, identity, old)
                future[identity] = value
    data, options, activate_registrar = planned_entry_settings(entry, inputs, accounts, mapping, account_sources)
    updates = []
    by_subentry = {row.subentry_id: (old, username) for row, old, username in accounts}
    final_rows = {}
    for row in rows.values():
        future = rewrite_account_record(row.data, row.subentry_type, mapping)
        future.update(account_overrides.get(row.subentry_id, {}))
        if row.subentry_type == 'phone' and data.get('group_membership_version') == 1:
            future.pop('queues', None)
            future.pop('ring_group', None)
        unique_id = row.unique_id
        if row.subentry_id in by_subentry:
            old, username = by_subentry[row.subentry_id]
            future.pop(MIGRATION_PREVIOUS_USERNAME, None)
            future.pop('endpoint_id', None)
            future['username'] = username
            future['username_source'] = account_sources[row.subentry_id]
            unique_id = 'phone:' + username
            legacy_source = legacy_account_source(row)
            if legacy_source is EndpointKind.BROWSER:
                from ...drivers.sip.sip_registrar import generate_password
                future['kind'] = 'sip_account'
                future['password'] = future.get('password') or generate_password()
                bindings = list(future.get('ha_bindings') or ())
                if not any(isinstance(binding, dict) and binding.get('source') == 'migration' for binding in bindings):
                    bindings.append({'source': 'migration', 'reference': 'legacy_ha_phone:' + old})
                future['ha_bindings'] = bindings
            if legacy_source is EndpointKind.ESPHOME:
                future['kind'] = 'sip_account'
                future['name'] = future.get('name') or future.get('display_name') or row.title
                future['managed_esphome'] = True
                future['managed_exclusive'] = True
            if future.get('managed_esphome'):
                for field, destination in (('esphome_phone_policies', 'call_policy'), ('esphome_mailboxes', 'voicemail')):
                    saved = data.get(field, {}).pop(username, None)
                    if saved is not None:
                        if destination in future and future[destination] != saved:
                            raise PhoneIdentityConflict(row.title, username, old, subentry_id=row.subentry_id)
                        future[destination] = saved
        if future != dict(row.data) or unique_id != row.unique_id:
            updates.append((entry.subentries.get(row.subentry_id, row), future, unique_id))
        final_rows[row.subentry_id] = replace(row, data=MappingProxyType(future), unique_id=unique_id)
        if row.subentry_id not in creations and dict(row.data) != dict(entry.subentries[row.subentry_id].data):
            if not any(record[0].subentry_id == row.subentry_id for record in updates):
                updates.append((entry.subentries[row.subentry_id], future, unique_id))
    from ...pbx.account.membership import GROUP_MEMBERSHIP_VERSION
    from .group_updates import prepare_membership_updates
    for identity, values in (account_updates or {}).items():
        username = final_rows[identity].data['username']
        fields = {field: values[field] for field in ('queues', 'ring_group') if field in values}
        if fields:
            legacy_memberships[username] = fields
    if data.get(GROUP_MEMBERSHIP_VERSION) == 1 and legacy_memberships:
        prospective = SimpleNamespace(data=data, options=options, subentries=final_rows, runtime_data=None)
        group_creations, group_updates = prepare_membership_updates(hass, prospective, legacy_memberships, reconcile=False, legacy_policy=True)
        for group in group_creations:
            row = ConfigSubentry(subentry_type='group', title=group['name'], unique_id='group:' + group['group_id'], data=group)
            final_rows[row.subentry_id] = row
            creations.add(row.subentry_id)
        for identity, row in tuple(final_rows.items()):
            if row.subentry_type == 'group' and row.data.get('group_id') in group_updates:
                values = group_updates[row.data['group_id']]
                final_rows[identity] = replace(row, data=MappingProxyType(values))
                updates = [record for record in updates if record[0].subentry_id != identity]
                updates.append((entry.subentries[identity], values, row.unique_id))
    for username in legacy_memberships:
        data.get('esphome_phone_memberships', {}).pop(username, None)
    from .account_records import phone_subentries, phone_subentry_data
    from .phone_config import validate_sip_account_namespace
    prospective = SimpleNamespace(data=data, options=options, subentries=final_rows, runtime_data=None)
    validate_sip_account_namespace(prospective, [phone_subentry_data(row) for row in phone_subentries(prospective)])
    devices, entities = dr.async_get(hass), er.async_get(hass)
    device_updates = planned_account_devices(devices, entry, mapping)
    entity_updates = planned_account_entities(devices, entities, entry, native_entities, mapping, by_subentry)
    updates = [record for record in updates if record[0].subentry_id not in creations]
    original = (deepcopy(dict(entry.data)), deepcopy(dict(entry.options)),
                {key: deepcopy(row.as_dict()) for key, row in entry.subentries.items()})
    return AccountIdentityMigrationPlan(hass, entry, mapping, data, options, tuple(updates), tuple(device_updates),
                                        tuple(entity_updates), tuple(final_rows[key] for key in sorted(creations)), original,
                                        tuple(invalid_managed.items()), tuple(inputs.pending_esphome), activate_registrar)


async def async_migrate_account_identities(hass, entry, *, account_updates=None, physical_bindings=(), check_identity=None):
    """Stage identity changes before invoking storage adapters or native writes."""
    from ...core.task_cleanup import run_cleanup

    return await run_cleanup(lambda: _async_migrate_account_identities(hass, entry,
        account_updates=account_updates, physical_bindings=physical_bindings, check_identity=check_identity),
        name="voip-account-identity-migration")


async def _async_migrate_account_identities(hass, entry, *, account_updates=None, physical_bindings=(), check_identity=None):
    """Finish the owned batch or all of its rollback before a caller can leave."""
    from homeassistant.helpers.storage import Store
    from ..runtime.archive_quarantine import quarantined_archive_records
    from ..runtime.storage_paths import archive_path
    quarantined = quarantined_archive_records(hass, entry)
    references = _runtime_legacy_references(entry)
    for name in ('queues', 'ha_bindings', 'physical_phones'):
        value = await Store(hass, 1, f'voip_stack.{name}.{entry.entry_id}').async_load()
        references.update(_stored_esphome_references(value))
    from ...core.media_archive import _account_rebind_entries
    path = archive_path(hass)
    if path is not None:
        entries, _faults = await hass.async_add_executor_job(_account_rebind_entries, path, {})
        references.update(_stored_esphome_references([row['mailbox_id'] for identity, row in entries.items()
                                                     if identity not in quarantined]))
    plan = account_identity_migration_plan(hass, entry, account_updates=account_updates,
        stored_references=references, physical_bindings=physical_bindings)
    resources = [await _async_prepare_account_queue_migration(hass, entry, plan.mapping),
                 await _async_prepare_account_binding_migration(hass, entry, plan.mapping),
                 await _async_prepare_physical_phone_migration(hass, entry, plan.mapping)]
    from ...core.media_archive import MediaArchive

    path = archive_path(hass)
    if path is not None:
        runtime = getattr(entry, 'runtime_data', None)
        owner = getattr(runtime, 'sip', None)
        archive = _integration_services(hass).get('media_archive') if owner is not None else None
        if archive is None:
            archive = MediaArchive(path, hass.async_add_executor_job)
            resources.append(await archive.prepare_account_rebind(plan.mapping, load_from_storage=True, exclude_ids=quarantined))
        else:
            resources.append(await archive.prepare_account_rebind(plan.mapping, exclude_ids=quarantined))
    committed = []
    try:
        for resource in resources:
            committed.append(resource)
            await resource.commit()
        for resource in resources:
            if isinstance(resource, _PreparedQueueRebind):
                resource.validate_runtime()
        for resource in resources:
            if isinstance(resource, _PreparedQueueRebind):
                resource.apply_runtime()
        if check_identity is not None:
            check_identity()
        plan.commit()
    except BaseException as error:
        failures = []
        for resource in reversed(committed):
            if isinstance(resource, _PreparedQueueRebind):
                try:
                    resource.restore_runtime()
                except BaseException as rollback_error:
                    failures.append(rollback_error)
        for resource in reversed(committed):
            try:
                await resource.rollback()
            except BaseException as rollback_error:
                failures.append(rollback_error)
        if failures:
            raise BaseExceptionGroup('Account storage rollback could not restore every owner', [error, *failures])
        raise
    from ..runtime.archive_quarantine import async_sync_archive_record_issues
    faults = {filename: reason for resource in resources for filename, reason in getattr(resource, 'faults', {}).items()}
    await async_sync_archive_record_issues(hass, entry, faults)
    return plan.mapping


async def _async_prepare_account_binding_migration(hass, entry, mapping):
    """Update typed cached associations, preserving dashboard and card configurations."""
    from homeassistant.helpers.storage import Store

    runtime = getattr(entry, 'runtime_data', None)
    owner = getattr(runtime, 'ha_bindings', None)
    store = owner._store if owner is not None else Store(
        hass, 1, f'voip_stack.ha_bindings.{entry.entry_id}', atomic_writes=True)
    previous = await store.async_load()
    current = (lambda: {'dashboards': owner._dashboards, 'popups': owner._popups}) if owner is not None else None
    original = deepcopy(current()) if current is not None else None
    future = deepcopy(original if current is not None else previous)
    if isinstance(future, dict):
        for rows in future.get('dashboards', {}).values():
            if isinstance(rows, list):
                for row in rows:
                    if isinstance(row, dict) and 'endpoint_id' in row:
                        row['endpoint_id'] = account_reference(row['endpoint_id'], mapping)
        for row in future.get('popups', {}).values():
            if isinstance(row, dict) and 'endpoint_id' in row:
                row['endpoint_id'] = account_reference(row['endpoint_id'], mapping)
    def apply(value):
        owner._dashboards, owner._popups = deepcopy(value.get('dashboards', {})), deepcopy(value.get('popups', {}))
    return _PreparedQueueRebind(store, previous, future, current=current,
                               apply=apply if owner is not None else None, original=original)


class _PreparedQueueRebind:
    def __init__(self, store, previous, future, *, current=None, apply=None, restore=None, original=None):
        self.store, self.previous, self.future = store, previous, future
        self.current, self.apply, self.original = current, apply, original
        self.restore = restore or apply
        self.started = False
        self.applied = False

    def validate_runtime(self):
        if self.current is not None and self.current() != self.original:
            raise ValueError('Account storage changed during identity migration')

    def apply_runtime(self):
        if self.apply is not None:
            self.apply(self.future)
            self.applied = True

    def restore_runtime(self):
        if self.applied:
            self.restore(self.original)
            self.applied = False

    async def commit(self):
        self.validate_runtime()
        self.started = True
        if self.previous != self.future:
            await self.store.async_save(self.future)

    async def rollback(self):
        if not self.started:
            return
        self.restore_runtime()
        if self.previous != self.future:
            if self.previous is None:
                await self.store.async_remove()
            else:
                await self.store.async_save(self.previous)


async def _async_prepare_account_queue_migration(hass, entry, mapping):
    from homeassistant.helpers.storage import Store

    runtime = getattr(entry, 'runtime_data', None)
    owner = getattr(runtime, 'queues', None)
    store = owner.store if owner is not None else Store(hass, 1, f'voip_stack.queues.{entry.entry_id}')
    previous = await store.async_load()
    current = owner._snapshot if owner is not None else None
    original = deepcopy(current()) if current is not None else None
    future = deepcopy(original if current is not None else previous)
    def rekey(rows):
        result = {}
        for old, value in rows.items():
            identity = account_reference(old, mapping)
            if identity in result and result[identity] != value:
                raise PhoneIdentityConflict(entry.title, identity, old)
            result[identity] = value
        return result
    if isinstance(future, dict):
        for field in ('agent_states', 'agent_stats'):
            if isinstance(future.get(field), dict):
                future[field] = {queue: rekey(rows) for queue, rows in future[field].items()}
        if isinstance(future.get('last_ended'), dict):
            future['last_ended'] = rekey(future['last_ended'])
        if isinstance(future.get('round_robin'), dict):
            future['round_robin'] = {queue: account_reference(value, mapping) for queue, value in future['round_robin'].items()}
        for policy in future.get('policies', {}).values():
            if isinstance(policy, dict) and isinstance(policy.get('agent_order'), (list, tuple)):
                policy['agent_order'] = [account_reference(value, mapping) for value in policy['agent_order']]
            if isinstance(policy, dict):
                for field in ('fallback', 'fallback_full', 'fallback_timeout', 'fallback_no_agents',
                              'fallback_disabled', 'fallback_removed'):
                    if field in policy:
                        policy[field] = account_reference(policy[field], mapping)
    definitions = dict(owner.definitions) if owner is not None else {}
    renamed_definitions = {key: replace(queue, members=tuple(mapping.get(member, member) for member in queue.members))
                           for key, queue in definitions.items()}
    def install_operations(value):
        from .queue_storage import normalize_queue_operations
        from ...apps.queue.policy import QueuePolicy
        for field, rows in normalize_queue_operations(value).items():
            setattr(owner, field, deepcopy(rows))
        owner.policies = {key: QueuePolicy.from_data(rows) for key, rows in value.get('policies', {}).items()}
    def apply(value):
        install_operations(value)
        owner.definitions = dict(renamed_definitions)
    def restore(value):
        install_operations(value)
        owner.definitions = dict(definitions)
    return _PreparedQueueRebind(store, previous, future, current=current,
                               apply=apply if owner is not None else None,
                               restore=restore if owner is not None else None, original=original)


async def _async_prepare_physical_phone_migration(hass, entry, mapping):
    """Rebind the existing delivery footprint, retaining profile revisions."""
    from homeassistant.helpers.storage import Store

    runtime = getattr(entry, 'runtime_data', None)
    owner = getattr(runtime, 'physical_phones', None)
    store = owner.store if owner is not None else Store(
        hass, 1, f'voip_stack.physical_phones.{entry.entry_id}', atomic_writes=True)
    previous = await store.async_load()
    current = (lambda: owner.states) if owner is not None else None
    original = deepcopy(current()) if current is not None else None
    future = deepcopy(original if current is not None else previous)
    if isinstance(future, dict):
        for state in future.values():
            if not isinstance(state, dict):
                continue
            footprint = state.get('managed_slots')
            if isinstance(footprint, dict) and isinstance(footprint.get('lines'), dict):
                footprint['lines'] = {slot: [account_reference(value, mapping) for value in identities]
                                      for slot, identities in footprint['lines'].items()}
            for line in state.get('lines', ()):
                if isinstance(line, dict) and 'endpoint_id' in line:
                    line['endpoint_id'] = account_reference(line['endpoint_id'], mapping)
    def apply(value):
        owner.states = deepcopy(value)
    return _PreparedQueueRebind(store, previous, future, current=current,
                               apply=apply if owner is not None else None, original=original)
