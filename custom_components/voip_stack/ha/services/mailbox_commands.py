"""Authorize selected mailboxes and execute native Home Assistant message services."""

from __future__ import annotations

import asyncio
from contextlib import aclosing

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...core.media_archive import ArchiveError
from ..configuration.account_records import phone_subentry_by_endpoint_id
from ..configuration.const import EVENT_VOICEMAIL_CHANGED
from ..configuration.duration_policy import resolve_service_timeout
from ..configuration.entry import config_entry
from ..configuration.mailbox_config import initial_mailbox_settings
from ..configuration.phone_config import update_phone_subentry
from ..media.mailbox import _pin_hash, async_remove_mailbox, get_archive, message_audio_reference
from ..media.mailbox_actions import current_message, transcription_pcm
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
    for key in ("enabled", "max_seconds"):
        if key in call.data:
            settings[key] = call.data[key]
    try:
        settings = initial_mailbox_settings(settings)
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error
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
        if route_namespace_conflicts(candidate_mailbox_routes=mailbox_route_aliases(candidate),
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
    from homeassistant.components import stt

    timeout = resolve_service_timeout(call.hass, "transcription_timeout", call.data.get("timeout"))
    archive, message = await selected_message(call)
    engine = (stt.async_get_speech_to_text_entity(call.hass, call.data["stt_entity_id"])
              if stt.DATA_COMPONENT in call.hass.data else None)
    if engine is None or not engine.available:
        raise ServiceValidationError("The selected speech-to-text entity is unavailable")
    metadata = stt.SpeechMetadata(
        language=call.data["language"], format=stt.AudioFormats.WAV, codec=stt.AudioCodecs.PCM,
        bit_rate=stt.AudioBitRates.BITRATE_16, sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
        channel=stt.AudioChannels.CHANNEL_MONO,
    )
    if not engine.check_metadata(metadata):
        raise ServiceValidationError("The speech-to-text entity must support the selected language and 16 kHz mono PCM")
    try:
        async with asyncio.timeout(timeout):
            async with aclosing(transcription_pcm(archive, message)) as frames:
                result = await engine.internal_async_process_audio_stream(metadata, frames)
    except TimeoutError as err:
        raise ServiceValidationError("Voicemail transcription timed out") from err
    except (ArchiveError, OSError) as err:
        raise ServiceValidationError("The recorded message is no longer available") from err
    if result.result != stt.SpeechResultState.SUCCESS:
        raise ServiceValidationError("The speech-to-text provider could not transcribe this message")
    return {"text": result.text or "", "language": metadata.language,
            "mailbox_id": message["mailbox_id"], "message_id": message["id"], "caller": message["caller"]}


async def async_get_voicemail(call):
    """Return the saved message's existing file without making a copy."""
    archive, message = await selected_message(call)
    return {**message_audio_reference(call.hass, archive, message),
            "mailbox_id": message["mailbox_id"], "message_id": message["id"], "caller": message["caller"]}
