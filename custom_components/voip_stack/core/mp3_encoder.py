# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Encode negotiated PCM as a continuous mono MP3 stream."""

from __future__ import annotations

from .audio_codec_context import audio_codec_context
from .audio_format import AudioFormat
from .audio_pcm import PcmFrameConverter

_OUTPUT = AudioFormat(sample_rate=48000, frame_ms=24)


class Mp3StreamEncoder:
    """Keep one encoder for the stream, even when the input format changes."""

    def __init__(self) -> None:
        import av

        self._frame = av.AudioFrame
        self._codec = audio_codec_context("libmp3lame", "w")
        self._codec.sample_rate = _OUTPUT.sample_rate
        self._codec.layout = "mono"
        self._codec.format = "s16p"
        self._codec.bit_rate = 128000
        self._codec.open()
        if self._codec.frame_size != _OUTPUT.nominal_frame_samples:
            raise RuntimeError("Unexpected MP3 encoder frame size")
        self._converter: PcmFrameConverter | None = None

    def encode_silence(self, frames: int) -> bytes:
        """Supply complete silent frames at the encoder's output rate."""
        return self.encode(bytes(frames * _OUTPUT.nominal_frame_bytes), _OUTPUT)

    def encode(self, pcm: bytes, fmt: AudioFormat) -> bytes:
        if self._converter is None or self._converter.src != fmt:
            self._converter = PcmFrameConverter(fmt, _OUTPUT)
        output = bytearray()
        for samples in self._converter.convert(pcm, variable_input=True):
            frame = self._frame(format="s16p", layout="mono", samples=self._codec.frame_size)
            frame.sample_rate = _OUTPUT.sample_rate
            frame.planes[0].update(samples)
            for packet in self._codec.encode(frame):
                output.extend(bytes(packet))
        return bytes(output)
