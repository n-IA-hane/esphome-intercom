"""Home Assistant providers for the transport-independent mailbox policies."""

from collections.abc import Mapping

from homeassistant.core import HomeAssistant

from ...core.media_archive import MediaArchive, ArchiveEntry
from ...pbx.application import ApplicationFacts
from ...pbx.call.application import AudioStream
from ...apps.voicemail import MailboxAccess
from ..media.announcement_media import async_audio_stream, tts_audio_output
from ..configuration.const import EVENT_VOICEMAIL_CHANGED, EVENT_VOICEMAIL_RECEIVED
from ..media.mailbox import message_audio_reference, verify_pin
from ..configuration.mailbox_config import mailbox_settings
from ..runtime.entry import require_runtime_data


class MailboxServices:
    __slots__ = ("__hass", "__voice", "archive")

    def __init__(self, hass: HomeAssistant, archive: MediaArchive, voice: Mapping[str, str]) -> None:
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
        return await self.__hass.async_add_executor_job(verify_pin, pin, encoded)

    def received(self, identity: str, entry: ArchiveEntry) -> None:
        duration = max(segment["start"] + segment["frames"] / segment["sample_rate"]
            for segment in entry["segments"])
        self.__hass.bus.async_fire(EVENT_VOICEMAIL_RECEIVED, {
            "mailbox_id": identity, "message_id": entry["id"], "caller": entry["caller"],
            "duration": duration, "partial": entry["status"] == "partial",
            **message_audio_reference(self.__hass, self.archive, entry)})
        self.changed(identity)

    def changed(self, identity: str) -> None:
        self.__hass.bus.async_fire(EVENT_VOICEMAIL_CHANGED, {"endpoint_id": identity})

    def deleted(self, facts: ApplicationFacts, identity: str, message: str) -> None:
        self.__hass.bus.async_fire("voip_stack_voicemail_operation", {
            "call_id": facts.call_id, "generation": facts.generation,
            "mailbox_id": identity, "message_id": message, "operation": "deleted"})
