# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""PCM conversion and the execution-bound selection of a recorded voicemail message."""

import asyncio
from contextlib import aclosing

from homeassistant.exceptions import ServiceValidationError

from ...core.media_archive import ArchiveError
from contextvars import ContextVar

from ...core.audio_format import AudioFormat
from ...core.audio_pcm import PcmFrameConverter

current_message: ContextVar[tuple[str, str] | None] = ContextVar("voip_voicemail_message", default=None)


async def transcription_pcm(archive, message):
    """Adapt a saved message for STT; its original recording stays unchanged."""
    destination = AudioFormat(16000, "s16le", 1, 20)
    for index, segment in enumerate(message["segments"]):
        source = AudioFormat(segment["sample_rate"], {2: "s16le", 3: "s24le", 4: "s32le"}[segment["sample_width"]],
                             segment["channels"], 20)
        converter = PcmFrameConverter(source, destination)
        async with aclosing(archive.pcm_frames(message["id"], message["mailbox_id"], index)) as frames:
            async for pcm in frames:
                # A final partial frame is padded only in the STT stream.
                if len(pcm) < source.nominal_frame_bytes:
                    pcm += bytes(source.nominal_frame_bytes - len(pcm))
                for converted in converter.convert(pcm):
                    yield converted


def transcription_provider(hass, entity_id, language):
    """Use Home Assistant's configured STT entity and supported PCM contract."""
    from homeassistant.components import stt

    engine = (stt.async_get_speech_to_text_entity(hass, entity_id)
              if stt.DATA_COMPONENT in hass.data else None)
    if engine is None or not engine.available:
        raise ServiceValidationError("The selected speech-to-text entity is unavailable")
    metadata = stt.SpeechMetadata(
        language=language, format=stt.AudioFormats.WAV, codec=stt.AudioCodecs.PCM,
        bit_rate=stt.AudioBitRates.BITRATE_16, sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
        channel=stt.AudioChannels.CHANNEL_MONO,
    )
    if not engine.check_metadata(metadata):
        raise ServiceValidationError("The speech-to-text entity must support the selected language and 16 kHz mono PCM")
    return engine, metadata


async def transcribe_message(hass, archive, message, entity_id, language, timeout):
    """Shared native STT path for response-only actions and stored transcripts."""
    from homeassistant.components import stt

    engine, metadata = transcription_provider(hass, entity_id, language)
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
    return result.text or ""
