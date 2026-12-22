# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant providers for the transport-independent mailbox policies."""

from collections.abc import Mapping

from homeassistant.core import HomeAssistant

from ...core.media_archive import MediaArchive, ArchiveEntry
from ...pbx.application import ApplicationFacts
from ...pbx.call.application import AudioStream
from ...apps.voicemail import MailboxAccess
from ..media.announcement_media import async_audio_stream, tts_audio_output
from ..configuration.const import EVENT_VOICEMAIL_CHANGED, EVENT_VOICEMAIL_RECEIVED, EVENT_VOICEMAIL_TRANSCRIBED
from ..media.mailbox import message_audio_reference, verify_pin
from ..configuration.mailbox_config import effective_transcription, mailbox_settings
from ..configuration.duration_policy import resolve_service_timeout
from ..media.mailbox_actions import transcribe_message
from ..runtime.entry import require_runtime_data


class MailboxServices:
    __slots__ = ("__hass", "__voice", "archive", "_generation", "_party")

    def __init__(self, hass: HomeAssistant, archive: MediaArchive, voice: Mapping[str, str], *,
                 generation: int = 0, party: str = "") -> None:
        self._generation, self._party = generation, party
        self.__hass, self.archive, self.__voice = hass, archive, dict(voice)

    def audio(self, reference: str) -> AudioStream:
        return async_audio_stream(self.__hass, reference)

    def speech(self, text: str) -> AudioStream:
        from homeassistant.components import tts
        voice = self.__voice
        options = {**tts_audio_output(),
            **({"voice": voice["voice"]} if voice.get("voice") else {})}
        stream = tts.async_create_stream(self.__hass, voice["tts_entity_id"], voice["language"], options)
        stream.async_set_message(text)
        return stream.async_stream_result()

    @staticmethod
    def prompt(language: str, key: str, **values: object) -> str:
        from ..media.voicemail_prompts import phrase
        return phrase(language, key, **values)

    def resolve(self, number: str) -> str:
        endpoint = require_runtime_data(self.__hass).endpoints.resolve(number)
        return endpoint.endpoint_id if endpoint is not None else ""

    def access(self, identity: str) -> MailboxAccess:
        settings = mailbox_settings(self.__hass, identity)
        return MailboxAccess(bool(settings.get("enabled")), str(settings.get("pin_hash") or ""))

    async def verify_pin(self, pin: str, encoded: str) -> bool:
        from ..diagnostics.keypad import keypad_progress

        accepted = await self.__hass.async_add_executor_job(verify_pin, pin, encoded)
        keypad_progress(self.__hass, self._generation, self._party, "PIN entered", pin,
                        outcome="Accepted" if accepted else "Rejected")
        return accepted

    async def received(self, identity: str, entry: ArchiveEntry) -> None:
        # A repeated completion must not start a second paid recognition or delivery.
        saved = self.archive.message(entry["id"], identity)
        if saved.get("email_claimed") or saved.get("transcription"):
            return
        duration = max(segment["start"] + segment["frames"] / segment["sample_rate"]
            for segment in entry["segments"])
        from ..diagnostics.keypad import keypad_progress
        keypad_progress(self.__hass, self._generation, self._party, "Voicemail saved",
                        outcome=f"{duration:.1f} s")
        self.__hass.bus.async_fire(EVENT_VOICEMAIL_RECEIVED, {
            "mailbox_id": identity, "message_id": entry["id"], "caller": entry["caller"],
            "duration": duration, "partial": entry["status"] == "partial",
            **message_audio_reference(self.__hass, self.archive, entry)})
        self.changed(identity)
        settings = mailbox_settings(self.__hass, identity)
        job = None
        if settings.get("transcription_enabled") and (selection := effective_transcription(self.__hass, settings)):
            entity_id, language = selection
            timeout = resolve_service_timeout(self.__hass, "transcription_timeout", None)
            def completed():
                message = self.archive.message(entry["id"], identity)
                status = message.get("transcription", {}).get("status", "unavailable")
                keypad_progress(self.__hass, self._generation, self._party, "Transcription",
                                outcome=status.capitalize())
                self.__hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED,
                    {"endpoint_id": identity, "message_id": entry["id"]})
                if message.get("transcription", {}).get("status") == "complete":
                    self.__hass.bus.async_fire(EVENT_VOICEMAIL_TRANSCRIBED,
                        {"mailbox_id": identity, "message_id": entry["id"]})

            job = await self.archive.schedule_transcription(
                entry["id"], identity, language=language, timeout=timeout,
                transcribe=lambda: transcribe_message(
                    self.__hass, self.archive, entry, entity_id, language, timeout),
                on_committed=completed)
        if settings.get("email_recipient"):
            from .mailbox_email import schedule_email
            schedule_email(self.__hass, self.archive, identity, entry["id"], settings, job)

    def changed(self, identity: str) -> None:
        self.__hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": identity})

    def deleted(self, facts: ApplicationFacts, identity: str, message: str) -> None:
        self.__hass.bus.async_fire("voip_stack_voicemail_operation", {
            "call_id": facts.call_id, "generation": facts.generation,
            "mailbox_id": identity, "message_id": message, "operation": "deleted"})
