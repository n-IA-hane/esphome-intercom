"""Write incoming PCM straight to the final Ogg Opus voicemail on the I/O worker."""

from __future__ import annotations

import os
from pathlib import Path

from .audio_format import AudioFormat
from .audio_pcm import PcmFrameConverter

_OUTPUT = AudioFormat(48000, frame_ms=20)
_SILENCE = bytes(_OUTPUT.nominal_frame_bytes)


class OpusRecorder:
    def __init__(self, path: Path) -> None:
        import av

        self.path = path
        self.samples = 0
        self.converter: PcmFrameConverter | None = None
        self.file = os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb", buffering=0)
        try:
            self.container = av.open(self.file, "w", format="ogg",
                                     options={"page_duration": "200000", "flush_packets": "1"})
            self.encoder = self.container.add_stream("libopus", rate=48000)
            self.encoder.layout = "mono"
            self.encoder.bit_rate = 32000
        except BaseException:
            self.file.close()
            path.unlink(missing_ok=True)
            raise

    def _encode(self, pcm: bytes) -> None:
        from av import AudioFrame

        frame = AudioFrame(format="s16", layout="mono", samples=len(pcm) // 2)
        frame.sample_rate = 48000
        frame.pts = self.samples
        frame.planes[0].update(pcm)
        self.container.mux(self.encoder.encode(frame))
        self.samples += frame.samples

    def _drain(self) -> None:
        if self.converter and self.converter.has_pending_pcm:
            self._encode(self.converter.drain_pending_pcm())

    def write(self, pcm: bytes, fmt: AudioFormat, offset: float) -> None:
        start = round(offset * 48000)
        pending = self.converter.pending_samples if self.converter else 0
        # Match the recording clock: normal packet jitter is not a gap in speech.
        end = self.samples + pending
        if not self.converter or fmt != self.converter.src or start > end + 4800:
            self._drain()
            if self.converter is None:
                start = 0
            while self.samples < start:
                self._encode(_SILENCE[:2 * (start - self.samples)])
            self.converter = PcmFrameConverter(fmt, _OUTPUT)
        for frame in self.converter.convert(pcm, variable_input=True):
            self._encode(frame)

    def finish(self) -> int:
        try:
            with self.container:
                self._drain()
                if self.samples:
                    self.container.mux(self.encoder.encode(None))
            if self.samples:
                os.fsync(self.file.fileno())
        finally:
            self.file.close()
            if not self.samples:
                self.path.unlink(missing_ok=True)
        return self.samples
