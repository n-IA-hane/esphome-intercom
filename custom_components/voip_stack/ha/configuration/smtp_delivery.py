# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve voicemail delivery via HA's native SMTP recipient subentry flow.

SMTP uses the address as its subentry unique ID. Its notify entity currently
uses "<entry_id>_<address>" without a config_subentry_id. Keep that mapping
here and retain the actual subentry ID separately for explicit deletion.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress

from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store

from ...pbx.contacts.model import normalize_email
from .. import DOMAIN
from .mailbox_config import smtp_recipient_entity

_LOCK = f"{DOMAIN}.smtp_delivery_lock"
_RELOAD_TIMEOUT = 20
_UNAVAILABLE = "SMTP recipient unavailable"


def _available(sender):
    return (sender is not None and sender.domain == "smtp" and sender.disabled_by is None
            and sender.state is ConfigEntryState.LOADED)


def smtp_senders(hass) -> list[dict]:
    """Expose the entry title only, never SMTP connection settings."""
    return [{"id": sender.entry_id, "name": sender.title}
            for sender in hass.config_entries.async_entries("smtp") if _available(sender)]


def _unique_id(sender, address):
    return f"{sender.entry_id}_{address}"


def _entity(hass, sender, address):
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("notify", "smtp", _unique_id(sender, address))
    if not entity_id or (entity := registry.async_get(entity_id)) is None:
        return None
    if entity.disabled or entity.config_entry_id != sender.entry_id:
        return None
    return entity


def _addresses(sender):
    return (row.unique_id for row in sender.subentries.values()
            if row.subentry_type == "recipient" and row.unique_id)


def _details(sender, address):
    return {"email": address, "sender_id": sender.entry_id, "name": sender.title}


def smtp_recipient_details(hass) -> dict[str, dict]:
    """Resolve the enabled recipient entities for all accounts in one pass."""
    details = {}
    for sender in hass.config_entries.async_entries("smtp"):
        if not _available(sender):
            continue
        for address in _addresses(sender):
            if entity := _entity(hass, sender, address):
                details[entity.id] = _details(sender, address)
    return details


def smtp_recipient(hass, recipient_id: str) -> dict | None:
    """For one mailbox, inspect only its SMTP sender's current subentries."""
    entity = smtp_recipient_entity(hass, recipient_id)
    if entity is None or not entity.config_entry_id:
        return None
    sender = hass.config_entries.async_get_entry(entity.config_entry_id)
    if _available(sender):
        for address in _addresses(sender):
            if _unique_id(sender, address) == entity.unique_id:
                return _details(sender, address)
    return None


def _find(sender, email):
    # The local part may be case sensitive. Only the domain is case insensitive.
    local, domain = email.split("@")
    match = None
    for child in sender.subentries.values():
        if child.subentry_type != "recipient" or not child.unique_id:
            continue
        if child.unique_id == email:
            return child
        user, _, host = child.unique_id.partition("@")
        if user == local and host.lower() == domain.lower():
            match = child
    return match


async def _load(hass, entry):
    store = Store(hass, 1, f"{DOMAIN}.smtp_recipients.{entry.entry_id}", private=True, atomic_writes=True)
    records = await store.async_load()
    if hass.config_entries.async_get_entry(entry.entry_id) is not entry or entry.domain != DOMAIN:
        raise ValueError(_UNAVAILABLE)
    if records is not None and not isinstance(records, dict):
        raise HomeAssistantError(_UNAVAILABLE)
    return store, records or {}


async def _create(hass, sender, email):
    manager = hass.config_entries.subentries
    flow = await manager.async_init((sender.entry_id, "recipient"), context={"source": SOURCE_USER})
    try:
        if flow["type"] is not FlowResultType.FORM or flow.get("step_id") != SOURCE_USER or not _available(sender):
            raise ValueError(_UNAVAILABLE)
        # Another admin may have used HA's own SMTP screen during flow setup.
        if existing := _find(sender, email):
            return existing, False
        result = await manager.async_configure(flow["flow_id"], {"recipient": email})
        recipient = _find(sender, email)
        if result["type"] is FlowResultType.ABORT and result.get("reason") == "already_configured" and recipient:
            return recipient, False
        if (result["type"] is not FlowResultType.CREATE_ENTRY or recipient is None
                or result.get("unique_id") != email or recipient.unique_id != email):
            raise ValueError(_UNAVAILABLE)
        return recipient, True
    finally:
        # A schema change or another form must not leave a pending flow.
        with suppress(UnknownFlow):
            manager.async_abort(flow["flow_id"])


async def _wait_loaded(sender, *, reload_scheduled=False):
    """Wait for SMTP's own reload without forcing an additional setup."""
    changed = asyncio.Event()
    unsubscribe = sender.async_on_state_change(changed.set)
    try:
        async with asyncio.timeout(_RELOAD_TIMEOUT):
            while reload_scheduled or sender.state in (
                ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.UNLOAD_IN_PROGRESS,
            ):
                await changed.wait()
                changed.clear()
                reload_scheduled = False
        if not _available(sender):
            raise ValueError(_UNAVAILABLE)
    finally:
        unsubscribe()


async def async_ensure_recipient(hass, entry, sender_id: str, email: str) -> str:
    """Return a live notify registry ID after the admin has opted into delivery."""
    email = normalize_email(email)
    if not email:
        raise ValueError(_UNAVAILABLE)
    async with hass.data.setdefault(_LOCK, asyncio.Lock()):
        try:
            store, records = await _load(hass, entry)
            sender = hass.config_entries.async_get_entry(sender_id)
            if sender is None or sender.domain != "smtp" or sender.disabled_by:
                raise ValueError(_UNAVAILABLE)
            await _wait_loaded(sender)
            mailbox = sender.data.get("sender")
            recipient = _find(sender, email)
            created = False
            if recipient is None:
                if sender.pref_disable_new_entities:
                    raise ValueError(_UNAVAILABLE)
                recipient, created = await _create(hass, sender, email)

            key, address = recipient.subentry_id, recipient.unique_id
            owner = {"sender_id": sender_id, "sender": mailbox, "email": address}
            if created or records.get(key) == owner:
                # A failed SMTP setup can be retried later without creating a
                # second recipient or claiming an existing one.
                try:
                    # Core starts reload tasks eagerly. The notify entity may
                    # already exist by the time the flow returns.
                    pending = created and _available(sender) and _entity(hass, sender, address) is None
                    await _wait_loaded(sender, reload_scheduled=pending)
                finally:
                    if entity := _entity(hass, sender, address):
                        owner["registry_id"] = entity.id
                    records[key] = owner
                    await store.async_save(records)
            await _wait_loaded(sender)
            if (hass.config_entries.async_get_entry(sender_id) is not sender
                    or sender.data.get("sender") != mailbox
                    or sender.subentries.get(key) is not recipient or recipient.unique_id != address
                    or (entity := _entity(hass, sender, address)) is None):
                raise ValueError(_UNAVAILABLE)
            return entity.id
        except Exception:
            # HA flow errors can contain private config values.
            raise HomeAssistantError(_UNAVAILABLE) from None


def _usage(hass, records):
    result = {}
    for key, record in records.items():
        if not isinstance(record, dict) or not isinstance(record.get("sender_id"), str):
            continue
        sender = hass.config_entries.async_get_entry(record["sender_id"])
        if not _available(sender) or (child := sender.subentries.get(key)) is None:
            continue
        address = record.get("email")
        if (not address or child.subentry_type != "recipient" or child.unique_id != address
                or child.title != address or child.data or record.get("sender") != sender.data.get("sender")
                or (entity := _entity(hass, sender, address)) is None or record.get("registry_id") != entity.id):
            continue
        result[entity.id] = (sender, child, [])
    # Even a disabled PBX or mailbox can retain a configured recipient.
    for pbx in hass.config_entries.async_entries(DOMAIN):
        for account in pbx.subentries.values():
            recipient_id = (account.data.get("voicemail") or {}).get("email_recipient")
            if recipient_id in result:
                result[recipient_id][2].append(account.subentry_id)
    return result


async def async_recipient_usage(hass, entry) -> dict[str, tuple[dict, list[str]]]:
    """List only recipients this PBX created, with all current mailbox references."""
    async with hass.data.setdefault(_LOCK, asyncio.Lock()):
        _, records = await _load(hass, entry)
        return {
            key: ({"id": key, "email": child.unique_id, "name": sender.title}, accounts)
            for key, (sender, child, accounts) in _usage(hass, records).items()
        }


async def async_remove_recipient(hass, entry, recipient_id: str) -> bool:
    """Revalidate ownership and references immediately before explicit removal."""
    async with hass.data.setdefault(_LOCK, asyncio.Lock()):
        store, records = await _load(hass, entry)
        item = _usage(hass, records).get(recipient_id)
        if item is None:
            return False
        sender, child, accounts = item
        if accounts or not hass.config_entries.async_remove_subentry(sender, child.subentry_id):
            return False
        records.pop(child.subentry_id)
        await store.async_save(records)
        # Do not project other mailboxes on this sender halfway through its
        # reload. Removal itself is committed even if SMTP fails to reconnect.
        with suppress(TimeoutError, ValueError):
            await _wait_loaded(sender)
        return True
