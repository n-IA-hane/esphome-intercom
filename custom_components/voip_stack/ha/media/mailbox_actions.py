"""PCM conversion and the execution-bound selection of a recorded voicemail message."""

from contextlib import aclosing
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
