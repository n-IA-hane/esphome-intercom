# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Live config-entry and canonical phonebook synchronization."""

from __future__ import annotations

import logging
from collections.abc import Coroutine
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant


from ..configuration.const import CONF_PHONEBOOK_CONTACTS, CONF_SIP_ACCOUNTS, CONF_REGISTRAR_ENABLED
from ..configuration.phone_config import (
    CONF_ESPHOME_PHONE_POLICIES,
    CONF_PHONE_KIND,
    CONF_PHONE_SEND_VIDEO,
    sync_registry_from_entry,
)
from ..configuration.account_records import phone_subentries, phone_endpoint_id, phone_subentry_data
from ..configuration.change_signature import entry_configuration_signature
from ..configuration.assist_profiles import ASSIST_LIMIT, profiles
from ...pbx.account.phone_endpoint import EndpointKind
from ..runtime.ports import PhonebookRuntimePort
from ..runtime.phonebook import async_refresh_directory
from ..runtime.entry import runtime_data, sip_registrar
from ...pbx.plan.trunk_policy import EXTERNAL_CALL_BLOCKED_ENDPOINTS
from ..configuration.store import sip_accounts
from ..presentation.browser_phone_runtime import (
    _async_load_browser_phone_store,
    _publish_account_state,
)


_LOGGER = logging.getLogger(__name__)


async def async_initialize_directory(coordinator: PhonebookRuntimePort) -> None:
    """Initialize the directory once; its coordinator owns subsequent updates."""
    if not coordinator.closed:
        await coordinator.async_refresh(deliver=True)


def entry_runtime_signature(entry: ConfigEntry) -> dict:
    """Return parent-entry fields whose mutation requires a transport reload."""

    return {
        key: value
        for key, value in entry.data.items()
        if key not in {
            CONF_PHONEBOOK_CONTACTS, CONF_SIP_ACCOUNTS,
            EXTERNAL_CALL_BLOCKED_ENDPOINTS, CONF_ESPHOME_PHONE_POLICIES,
            "default_trunk_id", "default_ringing_timeout", "max_dialog_subscription_expires", "service_timeouts",
            "esphome_mailboxes", "voicemail", "parking",
            "voicemail_own_code", "voicemail_login_code", "voicemail_deposit_prefix",
            "queue_login_code", "queue_pause_code",
            "managed_esphome_phones", "esphome_sip_enrollments",
            "esphome_phone_memberships",
            "phone_services",
            "phone_provisioning",
            ASSIST_LIMIT,
            "group_membership_version", "conference_membership_version", "legacy_phone_references", CONF_REGISTRAR_ENABLED,
        }
    }


def entry_phone_signature(entry: ConfigEntry) -> tuple:
    """Return an equality-stable snapshot of native logical-phone subentries."""

    return tuple(
        (subentry.subentry_id, subentry.title, phone_subentry_data(subentry))
        for subentry in sorted(
            phone_subentries(entry), key=lambda item: item.subentry_id
        )
    )


def _only_browser_camera_send_changed(previous: tuple, current: tuple) -> bool:
    """Camera transmission intent does not change the public directory."""
    if len(previous) != len(current):
        return False
    changed = False
    for (old_id, old_title, old), (new_id, new_title, new) in zip(previous, current):
        if (old_id, old_title) != (new_id, new_title):
            return False
        if old == new:
            continue
        if old.get(CONF_PHONE_KIND) not in {EndpointKind.BROWSER.value, EndpointKind.SIP_ACCOUNT.value}:
            return False
        if (
            {key: value for key, value in old.items() if key != CONF_PHONE_SEND_VIDEO}
            != {key: value for key, value in new.items() if key != CONF_PHONE_SEND_VIDEO}
        ):
            return False
        changed = True
    return changed


def async_config_entry_updated(hass: HomeAssistant, entry: ConfigEntry) -> Coroutine[Any, Any, None]:
    """Mark the notification before HA schedules its serialized coroutine."""
    runtime = runtime_data(hass)
    if runtime is not None:
        runtime.entry_update_revision += 1
        revision = runtime.entry_update_revision
        if runtime.entry_update_lock.locked():
            runtime.entry_configuration_signature = None
    else:
        revision = 0
    return _async_config_entry_updated(hass, entry, runtime, revision)


async def _async_config_entry_updated(hass, entry, runtime, revision):
    if runtime is None:
        return
    async with runtime.entry_update_lock:
        if runtime_data(hass) is not runtime:
            return
        signature = entry_configuration_signature(entry)
        phones = entry_phone_signature(entry)
        previous = runtime.entry_phone_signature
        camera_only = (signature is not None and signature == runtime.entry_configuration_signature
            and getattr(entry, "runtime_data", None) is runtime
            and revision == runtime.entry_update_revision and previous is not None
            and _only_browser_camera_send_changed(previous, phones))
        targets = []
        if camera_only:
            for old, current in zip(previous, phones, strict=True):
                if old == current:
                    continue
                data = current[2]
                endpoint = runtime.endpoints.get(str(data.get("endpoint_id") or ""))
                if (endpoint is None or not endpoint.supports_ha_client
                        or type(data.get(CONF_PHONE_SEND_VIDEO)) is not bool):
                    camera_only = False
                    break
                targets.append((endpoint.endpoint_id, data))
        if camera_only:
            runtime.entry_configuration_signature = None
            for endpoint_id, data in targets:
                runtime.endpoints.update(endpoint_id, send_video=data[CONF_PHONE_SEND_VIDEO])
                await _async_load_browser_phone_store(hass, entry, endpoint_id=endpoint_id, endpoint_data=data)
                if (runtime_data(hass) is not runtime or getattr(entry, "runtime_data", None) is not runtime
                        or revision != runtime.entry_update_revision
                        or entry_configuration_signature(entry) != signature
                        or entry_phone_signature(entry) != phones):
                    return
                _publish_account_state(hass, endpoint_id=endpoint_id)
            if (runtime_data(hass) is not runtime or getattr(entry, "runtime_data", None) is not runtime
                    or revision != runtime.entry_update_revision
                    or entry_configuration_signature(entry) != signature
                    or entry_phone_signature(entry) != phones):
                return
            runtime.entry_phone_signature = phones
            runtime.entry_phone_records.update({endpoint_id: dict(data) for endpoint_id, data in targets})
            if (runtime_data(hass) is runtime and getattr(entry, "runtime_data", None) is runtime
                    and revision == runtime.entry_update_revision
                    and entry_configuration_signature(entry) == signature
                    and entry_phone_signature(entry) == phones):
                runtime.entry_configuration_signature = signature
            return
        phone_projection_required = runtime.entry_configuration_signature is None
        runtime.entry_configuration_signature = None
        ledger_fields = ("entry_runtime_signature", "entry_phone_signature", "entry_phone_records",
            "entry_contacts_signature", "entry_assist_signature", "entry_group_records", "entry_paging_records", "entry_membership_signature")
        previous_ledger = {name: getattr(runtime, name) for name in ledger_fields}
        try:
            await _async_apply_full_config_update(hass, entry, phone_projection_required=phone_projection_required)
        except BaseException:
            for name, value in previous_ledger.items():
                setattr(runtime, name, value)
            raise
        if (runtime_data(hass) is runtime and getattr(entry, "runtime_data", None) is runtime
                and revision == runtime.entry_update_revision
                and signature is not None and entry_configuration_signature(entry) == signature
                and runtime.entry_runtime_signature == entry_runtime_signature(entry)
                and runtime.entry_phone_signature == entry_phone_signature(entry)):
            runtime.entry_configuration_signature = signature


async def _async_apply_full_config_update(hass: HomeAssistant, entry: ConfigEntry, *, phone_projection_required=False) -> None:
    """Apply native config/subentry changes as soon as HA persists them."""

    runtime = runtime_data(hass)
    if runtime is None:
        return
    from ..configuration.account_removal import deleted_accounts, retire_account_references
    from ..configuration.destination_visibility import prune_directory_accounts
    from ..configuration.group_config import async_apply_group_updates, group_records, membership_signature
    from ..configuration.paging_config import paging_group_configs
    from ..media.mailbox import async_remove_mailbox

    async with runtime.group_update_lock:
        removed = deleted_accounts(entry, runtime.entry_phone_signature)
        retire_account_references(hass, entry, removed)
        await async_apply_group_updates(hass, entry, runtime.entry_group_records)
        prune_directory_accounts(entry)
        groups_now = group_records(entry)
        groups_changed = groups_now != runtime.entry_group_records
        runtime.entry_group_records = groups_now
        paging_now = paging_group_configs(entry)
        memberships_now = membership_signature(hass, entry)
        groups_changed = (groups_changed or paging_now != runtime.entry_paging_records
                          or (runtime.entry_membership_signature is not None
                              and memberships_now != runtime.entry_membership_signature))
        runtime.entry_paging_records = paging_now
        runtime.entry_membership_signature = memberships_now
        if runtime.queues is not None:
            runtime.queues.refresh()
            if removed:
                runtime.queues.forget_accounts(set(removed))
    if runtime.ha_bindings is not None:
        if removed:
            await runtime.ha_bindings.async_forget_accounts(set(removed))
        runtime.ha_bindings.refresh_config()
    # Finish explicit removals before any transport reload can discard the
    # previous ownership snapshot. A replacement must keep its own mailbox.
    for endpoint_id in removed:
        if endpoint_id in deleted_accounts(entry, runtime.entry_phone_signature):
            await async_remove_mailbox(hass, endpoint_id)
    from ..configuration.account_policy import apply_external_call_policy
    apply_external_call_policy(runtime, entry)
    from ..configuration.config import entry_transport_config
    runtime.transport_config["default_ringing_timeout"] = entry.data.get("default_ringing_timeout")
    transport_config = entry_transport_config(entry)
    runtime.transport_config["max_dialog_subscription_expires"] = transport_config["max_dialog_subscription_expires"]
    registrar_enabled = bool(transport_config.get(CONF_REGISTRAR_ENABLED))
    runtime.transport_config[CONF_REGISTRAR_ENABLED] = registrar_enabled
    if registrar := sip_registrar(hass):
        registrar.enabled = registrar_enabled
    runtime_signature = entry_runtime_signature(entry)
    from ..configuration.contact_config import contact_dicts

    previous_runtime = runtime.entry_runtime_signature

    if previous_runtime is not None and previous_runtime != runtime_signature:
        await hass.config_entries.async_reload(entry.entry_id)
        return

    # Address books apply in place: no reload, so SIP transports keep running.
    from ..contacts.sync import async_apply_address_book_update
    await async_apply_address_book_update(hass, entry, runtime)

    from ..diagnostics.configuration_issues import async_sync_pbx_configuration_issues
    async_sync_pbx_configuration_issues(hass)
    from .parking import compose_parking
    compose_parking(hass, runtime)
    from ..sip.trunk_runtime import async_reconcile_trunks
    await async_reconcile_trunks(hass, entry)
    from ..device.phone_services import async_reconcile_phone_services
    await async_reconcile_phone_services(hass, entry)

    # Other configuration writers may have completed while integrations were
    # reconciling. Their canonical subentries, not the old projection, win.
    phone_signature = entry_phone_signature(entry)
    contacts_signature = tuple(contact_dicts(entry))
    assist_signature = tuple(profiles(entry))
    assistants_changed = assist_signature != runtime.entry_assist_signature
    previous_phones = runtime.entry_phone_signature
    previous_contacts = runtime.entry_contacts_signature
    phones_changed = previous_phones is not None and previous_phones != phone_signature
    contacts_changed = (
        previous_contacts is not None and previous_contacts != contacts_signature
    )
    if phones_changed or phone_projection_required:
        if deleted_accounts(entry, previous_phones).keys() - removed.keys():
            # A newer listener must still see the owner deleted during an await.
            return
        previous_browser_ids = {
            endpoint.endpoint_id
            for endpoint in tuple(getattr(runtime.endpoints, "endpoints", ()))
            if endpoint.supports_ha_client
        }
        sync_registry_from_entry(hass, entry)
        for subentry in phone_subentries(entry):
            endpoint_id = phone_endpoint_id(subentry)
            endpoint = runtime.endpoints.get(endpoint_id) if endpoint_id else None
            if endpoint is None or not endpoint.supports_ha_client:
                continue
            await _async_load_browser_phone_store(
                hass,
                entry,
                endpoint_id=endpoint.endpoint_id,
                endpoint_data=phone_subentry_data(subentry),
            )
        current_browser_ids = {
            endpoint.endpoint_id
            for endpoint in tuple(runtime.endpoints.endpoints)
            if endpoint.supports_ha_client
        }
        removed_browser_ids = previous_browser_ids - current_browser_ids
        for endpoint_id in removed_browser_ids:
            runtime.browser_documents.remove_account(endpoint_id)
        for endpoint_id in sorted(previous_browser_ids | current_browser_ids):
            _publish_account_state(hass, endpoint_id=endpoint_id)
            if endpoint_id in removed_browser_ids:
                # The final invalidation reads the snapshot through setdefault.
                runtime.browser_phone_states.pop(endpoint_id, None)
        registrar = sip_registrar(hass)
        if registrar is not None:
            registrar.update_accounts(sip_accounts(hass))
        from ..directory.account_runtime import recompute_account_availability
        recompute_account_availability(hass)

    if contacts_changed:
        from ..configuration.contact_devices import async_sync_automation_contact_devices
        async_sync_automation_contact_devices(hass, entry)
    # A failed sync must remain unapplied so a later reconciliation can retry.
    runtime.entry_runtime_signature = runtime_signature
    runtime.entry_phone_signature = phone_signature
    runtime.entry_phone_records = {
        str(data.get("endpoint_id") or "").strip(): dict(data)
        for _identity, _title, data in phone_signature
    }
    runtime.entry_contacts_signature = contacts_signature
    runtime.entry_assist_signature = assist_signature

    directory_phones_changed = phones_changed and not _only_browser_camera_send_changed(
        previous_phones, phone_signature
    )
    if directory_phones_changed or contacts_changed or groups_changed or assistants_changed:
        await async_refresh_directory(hass)
    from ..presentation.action_descriptions import async_update_duration_service_defaults
    await async_update_duration_service_defaults(hass)
    from .mailbox import async_refresh_mailbox_state
    await async_refresh_mailbox_state(hass)
    from .physical_phone_runtime import async_reconcile_physical_phone_runtime
    await async_reconcile_physical_phone_runtime(hass, entry)
