"""Opt-in voicemail delivery through an existing Home Assistant SMTP notification entity."""
from __future__ import annotations

from datetime import datetime
import logging
from zoneinfo import ZoneInfo

from homeassistant.helpers import entity_registry as er

from ..configuration.mailbox_config import mailbox_settings
from ..media.mailbox import message_audio_reference

_LOGGER = logging.getLogger(__name__)


def smtp_recipients(hass):
    """Keep immutable registry IDs so a reused entity name never acquires the mailbox."""
    return {row.id: row for row in er.async_get(hass).entities.values()
            if row.domain == "notify" and row.platform == "smtp" and not row.disabled}


def _line(value):
    return " ".join(str(value).splitlines())[:255].strip()


def schedule_email(hass, archive, mailbox_id, message_id, settings, job):
    recipient = settings.get("email_recipient")
    if not recipient:
        return

    async def deliver(saved):
        current = mailbox_settings(hass, mailbox_id)
        if not current.get("enabled") or current.get("email_recipient") != recipient:
            return
        target = smtp_recipients(hass).get(recipient)
        if target is None or not hass.services.has_service("smtp", "send_message"):
            _LOGGER.warning("The voicemail SMTP recipient is unavailable. The recording was retained")
            return
        reference = message_audio_reference(hass, archive, saved)
        number = _line(saved.get("caller_number", ""))
        name = _line(saved.get("caller_name") or saved.get("caller") or number)
        stamp = datetime.fromtimestamp(saved["created_at"], ZoneInfo(hass.config.time_zone)).strftime("%Y-%m-%d %H:%M")
        duration = max(s["start"] + s["frames"] / s["sample_rate"] for s in saved["segments"])
        transcript = saved.get("transcription") or {}
        italian = hass.config.language.split("-")[0] == "it"
        heading, who, telephone, when, length, unavailable = (
            ("Nuovo messaggio da", "Chiamante", "Numero", "Data", "Durata", "Trascrizione non disponibile")
            if italian else
            ("New voicemail from", "Caller", "Number", "Date", "Duration", "Transcription unavailable")
        )
        lines = [f"{who}: {name}"]
        if number and number != name:
            lines.append(f"{telephone}: {number}")
        lines.extend((f"{when}: {stamp}", f"{length}: {duration:.0f} s"))
        if current.get("transcription_enabled"):
            lines.extend(("", transcript.get("text") if transcript.get("status") == "complete" else unavailable))
        mime = "audio/ogg" if reference["file_path"].lower().endswith((".ogg", ".opus")) else "audio/wav"
        await hass.services.async_call("smtp", "send_message", {
            "entity_id": target.entity_id,
            "title": f"{heading} {name}",
            "message": "\n".join(lines),
            "attachments": [{"media_source": {
                "media_content_id": reference["media_source_id"], "media_content_type": mime,
            }}],
        }, blocking=True)

    archive.schedule_delivery(message_id, mailbox_id, after=job, deliver=deliver)
