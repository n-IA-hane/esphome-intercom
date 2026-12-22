# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authorize selected mailboxes and execute native Home Assistant message services."""

from __future__ import annotations

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...core.media_archive import ArchiveError
from ..configuration.account_records import phone_subentry_by_endpoint_id
from ..configuration.const import EVENT_VOICEMAIL_CHANGED
from ..configuration.duration_policy import resolve_service_timeout
from ..configuration.entry import config_entry
from ..configuration.mailbox_config import effective_transcription, initial_mailbox_settings
from ..configuration.phone_config import update_phone_subentry
from ..media.mailbox import _pin_hash, async_remove_mailbox, get_archive, message_audio_reference
from ..media.mailbox_actions import current_message, transcribe_message, transcription_provider
from ..runtime.entry import require_runtime_data
from .service_endpoints import async_require_phone_service_control
from ..configuration.account_references import resolve_service_phone


async def selected_mailbox(call: ServiceCall, selector: str):
    runtime = require_runtime_data(call.hass)
    endpoint = resolve_service_phone(runtime.endpoints, selector, allow_internal=True, hass=call.hass)
    if endpoint is None:
        raise ServiceValidationError("Select an existing phone mailbox")
    await async_require_phone_service_control(call.hass, call, endpoint=endpoint)
    return endpoint


async def async_set_voicemail_settings(call: ServiceCall) -> None:
    endpoint = await selected_mailbox(call, call.data["device_id"])
    entry = config_entry(call.hass)
    if entry is None:
        raise ServiceValidationError("VoIP Stack configuration is unavailable")
    if call.data.get("enabled") is False:
        await async_remove_mailbox(call.hass, endpoint.endpoint_id)
        return
    record = phone_subentry_by_endpoint_id(entry, endpoint.endpoint_id)
    if record is None:
        raise ServiceValidationError("Phone configuration is unavailable")
    settings = dict(record.data.get("voicemail", {}))
    for key in ("enabled", "max_seconds", "audio_format", "transcription_enabled", "stt_entity_id", "stt_language"):
        if key in call.data:
            settings[key] = call.data[key]
    try:
        settings = initial_mailbox_settings(settings)
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error
    if settings.get("transcription_enabled") and any(
            key in call.data for key in ("transcription_enabled", "stt_entity_id", "stt_language")):
        selection = effective_transcription(call.hass, settings)
        if selection is None:
            raise ServiceValidationError(
                "Choose a provider and language in Reconfigure > Voicemail transcription or in this action"
            )
        transcription_provider(call.hass, *selection)
    if call.data.get("clear_greeting"):
        settings["greeting_media"] = ""
    elif "greeting_media" in call.data:
        settings["greeting_media"] = str(call.data["greeting_media"]["media_content_id"])
    media = str(settings.get("greeting_media") or "")
    if media and not media.startswith("media-source://"):
        raise ServiceValidationError("Select a Home Assistant media source for the mailbox greeting")
    if "pin" in call.data:
        pin = str(call.data["pin"])
        if pin and (not pin.isascii() or not pin.isdigit() or not 4 <= len(pin) <= 10):
            raise ServiceValidationError("Use a PIN of 4 to 10 digits, or leave it empty to disable other-mailbox access")
        settings["pin_hash"] = await call.hass.async_add_executor_job(_pin_hash, pin) if pin else ""
    if settings.get("enabled"):
        from ...pbx.plan.mailbox_address import MailboxCodes
        from ..configuration.config_validation import mailbox_route_aliases, route_namespace_conflicts
        from ..configuration.store import manual_contact_dicts
        from .phonebook_services import _runtime_route_mappings

        mappings = _runtime_route_mappings(call.hass)
        # Retain this phone's normal aliases, excluding only its old mailbox aliases.
        existing = [{**item, "voicemail": {}} if item.get("id") == endpoint.endpoint_id else item
                    for item in mappings]
        candidate = {"endpoint_id": endpoint.endpoint_id, "name": endpoint.name,
                     "extension": endpoint.extension, "username": endpoint.username,
                     "voicemail": settings}
        aliases = mailbox_route_aliases(candidate, MailboxCodes.from_data(entry.data))
        if route_namespace_conflicts(candidate_mailbox_routes=aliases,
                                     existing=(*existing, *manual_contact_dicts(entry))):
            raise ServiceValidationError("A mailbox address conflicts with an existing phone, contact or group")
    if not update_phone_subentry(call.hass, entry, endpoint.endpoint_id, {"voicemail": settings}):
        if phone_subentry_by_endpoint_id(entry, endpoint.endpoint_id) is None:
            raise ServiceValidationError("Phone configuration is unavailable")
    if settings.get("enabled"):
        await get_archive(call.hass)
    call.hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": endpoint.endpoint_id})


async def selected_message(call):
    """Select the trigger's immutable message, or an explicitly selected one."""
    bound = current_message.get()
    mailbox = call.data.get("mailbox")
    identity = call.data.get("message_id")
    if mailbox or identity:
        if not mailbox or not identity:
            raise ServiceValidationError("Choose both a mailbox and a message ID")
    elif bound:
        mailbox, identity = bound
    else:
        raise ServiceValidationError("Use a voicemail-received trigger or choose a mailbox and message ID")
    endpoint = await selected_mailbox(call, mailbox)
    archive = await get_archive(call.hass)
    try:
        message = archive.message(identity, endpoint.endpoint_id)
    except ArchiveError as err:
        raise ServiceValidationError(str(err)) from err
    if message["kind"] != "voicemail":
        raise ServiceValidationError("Select a voicemail message")
    return archive, message


async def async_transcribe_voicemail(call):
    timeout = resolve_service_timeout(call.hass, "transcription_timeout", call.data.get("timeout"))
    archive, message = await selected_message(call)
    language = call.data["language"]
    text = await transcribe_message(call.hass, archive, message, call.data["stt_entity_id"], language, timeout)
    return {"text": text, "language": language,
            "mailbox_id": message["mailbox_id"], "message_id": message["id"], "caller": message["caller"]}


async def async_get_voicemail(call):
    """Return the saved message's existing file without making a copy."""
    archive, message = await selected_message(call)
    result = {**message_audio_reference(call.hass, archive, message),
              "mailbox_id": message["mailbox_id"], "message_id": message["id"], "caller": message["caller"]}
    if call.data.get("include_details"):
        result.update(caller_name=message.get("caller_name", ""), caller_number=message.get("caller_number", ""),
                      caller_origin=message.get("caller_origin", ""), created_at=message["created_at"],
                      duration=max(part["start"] + part["frames"] / part["sample_rate"]
                                   for part in message["segments"]))
    if call.data.get("include_transcription"):
        transcript = message.get("transcription") or {}
        status = transcript.get("status", "unavailable")
        result.update(transcription_status=status,
                      text=transcript.get("text", "") if status == "complete" else "",
                      language=transcript.get("language", ""))
    return result
