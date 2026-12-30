# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Allow a Contacts administrator to edit the linked account's existing mailbox."""

from __future__ import annotations

import hashlib
import json

from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from ...pbx.contacts.model import normalize_email
from ..configuration import smtp_delivery
from ..configuration.account_records import phone_endpoint_id, phone_subentry_data, sip_account_subentries
from ..configuration.const import EVENT_VOICEMAIL_CHANGED
from ..configuration.mailbox_config import CONF_VOICEMAIL_TRANSCRIPTION_ENABLED, account_mailbox_settings
from ..configuration.phone_config import update_phone_subentry, validate_phone_subentry_data


def _check_runtime(hass, entry, runtime):
    if (hass.config_entries.async_get_entry(entry.entry_id) is not entry
            or entry.state is not ConfigEntryState.LOADED or getattr(entry, "runtime_data", None) is not runtime):
        raise ValueError("contact_changed")


def _summary(hass, row, usage, *, recipients=None):
    """Expose the editable choices, never the PIN, greeting or account credentials."""
    mailbox = row.data.get("voicemail", {})
    recipient_id = mailbox.get("email_recipient", "")
    target = (recipients.get(recipient_id) if recipients is not None
              else smtp_delivery.smtp_recipient(hass, recipient_id)) or {}
    values = {
        "enabled": bool(mailbox.get("enabled")),
        "transcription_enabled": bool(mailbox.get("transcription_enabled")),
        "has_recipient": bool(recipient_id),
        # A disabled recipient or a sender being reloaded still owns its address.
        "recipient_missing": bool(recipient_id and not target and er.async_get(hass).async_get(recipient_id) is None),
        "recipient": target.get("email", ""),
        "sender_id": target.get("sender_id", ""),
    }
    # Bind an edit to the exact account and observed delivery target. Changes
    # to the contact itself are saved independently and never retarget mail.
    version = [row.subentry_id, row.unique_id, row.data.get("extension"), recipient_id, values]
    return {**values, "revision": hashlib.sha256(json.dumps(version, sort_keys=True).encode()).hexdigest(),
            "can_remove": recipient_id in usage and usage[recipient_id][1] == [row.subentry_id]}


async def async_mailbox_options(hass, entry):
    runtime = entry.runtime_data
    ownership = await smtp_delivery.async_recipient_usage(hass, entry)
    _check_runtime(hass, entry, runtime)
    recipients = smtp_delivery.smtp_recipient_details(hass)
    from ..configuration.mailbox_config import effective_transcription
    from ..configuration.voicemail_config import transcription_provider

    # Check each effective pair once per read. Availability can change without
    # editing a mailbox, so it must not become part of the revision token.
    available = {}
    mailboxes = {}
    for row in sip_account_subentries(entry):
        pair = effective_transcription(hass, row.data.get("voicemail", {}))
        if pair and pair not in available:
            try:
                transcription_provider(hass, *pair)
            except HomeAssistantError:
                available[pair] = False
            else:
                available[pair] = True
        mailboxes[row.subentry_id] = {
            **_summary(hass, row, ownership, recipients=recipients),
            "transcription_available": available.get(pair, False),
        }
    return {
        "smtp_senders": smtp_delivery.smtp_senders(hass),
        "unused_recipients": [item for item, users in ownership.values() if not users],
        "voicemail": mailboxes,
    }


def _linked_account(hass, entry, runtime, msg):
    _check_runtime(hass, entry, runtime)
    row = next((item for item in sip_account_subentries(entry)
                if item.subentry_id == msg["subentry_id"]), None)
    contact = runtime.contacts.contact_for_account(entry.entry_id, msg["subentry_id"])
    if (row is None or not contact or contact.id != msg["contact_id"]
            or not runtime.contacts.manual_readable
            or _summary(hass, row, {})["revision"] != msg["revision"]):
        raise ValueError("contact_changed")
    if msg["delivery"] == "contact":
        try:
            address = normalize_email(msg["email"])
        except ValueError:
            raise ValueError("invalid_email") from None
        if not address:
            raise ValueError("invalid_email")
        if address != contact.email:
            raise ValueError("contact_changed")
    return row, contact


def _settings(hass, row, msg, recipient=None):
    """Use exactly the same speech provider and recipient validation as the SIP editor."""
    values = {"voicemail_enabled": msg["enabled"],
              CONF_VOICEMAIL_TRANSCRIPTION_ENABLED: msg["transcription_enabled"]}
    if msg["delivery"] == "off":
        values["voicemail_email_recipient"] = "off"
    elif recipient:
        values["voicemail_email_recipient"] = recipient
    errors = {}
    settings = account_mailbox_settings(hass, row.data, values, errors)
    if CONF_VOICEMAIL_TRANSCRIPTION_ENABLED in errors:
        raise ValueError("voicemail_transcription_unavailable")
    if errors:
        raise ValueError("smtp_unavailable")
    return settings


async def _enable(hass, entry, runtime, msg, row, contact):
    settings = _settings(hass, row, msg)
    if msg["delivery"] == "contact":
        validate_phone_subentry_data(entry, {**phone_subentry_data(row), "voicemail": settings})
        try:
            recipient = await smtp_delivery.async_ensure_recipient(
                hass, entry, msg["sender_id"], contact.email)
        except (ValueError, HomeAssistantError):
            raise ValueError("smtp_unavailable") from None
        # HA can restore the deleted registry ID. Recompute the expected
        # projection of the original immutable row, then verify the live row.
        if recipient == row.data.get("voicemail", {}).get("email_recipient"):
            msg = {**msg, "revision": _summary(hass, row, {})["revision"]}
        row, _ = _linked_account(hass, entry, runtime, msg)
        settings = _settings(hass, row, msg, recipient)
    if settings != row.data.get("voicemail", {}):
        endpoint_id = phone_endpoint_id(row)
        update_phone_subentry(hass, entry, endpoint_id, {"voicemail": settings})
        hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": endpoint_id})


async def async_set_voicemail(hass, entry, msg):
    runtime = entry.runtime_data
    async with runtime.contact_mailbox_lock:
        row, contact = _linked_account(hass, entry, runtime, msg)
        previous = row.data.get("voicemail", {})
        old_id = previous.get("email_recipient")
        if msg["enabled"]:
            await _enable(hass, entry, runtime, msg, row, contact)
        elif previous.get("enabled"):
            if not msg["confirm_delete"]:
                raise ValueError("voicemail_delete_confirmation")
            if runtime.remove_mailbox is None:
                raise ValueError("voicemail_unavailable")
            await runtime.remove_mailbox(phone_endpoint_id(row))
        elif msg["delivery"] == "contact" or msg["transcription_enabled"]:
            raise ValueError("voicemail_unavailable")

        skipped = False
        if old_id and msg["remove_previous"] and old_id != row.data.get("voicemail", {}).get("email_recipient"):
            # Delivery was saved first. Never roll it back if the old recipient
            # was shared, changed externally or is no longer available.
            try:
                skipped = not await smtp_delivery.async_remove_recipient(hass, entry, old_id)
            except (ValueError, HomeAssistantError):
                skipped = True
        usage = await smtp_delivery.async_recipient_usage(hass, entry)
        _check_runtime(hass, entry, runtime)
        if entry.subentries.get(row.subentry_id) is not row:
            raise ValueError("contact_changed")
        return {"voicemail": _summary(hass, row, usage),
                "removal_skipped": skipped}


async def async_remove_recipient(hass, entry, msg):
    runtime = entry.runtime_data
    async with runtime.contact_mailbox_lock:
        _check_runtime(hass, entry, runtime)
        if not await smtp_delivery.async_remove_recipient(hass, entry, msg["recipient_id"]):
            raise ValueError("contact_changed")
        return {"removed": True}
