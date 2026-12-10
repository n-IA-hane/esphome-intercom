"""Home Assistant configuration migrations and stored-policy verification."""

from __future__ import annotations

import logging
from builtins import ExceptionGroup
from homeassistant.core import HomeAssistant
from .const import CONF_INITIAL_PHONE_CREATED, CONF_AUTOMATION_ROUTING_ENABLED, CONF_TRUNK_DTMF_ENABLED, CONF_TRUNK_DTMF_TIMEOUT_MS, CONF_TRUNK_INBOUND_MODE, DOMAIN, TRUNK_INBOUND_MODE_DIRECT, TRUNK_INBOUND_MODE_DTMF
from .phone_config import async_ensure_phone_subentries, async_load_legacy_default_phone_overrides
from ..runtime.entry import VoipStackConfigEntry

_LOGGER = logging.getLogger(__name__)

async def async_migrate_entry(
    hass: HomeAssistant, config_entry: VoipStackConfigEntry
) -> bool:
    """Migrate inbound routing options without changing existing behavior."""
    from .account_records import PhoneRouteConflict
    from .account_issues import async_sync_account_route_issue

    if config_entry.version < 2:
        data = dict(config_entry.data)
        raw_timeout = data.get(CONF_TRUNK_DTMF_TIMEOUT_MS, 3000)
        timeout_ms = int(raw_timeout or 0)
        if 0 <= timeout_ms <= 10:
            timeout_ms *= 1000
        legacy_dtmf = bool(data.get(CONF_TRUNK_DTMF_ENABLED, False)) and timeout_ms > 0
        mode = TRUNK_INBOUND_MODE_DTMF if legacy_dtmf else TRUNK_INBOUND_MODE_DIRECT
        data[CONF_TRUNK_INBOUND_MODE] = mode
        data[CONF_AUTOMATION_ROUTING_ENABLED] = False
        data[CONF_TRUNK_DTMF_ENABLED] = legacy_dtmf
        data[CONF_TRUNK_DTMF_TIMEOUT_MS] = timeout_ms
        hass.config_entries.async_update_entry(config_entry, data=data, version=2)
        _LOGGER.info("Migrated VoIP Stack inbound routing mode to %s", mode)
    if config_entry.version < 3:
        legacy_phone_data = await async_load_legacy_default_phone_overrides(
            hass,
            config_entry,
        )
        try:
            async_ensure_phone_subentries(hass, config_entry, default_overrides=legacy_phone_data)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP accounts: %s", error)
            return False
        hass.config_entries.async_update_entry(config_entry, version=3)
        _LOGGER.info("Migrated VoIP Stack phones to config subentries")
    if config_entry.version < 4:
        hass.config_entries.async_update_entry(config_entry, version=4)
        _LOGGER.info("Prepared VoIP Stack phones for Device-based selection")
    if config_entry.version < 5:
        data = dict(config_entry.data)
        data.setdefault(CONF_INITIAL_PHONE_CREATED, True)
        hass.config_entries.async_update_entry(config_entry, data=data, version=5)
        _LOGGER.info("Migrated VoIP Stack preferred-phone bootstrap state")
    if config_entry.version < 6:
        from .contact_config import contact_dicts
        from .contact_writer import replace_contacts

        from .duration_config import INITIAL_SERVICE_TIMEOUTS
        replace_contacts(hass, config_entry, contact_dicts(config_entry),
                         automation_timeout=INITIAL_SERVICE_TIMEOUTS["automation_timeout"])
        hass.config_entries.async_update_entry(config_entry, version=6)
    if config_entry.version == 6 and config_entry.minor_version < 2:
        # Retire only the experimental native-app phones. mobile_app itself,
        # browser phones, SIP accounts and ESPHome devices remain untouched.
        for subentry in tuple(config_entry.subentries.values()):
            if subentry.subentry_type == "phone" and subentry.data.get("kind") == "companion":
                hass.config_entries.async_remove_subentry(config_entry, subentry.subentry_id)
        data = dict(config_entry.data)
        data.pop("companion_enabled", None)
        hass.config_entries.async_update_entry(config_entry, data=data, minor_version=2)
    if config_entry.version == 6 and config_entry.minor_version < 3:
        from .trunk_config import migrate_legacy_trunk
        migrate_legacy_trunk(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, minor_version=3)
    if config_entry.version == 6 and config_entry.minor_version < 4:
        data = dict(config_entry.data)
        for feature in ("parking", "voicemail"):
            if feature in data:
                settings = dict(data[feature])
                settings.pop("enabled", None)
                data[feature] = settings
        data.pop("parking_enabled", None)
        data.pop("voicemail_enabled", None)
        hass.config_entries.async_update_entry(config_entry, data=data, minor_version=4)
    if config_entry.version < 7:
        from .phone_config import missing_sip_account_login_updates, migrate_browser_accounts
        try:
            missing_sip_account_login_updates(config_entry)
            migrate_browser_accounts(hass, config_entry)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP accounts: %s", error)
            return False
        except (ValueError, TypeError, KeyError) as error:
            if str(error) == "phone_identity_conflict":
                from .account_issues import async_sync_phone_identity_issue
                async_sync_phone_identity_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP accounts: account configuration or route namespace is invalid")
            return False
        async_sync_account_route_issue(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, version=7, minor_version=0)
    if config_entry.version == 7 and config_entry.minor_version < 1:
        from .phone_config import missing_sip_account_login_updates, migrate_phone_identity_storage
        try:
            missing_sip_account_login_updates(config_entry)
            migrate_phone_identity_storage(hass, config_entry)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP phone identities: %s", error)
            return False
        except (ValueError, TypeError, KeyError) as error:
            if str(error) == "phone_identity_conflict":
                from .account_issues import async_sync_phone_identity_issue
                async_sync_phone_identity_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP phone identities; resolve the reported identity or route conflict")
            return False
        hass.config_entries.async_update_entry(config_entry, minor_version=1)
    if config_entry.version == 7 and config_entry.minor_version < 3:
        from .phone_config import migrate_missing_sip_account_logins
        # Supersede the 7.2 provenance guess for earlier entrants as well. A saved
        # login cannot reveal whether it was generated or explicitly chosen.
        try:
            migrate_missing_sip_account_logins(hass, config_entry)
        except PhoneRouteConflict as error:
            async_sync_account_route_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP account logins: %s", error)
            return False
        except (ValueError, TypeError, KeyError) as error:
            if str(error) == "phone_identity_conflict":
                from .account_issues import async_sync_phone_identity_issue
                async_sync_phone_identity_issue(hass, config_entry, error)
            _LOGGER.error("Cannot migrate VoIP account logins: account configuration or route namespace is invalid")
            return False
        async_sync_account_route_issue(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, minor_version=3)
    if config_entry.version == 7 and config_entry.minor_version < 4:
        from .sip_account_identity import async_migrate_account_identities
        try:
            await async_migrate_account_identities(hass, config_entry)
        except (ValueError, TypeError, KeyError, OSError, RuntimeError, ExceptionGroup) as error:
            from .account_issues import async_report_account_migration_failure
            async_report_account_migration_failure(hass, config_entry, error)
            return False
        from .account_issues import (
            async_sync_account_migration_issue,
            async_sync_phone_identity_issue,
        )
        async_sync_account_route_issue(hass, config_entry)
        async_sync_phone_identity_issue(hass, config_entry)
        async_sync_account_migration_issue(hass, config_entry)
        hass.config_entries.async_update_entry(config_entry, minor_version=4)
    if config_entry.version == 7 and config_entry.minor_version < 5:
        # Only reached after 7.4 succeeded. This is stored user configuration,
        # sourced from the initial form, never a hidden runtime fallback.
        from ...config_flow import INITIAL_RINGING_TIMEOUT
        from ...pbx.plan.ringing_policy import CONF_DEFAULT_RINGING_TIMEOUT
        data = dict(config_entry.data)
        data.setdefault(CONF_DEFAULT_RINGING_TIMEOUT, INITIAL_RINGING_TIMEOUT)
        from .const import CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES
        data.setdefault(CONF_MAX_DIALOG_SUBSCRIPTION_EXPIRES, DEFAULT_MAX_DIALOG_SUBSCRIPTION_EXPIRES)
        hass.config_entries.async_update_entry(config_entry, data=data, minor_version=5)
    if config_entry.version == 7 and config_entry.minor_version <= 7 or config_entry.version == 8:
        if not async_ensure_duration_policies(hass, config_entry):
            return False
        from .trunk_config import async_complete_trunk_menu_notices
        await async_complete_trunk_menu_notices(hass, config_entry)
    if config_entry.version == 7:
        # Runs after 7.7 has settled, so a version 8 entry always carries
        # migrated duration policies. Until the store is flushed nothing else
        # changes, so a failure leaves the entry at version 7 for a retry.
        try:
            await async_migrate_address_book_contacts(hass, config_entry)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as error:
            _LOGGER.error("Cannot move address-book contacts into the contact store: %s", type(error).__name__)
            return False
    from .codec_settings import async_remove_retired_codec_preferences
    async_remove_retired_codec_preferences(hass, config_entry)
    return True


async def async_migrate_address_book_contacts(hass: HomeAssistant, entry) -> int:
    """Move plain address-book contact subentries into the contact store.

    SIP device contacts and Automation contacts stay subentries. The store is
    flushed before any subentry is removed, and a contact id that is already in
    the store is never overwritten, so an interrupted run resumes safely.
    Returns the number of contacts moved by this call.
    """
    from ..contacts.store import ContactStore
    from ...pbx.contacts.legacy import contact_from_roster_record, is_address_book_record
    from ...pbx.contacts.model import MANUAL_SOURCE
    from .contact_config import contact_subentries, contact_subentry_identity

    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    region = store.settings().home_region
    known = {contact.id for contact in store.contacts(MANUAL_SOURCE)}
    candidates = []
    for subentry in contact_subentries(entry):
        record = {**subentry.data, "id": contact_subentry_identity(subentry)}
        if not is_address_book_record(record):
            continue
        try:
            contact = contact_from_roster_record(record, region=region)
        except (ValueError, TypeError):
            _LOGGER.warning("Keeping contact %r as a subentry: it cannot be converted", subentry.title)
            continue
        candidates.append((subentry, contact))
    incoming = {}
    for _subentry, contact in candidates:
        if contact.id not in known:
            incoming.setdefault(contact.id, contact)
    if incoming:
        store.upsert_manual(incoming.values())
        await store.async_flush()
    # HA's Store logs a failed write (disk full, read-only, permissions) and
    # returns normally, so a clean flush proves nothing. Read the file back with
    # a fresh store and only then drop a subentry whose contact is really there.
    check = ContactStore(hass, entry.entry_id)
    await check.async_load()
    on_disk = {contact.id: contact for contact in check.contacts(MANUAL_SOURCE)}
    for contact in incoming.values():
        if on_disk.get(contact.id) != contact:
            raise OSError("The contact store could not be written; no contact was removed")
    for subentry, contact in candidates:
        if contact.id in on_disk:
            hass.config_entries.async_remove_subentry(entry, subentry.subentry_id)
    hass.config_entries.async_update_entry(entry, version=8, minor_version=1)
    _LOGGER.info("Moved %d address-book contacts out of subentries", len(incoming))
    return len(incoming)


def async_ensure_duration_policies(hass, entry) -> bool:
    """Verify 7.7 content even when a saved numeric version already matches."""
    from homeassistant.helpers import issue_registry as ir
    from .duration_config import duration_migration_plan, migrate_duration_policies
    from .trunk_config import replay_trunk_menu_notices
    issue_id = "duration_configuration_invalid_" + entry.entry_id
    try:
        data, updates = duration_migration_plan(entry)
        if ((entry.version < 8 and entry.minor_version < 7) or data != entry.data or updates
                or "trunk_enabled" in entry.data):
            migrate_duration_policies(hass, entry)
        replay_trunk_menu_notices(hass, entry)
        final_data, final_updates = duration_migration_plan(entry)
        if final_data != entry.data or final_updates:
            raise ValueError("Duration migration did not establish its stored postconditions")
    except (ValueError, TypeError, KeyError, OSError, RuntimeError, OverflowError) as error:
        ir.async_create_issue(hass, DOMAIN, issue_id, config_entry_id=entry.entry_id,
            is_fixable=True, is_persistent=True, data={"entry_id": entry.entry_id},
            severity=ir.IssueSeverity.ERROR, translation_key="duration_configuration_invalid",
            translation_placeholders={"entry": entry.title})
        _LOGGER.error("Cannot initialize PBX duration policies: %s", type(error).__name__)
        return False
    ir.async_delete_issue(hass, DOMAIN, issue_id)
    return True
