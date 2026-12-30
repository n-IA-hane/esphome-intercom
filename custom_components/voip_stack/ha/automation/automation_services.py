# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Host services supplied to automation policy without exporting the host."""

from collections.abc import Mapping

from homeassistant.core import HomeAssistant

from ...pbx.call.application import AudioStream
from .automation_context import current_execution
from ..media.announcement_media import async_audio_stream, speech_stream


class AutomationServices:
    __slots__ = ("__hass",)

    def __init__(self, hass: HomeAssistant) -> None:
        self.__hass = hass

    @staticmethod
    def execution_controls(controller: str) -> bool:
        execution = current_execution.get()
        return bool(execution is not None and execution.active and execution.controller == controller)

    @staticmethod
    def execution_finished(controller: str) -> bool:
        """Only the forwarding script's captured context can confirm its completion."""
        execution = current_execution.get()
        return bool(execution is not None and not execution.active and execution.controller == controller)

    def audio(self, reference: str, *, repeat: bool = False) -> AudioStream:
        return async_audio_stream(self.__hass, reference, repeat=repeat)

    def speech(self, message: str, entity_id: str, language: str | None = None,
               options: Mapping[str, object] | None = None) -> AudioStream:
        return speech_stream(self.__hass, message, entity_id, language, options)
