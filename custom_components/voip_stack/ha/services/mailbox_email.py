"""Opt-in voicemail delivery through an existing Home Assistant SMTP notification entity."""
from __future__ import annotations

from datetime import datetime
import logging
from zoneinfo import ZoneInfo

from homeassistant.helpers.translation import async_get_translations

from ..configuration.const import DOMAIN
from ..configuration.mailbox_config import mailbox_settings, smtp_recipient_entity
from ..media.mailbox import message_audio_reference, message_duration

_LOGGER = logging.getLogger(__name__)


def _line(value):
    return " ".join(str(value).splitlines())[:255].strip()


def schedule_email(hass, archive, mailbox_id, message_id, settings, job):
    recipient = settings.get("email_recipient")
    if not recipient:
        return

    async def deliver(saved):
        labels = await async_get_translations(hass, hass.config.language, "common", [DOMAIN])
        # Reread the mailbox and registry after the asynchronous translation lookup.
        current = mailbox_settings(hass, mailbox_id)
        if not current.get("enabled") or current.get("email_recipient") != recipient:
            return
        target = smtp_recipient_entity(hass, recipient)
        if target is None or not hass.services.has_service("smtp", "send_message"):
            _LOGGER.warning("The voicemail SMTP recipient is unavailable. The recording was retained")
            return
        reference = message_audio_reference(hass, archive, saved)
        number = _line(saved.get("caller_number", ""))
        name = _line(saved.get("caller_name") or saved.get("caller") or number)
        stamp = datetime.fromtimestamp(saved["created_at"], ZoneInfo(hass.config.time_zone)).strftime("%Y-%m-%d %H:%M")
        duration = message_duration(saved)
        transcript = saved.get("transcription") or {}
        heading, who, telephone, when, length, unavailable = (
            labels.get(f"component.{DOMAIN}.common.mail_{key}", default) for key, default in (
                ("heading", "New voicemail from"), ("caller", "Caller"), ("number", "Number"),
                ("date", "Date"), ("duration", "Duration"), ("unavailable", "Transcription unavailable"),
            )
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
