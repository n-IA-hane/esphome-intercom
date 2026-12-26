# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Voicemail recording and access options for the SIP account editor."""

import voluptuous as vol
from homeassistant.helpers.selector import (
    BooleanSelector, MediaSelector, NumberSelector, SelectSelector, TextSelector, TextSelectorType,
)

from .mailbox_config import INITIAL_MAILBOX_MAX_SECONDS, MAILBOX_MAX_SECONDS_LIMITS, set_greeting


MAILBOX_FIELDS = {"voicemail_greeting", "voicemail_greeting_text", "voicemail_greeting_media",
                  "voicemail_max_seconds", "voicemail_pin", "voicemail_remove_pin"}


def add_mailbox_fields(fields, mailbox):
    media = mailbox.get("greeting_media")
    message = mailbox.get("greeting_text", "")
    kind = "recording" if media else "speech" if message else "tone"
    fields[vol.Optional("voicemail_greeting", default=kind)] = SelectSelector({
        "options": ["tone", "speech", "recording"], "mode": "dropdown",
        "translation_key": "voicemail_greeting"})
    fields[vol.Optional("voicemail_greeting_text", default=message)] = TextSelector({"multiline": True})
    selection = {"media_content_id": media, "media_content_type": "music"} if media else vol.UNDEFINED
    fields[vol.Optional("voicemail_greeting_media", default=selection)] = MediaSelector({"accept": ["audio/*"]})
    minimum, maximum = MAILBOX_MAX_SECONDS_LIMITS
    fields[vol.Optional("voicemail_max_seconds", default=mailbox.get("max_seconds", INITIAL_MAILBOX_MAX_SECONDS))] = (
        NumberSelector({"min": minimum, "max": maximum, "mode": "box", "unit_of_measurement": "s"}))
    fields[vol.Optional("voicemail_pin")] = TextSelector({"type": TextSelectorType.PASSWORD})
    if mailbox.get("pin_hash"):
        fields[vol.Optional("voicemail_remove_pin", default=False)] = BooleanSelector()


async def async_apply_mailbox_fields(hass, values, mailbox, errors):
    """Preserve omitted values. Only an explicit removal clears a saved PIN."""
    from ..media.mailbox import async_encode_pin

    if not mailbox.get("enabled"):
        return
    if "voicemail_max_seconds" in values:
        mailbox["max_seconds"] = values["voicemail_max_seconds"]
    mode = values.get("voicemail_greeting")
    if mode is not None:
        text = values.get("voicemail_greeting_text", "") if mode == "speech" else ""
        media = values.get("voicemail_greeting_media", {}) if mode == "recording" else {}
        try:
            set_greeting(hass, mailbox, mode, text=text, media=media.get("media_content_id", ""))
        except ValueError as err:
            key = "voicemail_greeting_text" if mode == "speech" else "voicemail_greeting_media"
            errors[key] = str(err)
    pin = values.get("voicemail_pin", "")
    if values.get("voicemail_remove_pin"):
        if pin:
            errors["voicemail_pin"] = "phone_mail_pin"
        else:
            mailbox.pop("pin_hash", None)
    elif pin and not errors:
        try:
            mailbox["pin_hash"] = await async_encode_pin(hass, pin)
        except ValueError:
            errors["voicemail_pin"] = "phone_mail_pin"
    if errors:
        errors["voicemail_options"] = next(iter(errors.values()))
