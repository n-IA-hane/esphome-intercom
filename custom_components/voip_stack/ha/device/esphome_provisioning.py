# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Manage ESP phone identities through ESPHome's existing private API owner."""

from ..runtime.entry import integration_services as _integration_services

from ...pbx.call.causes import TerminalReason


import asyncio
from dataclasses import replace
import hashlib
import json
import logging

from homeassistant.components import network
from homeassistant.config_entries import ConfigEntryChange, SIGNAL_CONFIG_ENTRY_CHANGED
from homeassistant.const import EVENT_SERVICE_REGISTERED, EVENT_SERVICE_REMOVED
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_state_change_event

from ..configuration.config import transport_config
from ..configuration.const import CONF_REGISTRAR_ENABLED, DOMAIN
from ..runtime.esphome_inventory import (
    connected, connected_address, device_info, entity_role, runtime_for_entry, slugify_route_id,
)
from ..configuration.device_identifiers import CONTACT_PREFIX
from ..configuration.device_selection import account_device_fields, async_ensure_account_device
from ..configuration.change_signature import entry_configuration_signature
from .esphome_native import ProvisioningActions
from .esphome_lines import HandsetLines
from ..runtime.tasks import create_runtime_task
from ...pbx.account.endpoint_registry import EndpointCollisionError
from ..configuration.managed_phones import (CONF_ESPHOME_ENROLLMENTS, MANAGED_ACCOUNT_ID,
    ManagedNameError, ManagedPhone, REGISTER_HA_ACCOUNT, managed_device_username,
    managed_account_subentries, managed_phone_mode, managed_records,
    normalize_mac, save_managed_account, without_managed_hardware)
from ...pbx.account.phone_endpoint import EndpointKind
from ..configuration.phone_config import endpoint_from_data, sync_registry_from_entry
from ..configuration.account_records import phone_subentry_data
from ...pbx.account.membership import CONF_ESPHOME_PHONE_MEMBERSHIPS, normalize_phone_queues
from ..runtime.entry import runtime_data, sip_registrar
from ..diagnostics.provisioning_issues import (
    async_sync_esphome_account_name_issue,
    async_sync_esphome_endpoint_collision_issue,
)
from ...drivers.sip.sip_registrar import generate_password

_LOGGER = logging.getLogger(__name__)


@callback
def setup_provisioning(hass, entry):
    """Start the coordinator composed by this config entry."""
    runtime = entry.runtime_data
    if runtime.phone_provisioning is None:
        runtime.phone_provisioning = EspHomeProvisioner(hass, entry)
    runtime.phone_provisioning.start()
    return runtime.phone_provisioning


class EspHomeProvisioner:
    """One entry-owned coordinator; the config entry owns persisted credentials."""

    def __init__(self, hass, entry):
        self.hass, self.entry, self.runtime = hass, entry, entry.runtime_data
        self._lock = asyncio.Lock()
        self._unsubscribers = []
        self._state_unsubscribe = None
        self._state_entities = frozenset()
        self._delivered = {}
        self._lines = HandsetLines(self)
        self.line_capacity = self._lines.capacity
        self.line_inventory = self._lines.inventory
        self._task = None
        self._closed = False
        self._removed_origins, self._removed_devices = set(), set()
        self._deleted_accounts = set()
        self._dirty = False
        self._directory_devices = set()
        self._contact_source = None
        self._contact_digests = {}
        self._revision = 0
        self._directory_config = None
        self._directory_epoch = ""
        self._identity_retry_signature = None
        self._projected_source = None

    async def async_read_lines(self, *device_ids):
        """Refresh capacity before a selection even when the last update was manual."""
        async with self._lock:
            ids = device_ids or (self.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}).keys() | self._lines.observed.keys())
            if ids:
                await asyncio.gather(*(self._lines.read(identity) for identity in ids))

    def _owned(self):
        return (not self._closed and runtime_data(self.hass) is self.runtime
                and self.runtime.phone_provisioning is self)

    def is_removed(self, origin_entry_id, device_id):
        receipt = self.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}).get(device_id, {})
        return (origin_entry_id in self._removed_origins or device_id in self._removed_devices
                or device_id in self._deleted_accounts
                or ("endpoint_id" not in receipt and receipt.get("origin_entry_id") == origin_entry_id))

    @callback
    def configure_directory_service(self, config, *, epoch=""):
        """A temporary failure suppresses delivery; only admin disable sends false."""
        self._directory_config = config
        self._directory_epoch = epoch
        self.schedule()

    @callback
    def start(self):
        if self._unsubscribers or not self._owned():
            return
        self._unsubscribers = [
            self.hass.bus.async_listen(EVENT_SERVICE_REGISTERED, self._service_changed),
            self.hass.bus.async_listen(EVENT_SERVICE_REMOVED, self._service_changed),
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._device_changed),
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._entity_changed),
            async_dispatcher_connect(self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._entry_changed),
        ]
        if self.runtime.sip is not None:
            self._unsubscribers.append(self.runtime.sip.subscribe_state(self._call_changed))
        self._refresh_state_entities()
        self.schedule()

    @callback
    def _call_changed(self, snapshot):
        if str(snapshot.phase) == 'terminated':
            self.schedule()

    async def _async_reconcile_account_names(self):
        """Commit a deferred automatic name only through the account migration owner."""
        from ..configuration.managed_phones import CONF_MANAGED_PHONES
        from ..configuration.account_records import PhoneRouteConflict
        from ..configuration.account_issues import (
            async_sync_account_route_issue,
            async_sync_phone_identity_issue,
        )
        from ..configuration.account_issues import async_sync_managed_record_issues
        from ..configuration.sip_account_identity import async_migrate_account_identities, managed_account_name_updates, legacy_esphome_references

        legacy_records, invalid = {}, {}
        for hardware, raw in self.entry.data.get(CONF_MANAGED_PHONES, {}).items():
            try:
                phone = ManagedPhone(**{key: value for key, value in raw.items()
                    if key in ManagedPhone.__dataclass_fields__})
                if phone.device_id != hardware:
                    raise ValueError("The saved hardware association does not match the record")
                legacy_records[hardware] = raw
            except (AttributeError, TypeError, ValueError) as error:
                # The existing native Repair owns this retained record. A call
                # state update is not a request to retry corrupted payloads.
                invalid[hardware] = type(error).__name__
                continue
        ready = []
        for origin, device, old in legacy_esphome_references(self.hass, self.entry):
            native = runtime_for_entry(origin)
            if not connected(native):
                continue
            try:
                username = managed_device_username(native)
                membership = self.entry.data.get(CONF_ESPHOME_PHONE_MEMBERSHIPS, {}).get(old, {})
                normalize_phone_queues(membership.get('queues'))
            except (AttributeError, TypeError, ValueError) as error:
                invalid[device.id] = {'error': type(error).__name__, 'membership_reference': old}
                continue
            ready.append((origin.entry_id, device.id, old, username))
        legacy = bool(legacy_records or ready)
        async_sync_managed_record_issues(self.hass, self.entry, invalid)
        try:
            updates = managed_account_name_updates(self.hass, self.entry)
            renamed = any(data.get('username') != self.entry.subentries[identity].data.get('username')
                          for identity, data in updates.items())
            if not legacy and not updates:
                async_sync_phone_identity_issue(self.hass, self.entry)
                return True
            if self.runtime.sip is not None and any(session.live for session in self.runtime.sip.sessions.values()):
                return True
            # This is retry suppression within the existing entry owner, not
            # another migration version. Signaling state cannot change it.
            signature = hashlib.sha256(json.dumps({'legacy': legacy_records, 'ready': ready,
                'updates': updates, 'memberships': self.entry.data.get(CONF_ESPHOME_PHONE_MEMBERSHIPS, {}),
                'configuration': {key: row.as_dict() for key, row in self.entry.subentries.items()},
                'options': dict(self.entry.options)}, sort_keys=True).encode()).hexdigest()
            if signature == self._identity_retry_signature:
                return True
            self._identity_retry_signature = signature
            await async_migrate_account_identities(self.hass, self.entry, account_updates=updates)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(self.hass, self.entry, error)
            return True
        except (ValueError, TypeError, RuntimeError, OSError) as error:
            if (getattr(error, 'legacy', '') in {'active calls', 'concurrent account change'}
                    or getattr(error, 'active_call_id', '')):
                self._identity_retry_signature = None
            async_sync_phone_identity_issue(self.hass, self.entry, error)
            return True
        if not self._owned():
            return False
        async_sync_account_route_issue(self.hass, self.entry)
        async_sync_phone_identity_issue(self.hass, self.entry)
        self._refresh_accounts()
        self._refresh_state_entities()
        from homeassistant.config_entries import ConfigEntryState
        if renamed and self.entry.state is ConfigEntryState.LOADED:
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)
            return False
        return True

    @callback
    def _refresh_state_entities(self):
        """Rebind HA's entity index only when registry membership changes."""
        if not self._owned():
            return
        from ..configuration.sip_account_identity import legacy_esphome_references

        pending_devices = {device.id for _origin, device, _old in legacy_esphome_references(self.hass, self.entry)}
        legacy_roles = {"voip_extension", "voip_ring_groups", "voip_queues",
                        "voip_conference_groups", "voip_conference_ring"}
        entities = frozenset(entity.entity_id for entity in er.async_get(self.hass).entities.values()
                             if entity.platform == "esphome" and (entity_role(entity) == "voip_state"
                                 or entity.device_id in pending_devices and entity_role(entity) in legacy_roles))
        if entities == self._state_entities:
            return
        if self._state_unsubscribe is not None:
            self._state_unsubscribe()
            self._state_unsubscribe = None
        self._state_entities = entities
        if entities:
            self._state_unsubscribe = async_track_state_change_event(self.hass, entities, self._state_changed)

    @callback
    def schedule(self, *, directory_device=None):
        if directory_device:
            self._directory_devices.add(directory_device)
        else:
            self._revision += 1
            self._dirty = True
        if self._owned() and (self._task is None or self._task.done()):
            self._task = create_runtime_task(self.hass, self._run_pending())

    async def _run_pending(self):
        while (self._dirty or self._directory_devices) and self._owned():
            devices, self._directory_devices = self._directory_devices, set()
            if self._dirty:
                self._dirty = False
                await self.async_sync()
                continue
            async with self._lock:
                if not self._owned() or self._dirty:
                    continue
                rows = managed_account_subentries(self.entry)
                selected = {device: rows[device] for device in devices if device in rows}
                records = managed_records(self.entry, subentries=selected)
                await self._refresh_handsets(records, self.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}),
                                             configure=True)

    @callback
    def _service_changed(self, event):
        if event.data.get("domain") == "esphome":
            self._identity_retry_signature = None
            # ESPHome replaces the inventory before publishing service events.
            self._refresh_accounts()
            self.schedule()

    @callback
    def _state_changed(self, event):
        if not self._owned():
            return
        entity = er.async_get(self.hass).async_get(str(event.data.get("entity_id") or ""))
        if entity is not None and entity.platform == "esphome" and entity.entity_id in self._state_entities:
            old, new = event.data.get("old_state"), event.data.get("new_state")
            if ((old is None or old.state in {"unknown", "unavailable"})
                    and new is not None and new.state not in {"unknown", "unavailable"}):
                self._identity_retry_signature = None
            if old is None or new is None or old.state != new.state:
                self.schedule()

    @callback
    def _entity_changed(self, event):
        identity = str(event.data.get("entity_id") or "")
        entity = er.async_get(self.hass).async_get(identity)
        if (identity in self._state_entities or event.data.get("old_entity_id") in self._state_entities
                or (entity is not None and entity.platform == "esphome" and entity_role(entity) == "voip_state")):
            self._refresh_state_entities()
            self.schedule()

    @callback
    def _device_changed(self, event):
        device_id = event.data["device_id"]
        if event.data["action"] == "remove":
            if self._own_device(event.data["device"]["config_entry_id"], event.data["device"]["identifiers"]):
                return
            self._identity_retry_signature = None
            async_sync_esphome_endpoint_collision_issue(self.hass, device_id)
            async_sync_esphome_account_name_issue(self.hass, device_id)
            self._removed_devices.add(device_id)
            self._refresh_accounts()
        else:
            device = dr.async_get(self.hass).async_get(device_id)
            if device is not None and self._own_device(device.config_entry_id, device.identifiers):
                return
            self._identity_retry_signature = None
        self.schedule()

    def _own_device(self, config_entry_id, identifiers):
        """A PBX service or a phonebook contact must not interrupt ESPHome enrollment."""
        return config_entry_id == self.entry.entry_id or any(
            domain == DOMAIN and str(value).startswith(CONTACT_PREFIX) for domain, value, *_ in identifiers)

    @callback
    def _entry_changed(self, change, entry):
        if entry is self.entry and change is ConfigEntryChange.UPDATED:
            source = entry_configuration_signature(entry)
            if source is not None and source == self._projected_source:
                # Camera consent is not an enrollment input. Existing work
                # remains owned by its original trigger and revision.
                return
            self._identity_retry_signature = None
            self.schedule()
            rows = managed_account_subentries(entry)
            deleted = {device_id for device_id, receipt in entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}).items()
                       if "endpoint_id" in receipt and device_id not in rows}
            if deleted != self._deleted_accounts:
                self._deleted_accounts = deleted
                if deleted:
                    self._refresh_accounts()
                    self.schedule()
            return
        if entry.domain != "esphome":
            return
        if change is ConfigEntryChange.REMOVED:
            self._removed_origins.add(entry.entry_id)
            self._removed_devices.update(device.id for device in dr.async_entries_for_config_entry(
                dr.async_get(self.hass), entry.entry_id))
            self._refresh_accounts()
        self.schedule()

    def _refresh_accounts(self):
        if not self._owned():
            return
        from ..configuration.store import sip_accounts

        registrar = sip_registrar(self.hass)
        if registrar is not None:
            rows = managed_account_subentries(self.entry)
            revoked = {phone.username.casefold() for phone in managed_records(self.entry).values()
                       if (phone.device_id in self._removed_devices or phone.origin_entry_id in self._removed_origins)
                       and self._exclusive_account(phone, rows.get(phone.device_id))}
            accounts = [account for account in sip_accounts(self.hass)
                        if account.username.casefold() not in revoked]
            if {account.username.casefold(): account for account in accounts} != registrar.accounts:
                registrar.update_accounts(accounts)
            registrar.enabled = bool(transport_config(self.hass).get(CONF_REGISTRAR_ENABLED))

    def _owned_contacts(self, phone, *, legacy=False, line_id=MANAGED_ACCOUNT_ID):
        """Match the firmware's ha Contact, even when clients share a source address."""
        registrar = sip_registrar(self.hass)
        origin = self.hass.config_entries.async_get_entry(phone.origin_entry_id)
        address = connected_address(origin) or phone.api_host
        candidates = tuple(contact for contact in registrar.registered_contacts(phone.username)
                           if contact.source_host == address) if registrar is not None and address else ()
        from urllib.parse import unquote
        managed = tuple(contact for contact in candidates
                        if contact.user_agent.partition(" ")[0] == "ESPHome-VoIP-Stack"
                        and unquote((contact.advertised_contact_uri or contact.contact_uri).partition("@")[0]) == f"sip:esphome-{line_id}")
        if legacy and not managed and len(candidates) == 1 and not candidates[0].user_agent:
            return candidates
        return managed

    def _exclusive_account(self, phone, row):
        if row is None or not row.data.get('managed_exclusive', True) or row.data.get('ha_bindings'):
            return False
        from ..directory.account_runtime import account_has_ha_binding
        if account_has_ha_binding(self.hass, phone.endpoint_id):
            return False
        from ..configuration.physical_phone import account_physical_bindings

        if account_physical_bindings(self.entry, phone.endpoint_id):
            return False
        registrar = sip_registrar(self.hass)
        contacts = registrar.registered_contacts(phone.username) if registrar is not None else ()
        owned = {contact.flow_key for contact in self._owned_contacts(phone, legacy=True)}
        return all(contact.flow_key in owned for contact in contacts)

    def _unbind_hardware(self, phone, row):
        """Remove the native provision association while retaining a shared account."""
        self.hass.config_entries.async_update_subentry(
            self.entry, row, data=without_managed_hardware(row.data))
        self._release_hardware(phone, legacy=True)

    @callback
    def binding_changed(self, previous, line_id=MANAGED_ACCOUNT_ID):
        """Update hardware ownership before the asynchronous provision pass."""
        if previous is not None:
            self._release_hardware(previous, line_id=line_id)
        self.schedule()

    def _release_hardware(self, phone, *, legacy=False, line_id=MANAGED_ACCOUNT_ID):
        registrar = sip_registrar(self.hass)
        if registrar is not None:
            for contact in self._owned_contacts(phone, legacy=legacy, line_id=line_id):
                registrar.remove_contact(contact.flow_key)
        if line_id != MANAGED_ACCOUNT_ID:
            self._delivered.pop((phone.device_id, line_id), None)
            return
        endpoint = self.runtime.endpoints.get(phone.endpoint_id)
        if endpoint is not None:
            account_device = endpoint.account_device_id
            entities = er.async_get(self.hass)
            kept = frozenset(identity for identity in endpoint.entity_ids
                             if (entity := entities.async_get(identity)) is None or entity.device_id != phone.device_id)
            detached = self.runtime.endpoints.update(phone.endpoint_id, device_id=account_device,
                account_device_id='', entity_ids=kept)
            if detached.supports_ha_client:
                async_ensure_account_device(self.hass, self.entry, detached, self.runtime.endpoints)
        self._delivered.pop(phone.device_id, None)

    async def _reset_released_line(self, device_id, origin, mac, line_id=MANAGED_ACCOUNT_ID) -> bool:
        """Clear the released slot on the same handset, even if it was offline."""
        native = runtime_for_entry(origin)
        device = dr.async_get(self.hass).async_get(device_id)
        if (not connected(native) or device is None or device.disabled_by or origin.disabled_by
                or device.config_entry_id != origin.entry_id
                or not any(kind == dr.CONNECTION_NETWORK_MAC and normalize_mac(value) == mac
                           for kind, value in device.connections)
                or managed_phone_mode(self.hass, origin, device_id, mac) is not True):
            return False
        session = ProvisioningActions.capture(native)
        reset = session.by_name().get("reset_account")
        if reset is None or not session.current(origin):
            return False
        try:
            await session.execute(reset, {"account_id": line_id})
            if "get_sip_accounts" in session.by_name():
                self._lines.changed(device_id, line_id, "reset_account", {})
        except Exception as error:
            _LOGGER.warning("ESPHome line reset incomplete for %s (%s)", device_id, type(error).__name__)
            return False
        return (session.current(origin) and dr.async_get(self.hass).async_get(device_id) is device
                and managed_phone_mode(self.hass, origin, device_id, mac) is True)

    def _current(self, phone, actions, revision, line_id=MANAGED_ACCOUNT_ID):
        origin = self.hass.config_entries.async_get_entry(phone.origin_entry_id)
        device = dr.async_get(self.hass).async_get(phone.device_id)
        return (self._owned() and revision == self._revision
                and (not self.is_removed(phone.origin_entry_id, phone.device_id)
                     if line_id == MANAGED_ACCOUNT_ID else
                     (phone.origin_entry_id not in self._removed_origins and phone.device_id not in self._removed_devices))
                and origin is not None and actions.current(origin)
                and device is not None and origin.entry_id == device.config_entry_id
                and managed_phone_mode(self.hass, origin, phone.device_id, phone.mac) is True)

    def _new_username(self, native):
        from ..configuration.config_validation import entry_route_mappings, route_namespace_conflicts

        username = managed_device_username(native)
        existing = entry_route_mappings(self.entry, self.entry.data)
        if route_namespace_conflicts(candidate_username=username, existing=existing):
            raise ManagedNameError("esphome_account_name_collision", value=username)
        return username

    def _phone(self, origin, device, native, previous, *, account):
        info = device_info(native)
        if previous is not None and (previous.mac != normalize_mac(info.mac_address)
                                     or previous.origin_entry_id != origin.entry_id):
            raise ValueError("Managed physical ownership changed")
        name = (previous.display_name if previous else managed_device_username(native)).strip()
        endpoint_id = previous.endpoint_id if previous else managed_device_username(native)
        if previous is None:
            username = self._new_username(native)
        else:
            username = previous.username
        if not name or len(name.encode()) > 1024 or any(ord(char) < 32 or ord(char) == 127 for char in name):
            raise ValueError("Display name exceeds the native phone contract")
        phone = ManagedPhone(device_id=device.id, origin_entry_id=origin.entry_id,
            mac=normalize_mac(info.mac_address), password=previous.password if previous else generate_password(),
            username=username, endpoint_id=endpoint_id,
            display_name=name, route_id=slugify_route_id(info.name), api_host=str(origin.data.get("host") or ""),
            extension=previous.extension if previous else "", ring_group=previous.ring_group if previous else "",
            queues=previous.queues if previous else (),
            conference_group=previous.conference_group if previous else "",
            conference_ring=previous.conference_ring if previous else False,
            active=bool(account.data.get("enabled", True)) if account is not None else True)
        return phone

    def _sync_account_device(self, phone, row):
        """Attach the SIP service to its subentry and preserve the transport device ID."""
        registry = self.runtime.endpoints
        registry.subentry_ids[phone.endpoint_id] = row.subentry_id
        devices = dr.async_get(self.hass)
        existing = devices.async_get_device_by_identifier(('voip_stack', 'phone_endpoint:' + phone.endpoint_id), self.entry.entry_id)
        if existing is not None and existing.config_subentry_id != row.subentry_id:
            devices.async_update_device(existing.id, new_config_subentry_id=row.subentry_id)
        device = devices.async_get_or_create(
            config_entry_id=self.entry.entry_id, config_subentry_id=row.subentry_id,
            **account_device_fields(phone.endpoint_id, phone.display_name or phone.username,
                                  hardware_device_id=phone.device_id),
        )
        endpoint = registry.get(phone.endpoint_id)
        if (endpoint is not None and endpoint.kind is EndpointKind.SIP_ACCOUNT
                and endpoint.device_id in ("", device.id, phone.device_id)
                and (endpoint.device_id != phone.device_id or endpoint.account_device_id != device.id)):
            registry.update(phone.endpoint_id, device_id=phone.device_id, account_device_id=device.id)

    async def async_sync(self):
        async with self._lock:
            if not self._owned():
                return
            revision = self._revision
            if not await self._async_reconcile_account_names():
                return
            if not self._owned() or revision != self._revision:
                return
            rows = managed_account_subentries(self.entry)
            records = managed_records(self.entry, subentries=rows)
            from ..configuration.sip_account_identity import legacy_esphome_references
            pending_legacy = set(self.entry.data.get('managed_esphome_phones', {}))
            pending_legacy.update(device.id for _origin, device, _old in legacy_esphome_references(self.hass, self.entry))
            devices = dr.async_get(self.hass)
            # A newly created SIP account may claim a formerly released line.
            # Only committed subentries can re-enable automatic delivery.
            for device_id, phone in records.items():
                receipt = self.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {}).get(device_id)
                if receipt is None or ("endpoint_id" not in receipt
                        and receipt.get("origin_entry_id") == phone.origin_entry_id
                        and receipt.get("release_mac", phone.mac) == phone.mac):
                    save_managed_account(self.hass, self.entry, phone, row=rows[device_id])
            saved_receipts = self.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {})
            receipts = dict(saved_receipts)
            changed = False
            for device_id, receipt in saved_receipts.items():
                origin_id = receipt["origin_entry_id"]
                device = devices.async_get(device_id)
                origin = self.hass.config_entries.async_get_entry(origin_id)
                owner_gone = (origin is None or origin_id in self._removed_origins or device is None
                              or device.config_entry_id != origin_id or device_id in self._removed_devices)
                phone = records.get(device_id)
                if owner_gone or device_id not in rows:
                    if owner_gone and phone is not None and device_id in rows and not self._exclusive_account(phone, rows[device_id]):
                        self._unbind_hardware(phone, rows.pop(device_id))
                        records.pop(device_id, None)
                        receipts.pop(device_id, None)
                        changed = True
                        continue
                    if endpoint_id := receipt.get("endpoint_id"):
                        endpoint = self.runtime.endpoints.get(endpoint_id)
                        username = getattr(phone or endpoint, "username", "")
                        await self._drain_endpoint(endpoint_id, username)
                        if not self._owned() or revision != self._revision:
                            return
                    # Mailbox cleanup can update the account and restart this
                    # pass. Drop its persisted and runtime identities together
                    # so a retry cannot re-create the retiring phone's entities.
                    if owner_gone:
                        receipts.pop(device_id)
                        if row := rows.get(device_id):
                            self.hass.config_entries.async_remove_subentry(self.entry, row.subentry_id)
                        records.pop(device_id, None)
                    if endpoint_id:
                        self._forget_endpoint(endpoint_id)
                        async_sync_esphome_account_name_issue(self.hass, device_id)
                        self._delivered.pop(device_id, None)
                        changed = True
                    if not owner_gone:
                        # Only a deleted account or an explicit detach may clear
                        # credentials. An old suppression record alone never can.
                        released = dict(receipt)
                        released.pop("select_ha", None)
                        if released.pop("endpoint_id", None):
                            macs = [normalize_mac(value) for kind, value in device.connections
                                    if kind == dr.CONNECTION_NETWORK_MAC]
                            if len(macs) == 1:
                                released.setdefault("release_mac", macs[0])
                        receipts[device_id] = released
                elif phone is not None:
                    self._sync_account_device(phone, rows[device_id])
                    mode = managed_phone_mode(self.hass, origin, device_id, phone.mac)
                    from ..configuration.account_issues import async_sync_esphome_account_setup_issue
                    async_sync_esphome_account_setup_issue(self.hass, self.entry, device_id, capability=mode)
                    if phone.active and mode is False:
                        async_sync_esphome_account_name_issue(self.hass, device_id)
                        records[device_id] = replace(phone, active=False)
                        save_managed_account(self.hass, self.entry, records[device_id], row=rows[device_id])
                        self._delivered.pop(device_id, None)
                        changed = True
                # The previous account may have been detached while offline
                # and a new one assigned before this device reconnected.
                pending = receipts.get(device_id)
                if pending and (mac := pending.get("release_mac")):
                    if "endpoint_id" in pending and (phone is None or phone.mac != mac
                            or phone.origin_entry_id != origin_id or phone.endpoint_id != pending["endpoint_id"]):
                        continue
                    if not self._owned() or revision != self._revision:
                        return
                    cleared = await self._reset_released_line(device_id, origin, mac)
                    if not self._owned() or revision != self._revision:
                        return
                    if cleared:
                        if pending.get("reenroll"):
                            receipts.pop(device_id)
                        else:
                            confirmed = dict(pending)
                            confirmed.pop("release_mac")
                            receipts[device_id] = confirmed
            if receipts != saved_receipts:
                self.hass.config_entries.async_update_entry(self.entry,
                    data={**self.entry.data, CONF_ESPHOME_ENROLLMENTS: receipts})
            # Legacy direct phones also use the same permanent-removal owner.
            for device_id in self._removed_devices:
                endpoint = self.runtime.endpoints.by_device_id(device_id)
                if endpoint is not None and endpoint.kind is EndpointKind.ESPHOME and endpoint.device_id == device_id:
                    await self._drain_endpoint(endpoint.endpoint_id, endpoint.username)
                    if not self._owned() or revision != self._revision:
                        return
                    self._forget_endpoint(endpoint.endpoint_id)
                    changed = True
            from ..configuration.store import sip_account_dicts
            logins = {str(account.get("username") or account.get("id") or "").casefold()
                      for account in sip_account_dicts(self.hass)}
            mac_owners = {}
            for phone in records.values():
                mac_owners.setdefault(phone.mac, set()).add(phone.device_id)
            deliveries = []
            for origin in self.hass.config_entries.async_entries("esphome"):
                if origin.entry_id in self._removed_origins:
                    continue
                native = runtime_for_entry(origin)
                if not connected(native):
                    continue
                for device in dr.async_entries_for_config_entry(devices, origin.entry_id):
                    if self.is_removed(origin.entry_id, device.id) or receipts.get(device.id, {}).get("release_mac"):
                        continue
                    if device.id in pending_legacy and device.id not in rows:
                        continue
                    if device.id in rows or any(entity_role(row) == "voip_state"
                            for row in er.async_entries_for_device(er.async_get(self.hass), device.id)):
                        from ..diagnostics.provisioning_issues import async_sync_esphome_action_issue
                        async_sync_esphome_action_issue(self.hass, {"device_id": device.id,
                            "origin_entry_id": origin.entry_id, "name": device.name_by_user or device.name})
                    modes = {managed_phone_mode(self.hass, origin, device.id, mac)
                             for kind, mac in device.connections if kind == dr.CONNECTION_NETWORK_MAC}
                    if True not in modes:
                        if (False in modes and device.id not in receipts and
                                "get_sip_accounts" in ProvisioningActions.capture(native).by_name()):
                            self._lines.observed[device.id] = origin.entry_id
                        if False in modes:
                            async_sync_esphome_account_name_issue(self.hass, device.id)
                        continue
                    try:
                        previous = records.get(device.id)
                        owner = rows.get(device.id)
                        phone = self._phone(origin, device, native, previous, account=owner)
                        async_sync_esphome_account_name_issue(self.hass, device.id)
                        if mac_owners.get(phone.mac, set()) - {phone.device_id}:
                            raise ValueError("MAC is already owned")
                        if previous is None and phone.username.casefold() in logins:
                            raise EndpointCollisionError(field="username", value=phone.username,
                                endpoint_id=phone.endpoint_id, conflicting_endpoint_id="configured SIP account")
                        registry = self.runtime.endpoints
                        old = registry.get(phone.endpoint_id)
                        if old is not None and (old.username != phone.username or old.device_id != phone.device_id):
                            raise EndpointCollisionError(field='endpoint_id', value=phone.endpoint_id,
                                endpoint_id=phone.endpoint_id, conflicting_endpoint_id=old.endpoint_id)
                        proposed = {**(phone_subentry_data(owner) if owner is not None else {}),
                            **phone.record(), "kind": EndpointKind.SIP_ACCOUNT.value,
                            "name": owner.data.get("name") if owner is not None else phone.display_name}
                        if phone != previous or old is None:
                            registry.validate(endpoint_from_data(self.entry, proposed), replacing_endpoint_id=phone.endpoint_id)
                        changed |= previous != phone or old is None
                        records[device.id] = phone
                        if phone != previous:
                            rows[device.id] = save_managed_account(self.hass, self.entry, phone,
                                username_source='esphome' if previous is None else None, row=owner)
                        logins.add(phone.username.casefold())
                        mac_owners.setdefault(phone.mac, set()).add(phone.device_id)
                        registry.subentry_ids[phone.endpoint_id] = rows[device.id].subentry_id
                        async_sync_esphome_endpoint_collision_issue(self.hass, device.id)
                        deliveries.append((phone, native, phone != previous or old is None))
                    except ManagedNameError as error:
                        async_sync_esphome_account_name_issue(self.hass, device.id,
                            name=device.name_by_user or device.name or origin.title, error=error)
                    except EndpointCollisionError as error:
                        async_sync_esphome_endpoint_collision_issue(self.hass, device.id,
                            name=device.name_by_user or device.name or origin.title, error=error)
                    except Exception as error:
                        # Third-party RPC errors may contain secret parameters.
                        _LOGGER.warning("Phone provisioning incomplete for %s (%s)", device.id, type(error).__name__)
            if not self._owned() or revision != self._revision:
                return
            # Use the same complete persisted-input guard as configuration
            # application; unknown inputs remain conservative.
            source = entry_configuration_signature(self.entry)
            source_changed = source is None or source != self._projected_source
            # Admit the complete batch before the first credential RPC can yield.
            if changed or source_changed:
                sync_registry_from_entry(self.hass, self.entry)
                self._projected_source = source
            self._refresh_accounts()
            for phone, native, account_changed in deliveries:
                try:
                    if account_changed:
                        self._sync_account_device(phone, rows[phone.device_id])
                    if not await self._deliver(phone, native):
                        return
                    if not self._owned() or revision != self._revision:
                        return
                except Exception as error:
                    _LOGGER.warning("Phone provisioning incomplete for %s (%s)", phone.device_id, type(error).__name__)
            if not self._owned() or revision != self._revision:
                return
            await self._lines.sync(revision)
            if not self._owned() or revision != self._revision:
                return
            if self._removed_devices:
                # HA restores the device ID when the same ESP is added again.
                # Keep it fenced until the old account, endpoint and memberships
                # have been purged. The removed config entry stays revoked.
                restored = any(
                    (device := devices.async_get(device_id)) is not None
                    and device.config_entry_id not in self._removed_origins
                    for device_id in self._removed_devices
                )
                self._removed_devices.clear()
                if restored:
                    self.schedule()
            if changed and self._owned():
                from ..runtime.phonebook import async_refresh_directory
                await async_refresh_directory(self.hass)
            # Refresh only after the canonical composition has committed. The
            # action phase above may have enrolled or renamed the first phone.
            await self._refresh_handsets(records, receipts)

    async def _refresh_handsets(self, records, receipts, *, configure=False):
        for phone in records.values():
            origin = self.hass.config_entries.async_get_entry(phone.origin_entry_id)
            native = runtime_for_entry(origin)
            if phone.active and native is not None and not receipts.get(phone.device_id, {}).get("release_mac"):
                # The first personal layout can switch this device to the ESP LDAP view.
                if configure and not await self._deliver(phone, native):
                    continue
                await self._deliver_directory_refresh(phone, native)

    def _active_line_actions(self, phone, host, port, receipt, line_id):
        account = ("set_account", dict(account_id=line_id, registrar=host, port=port,
            domain=host, username=phone.username, password=phone.password, auth_username=phone.username,
            proxy="", proxy_port=5060, transport="auto", expires=3600, persist=True))
        if line_id != MANAGED_ACCOUNT_ID:
            return [account, ("register_account", {"account_id": line_id})]
        actions = [("set_ha_display_name", {"name": phone.display_name.encode()[:64].decode('utf-8', 'ignore')}),
                   account, (REGISTER_HA_ACCOUNT, {})]
        directory_data = self._directory_data(host, phone.endpoint_id)
        if directory_data is not None:
            actions.append(("configure_directory", directory_data))
        # reset_account leaves direct dialing selected. The phone can select
        # ha again only after its own REGISTER has completed. Directory refresh
        # already schedules this sync when the handset answers OPTIONS.
        if (receipt.get("select_ha") and receipt.get("endpoint_id") == phone.endpoint_id
                and any(contact.capabilities_fresh for contact in self._owned_contacts(phone))):
            actions.append(("select_line", {"line": MANAGED_ACCOUNT_ID}))
        return actions

    async def _deliver(self, phone, native, *, line_id=MANAGED_ACCOUNT_ID):
        """Return whether the captured API owner still owns this sync operation."""
        revision, session = self._revision, ProvisioningActions.capture(native)
        if not self._current(phone, session, revision, line_id):
            return False
        key = phone.device_id if line_id == MANAGED_ACCOUNT_ID else (phone.device_id, line_id)
        register = REGISTER_HA_ACCOUNT if line_id == MANAGED_ACCOUNT_ID else "register_account"
        previous_scope, delivered = self._delivered.get(key, (None, {}))
        if not session.same_owner(previous_scope):
            delivered = {}
        receipts = self.entry.data.get(CONF_ESPHOME_ENROLLMENTS, {})
        receipt = receipts.get(phone.device_id, {})
        if phone.active:
            cfg = transport_config(self.hass)
            host = cfg.get("advertise_host") or await network.async_get_source_ip(self.hass, target_ip=phone.api_host)
            if not self._current(phone, session, revision, line_id):
                return False
            if line_id != MANAGED_ACCOUNT_ID and not self._lines.applying(phone.device_id, line_id):
                observed = next((row for row in self.line_inventory.get(phone.device_id) or ()
                                 if row["id"] == line_id), None)
                if (observed is None or observed["username"] != phone.username
                        or observed["registrar"] != host):
                    delivered.pop("set_account", None)
            actions = self._active_line_actions(phone, host, int(cfg["sip_port"]), receipt, line_id)
            delivered.pop("unregister_account", None)
        else:
            # A disabled account stays assigned. Suspend only its managed line,
            # and always register afresh when enabled, even on older firmware.
            delivered.pop(register, None)
            actions = [("unregister_account", {"account_id": line_id})]
        by_name = session.by_name()
        for action, data in actions:
            if not self._current(phone, session, revision, line_id):
                return False
            if action not in by_name:
                continue
            signature = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).digest()
            if delivered.get(action) == signature:
                continue
            if action == "set_account":
                delivered.pop(register, None)
            await session.execute(by_name[action], data)
            if "get_sip_accounts" in by_name and action in ("set_account", "unregister_account", "select_line"):
                self._lines.changed(phone.device_id, line_id, action, data)
            if not self._current(phone, session, revision, line_id):
                return False
            delivered[action] = signature
            self._delivered[key] = (session, delivered)
            if action == "select_line":
                # Do not override a later manual line choice on reconnect.
                confirmed = dict(receipt)
                confirmed.pop("select_ha")
                self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data,
                    CONF_ESPHOME_ENROLLMENTS: {**receipts, phone.device_id: confirmed}})
        return True

    def _directory_accounts(self, endpoint_id):
        from ..configuration.destination_visibility import viewer_id
        from ..configuration.managed_phones import additional_accounts, bound_handset

        viewer = viewer_id(self.entry, endpoint_id)
        account = self.entry.subentries.get(viewer) if viewer else None
        device = bound_handset(account.data) if account else None
        extra = additional_accounts(self.entry, device) if device else {}
        return (viewer, *(row.subentry_id for row in extra.values()))

    def _directory_data(self, host, endpoint_id):
        config = self._directory_config
        if config is None:
            return None
        # Retain the old bind DN unless shared address books require an ESP view.
        # Binding an ordinary desk phone to this same SIP account stays unlimited.
        book = getattr(self.runtime.directory, "contact_book", None)
        # A desk phone on the same account can still browse the entire directory.
        personal = book is not None and (book.shared() or book.has_personal_contacts() or book.has_line_groups())
        managed = self.runtime.directory is not None and any(
            row.visible_to or row.metadata.get("quick_dial") is False
            for row in self.runtime.directory.snapshot())
        quick = getattr(getattr(self.runtime, "contacts", None), "quick", None)
        ordered = quick and any(quick.get(owner) is not None for owner in self._directory_accounts(endpoint_id))
        scope = "espbooks" if personal or managed or ordered else "accounts"
        return dict(server=host, port=config["ldap_port"], base_dn=config["base_dn"],
            bind_dn=f"uid={{username}},ou={scope},{config['base_dn']}",
            account_id=MANAGED_ACCOUNT_ID, tls=config["tls"], enabled=config["enabled"])

    def _contact_signature(self, directory, endpoint_id):
        """What the contact book shows an ESP, so book-only changes reach it."""
        from ...pbx.contacts.book import DEFAULT_ESP_RESERVE
        from ..contacts.projection import shared_set_signature
        from ..contacts.quick import token

        store = getattr(self.runtime, "contacts", None)
        reserve = store.settings().esp_reserve if store is not None else DEFAULT_ESP_RESERVE
        quick = getattr(store, "quick", None)
        book = directory.contact_book
        source = directory, directory.contact_generation, reserve
        if self._contact_source != source:
            self._contact_source = source
            self._contact_digests.clear()

        def signature(owner):
            # Reordering changes only the revision. The book generation invalidates shared defaults.
            revision = quick.revision(owner) if quick else ""
            layout = quick.layout(owner) if quick else None
            linked = owner and quick and book and book.linked_favorites
            selected = shared = membership = None
            if layout is None and not linked:
                if "" not in self._contact_digests:
                    self._contact_digests[""] = (None, shared_set_signature(book, reserve))
                shared = self._contact_digests[""][1]
                if not owner or not book or not book.has_personal_contacts():
                    return owner, shared, revision
            elif layout is not None:
                membership = token(*sorted(layout.added), "", *sorted(layout.excluded))
            cached = self._contact_digests.get(owner)
            if cached is None or cached[0] != membership:
                ordered = None
                if layout is not None or linked:
                    from ..configuration.quick_contacts import esp_quick_items

                    ordered = esp_quick_items(self.hass, owner)
                    if ordered is not None:
                        selected = {r["key"] for r in ordered}
                digest = shared_set_signature(book, reserve, owner, selected=selected, shared=shared)
                if linked and ordered is not None:
                    digest = token(digest, *(item["key"] for item in ordered))
                self._contact_digests[owner] = cached = membership, digest
            return owner, cached[1], revision

        return tuple(signature(viewer) for viewer in self._directory_accounts(endpoint_id))

    async def _deliver_directory_refresh(self, phone, native):
        revision, session = self._revision, ProvisioningActions.capture(native)
        if not self._current(phone, session, revision):
            return
        by_name = session.by_name()
        if not {"configure_directory", "refresh_ldap_directory"} <= by_name.keys():
            return  # A manually configured provider is not managed by HA.
        previous_scope, delivered = self._delivered.get(phone.device_id, (None, {}))
        if not session.same_owner(previous_scope):
            return  # The configuration phase must reach this API owner first.
        cfg = transport_config(self.hass)
        host = cfg.get("advertise_host") or await network.async_get_source_ip(self.hass, target_ip=phone.api_host)
        if not self._current(phone, session, revision):
            return
        data = self._directory_data(host, phone.endpoint_id)
        if data is None or delivered.get("configure_directory") != hashlib.sha256(json.dumps(data, sort_keys=True).encode()).digest():
            return
        directory = self.runtime.directory
        if (self._directory_config is not None and self._directory_config["enabled"]
                and directory is not None and not directory.closed and "refresh_ldap_directory" in by_name):
            generation = directory.generation
            contacts = self._contact_signature(directory, phone.endpoint_id)
            signature = hashlib.sha256(f"{self._directory_epoch}:{generation}:{contacts}".encode()).digest()
            if delivered.get("refresh_ldap_directory") != signature and self._current(phone, session, revision):
                await session.execute(by_name["refresh_ldap_directory"], {})
                if (self._current(phone, session, revision)
                        and self.runtime.directory is directory and directory.generation == generation and not directory.closed
                        and self._contact_signature(directory, phone.endpoint_id) == contacts):
                    delivered["refresh_ldap_directory"] = signature
                    self._delivered[phone.device_id] = (session, delivered)

    async def _drain_endpoint(self, endpoint_id, username):
        from ..sip.endpoint_termination import EndpointTerminationHandler
        from ..media.mailbox import async_remove_mailbox

        owner = self.runtime.sip
        if owner is not None:
            for session in tuple(owner.sessions.values()):
                if (endpoint_id in session.endpoint_claims
                        or any(leg.endpoint_id == endpoint_id for leg in session.legs.values())):
                    await EndpointTerminationHandler(self.hass).terminate_reason(session.call_id, TerminalReason.PHONE_REMOVED)
                    if not self._owned():
                        return
            for key, task in tuple(self.runtime.capability_probes.items()):
                if key[0] == username.casefold():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    self.runtime.capability_probes.pop(key, None)
            methods = _integration_services(self.hass).get("sip_application")
            if methods is not None:
                await methods.async_revoke_account(username)
            if self.runtime.ldap_server is not None:
                await self.runtime.ldap_server.async_revoke_endpoint(endpoint_id, username=username)
            if not self._owned():
                return
            await async_remove_mailbox(self.hass, endpoint_id)
            if not self._owned():
                return
            archive = _integration_services(self.hass).get("media_archive")
            if archive is not None:
                for message in tuple(archive.list(endpoint_id, kind="recording")):
                    await archive.delete(message["id"], endpoint_id)

    @callback
    def _forget_endpoint(self, endpoint_id):
        self.runtime.endpoints.subentry_ids.pop(endpoint_id, None)
        if self.runtime.endpoints.get(endpoint_id) is not None:
            self.runtime.endpoints.remove(endpoint_id)
        if self.runtime.directory is not None:
            self.runtime.directory.remove(endpoint_id)

    async def async_close(self):
        self._closed = True
        self._lines.close()
        self._revision += 1
        if self._state_unsubscribe is not None:
            self._state_unsubscribe()
            self._state_unsubscribe = None
        self._state_entities = frozenset()
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()
        if self._task is not None and self._task is not asyncio.current_task() and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        async with self._lock:
            self._delivered.clear()
            self._contact_digests.clear()
            self._contact_source = None
