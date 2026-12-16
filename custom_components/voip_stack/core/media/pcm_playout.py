# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Buffer discontinuous capture for a clocked PCM sink."""

from collections import deque
from collections.abc import MutableMapping

import numpy as np

from ..audio_format import AudioFormat
from ..audio_pcm import _decode_frame, _encode_frame


_PLAYOUT_TARGET_MS = 60
_PLAYOUT_MAX_MS = 200


def _conceal_pcm_frame(last_pcm: bytes, frame_bytes: int, audio_format: AudioFormat | None = None) -> bytes:
    """Decay each channel's last signed sample to silence in the actual PCM."""
    audio_format = audio_format or AudioFormat()
    stride = audio_format.container_bytes_per_sample * audio_format.channels
    if frame_bytes % stride:
        raise ValueError("concealed PCM must contain complete channel frames")
    if frame_bytes < stride or not last_pcm:
        return bytes(frame_bytes)
    last = _decode_frame(last_pcm[-stride:], audio_format)
    samples = frame_bytes // stride
    gain = (samples - np.arange(samples) - 1) / samples
    return _encode_frame(last * gain, audio_format)


def _fade_in_pcm_frame(pcm: bytes, fade_samples: int, audio_format: AudioFormat | None = None) -> bytes:
    """Fade recovered channel frames together using their signed PCM format."""
    audio_format = audio_format or AudioFormat()
    samples = min(len(pcm) // (audio_format.container_bytes_per_sample * audio_format.channels), max(0, fade_samples))
    if samples == 0:
        return pcm
    output = _decode_frame(pcm, audio_format)
    output[:, :samples] *= (np.arange(samples) + 1) / samples
    return _encode_frame(output, audio_format)


class PcmPlayout:
    """Bound one connection's captured PCM while its RTP clock keeps ticking."""

    def __init__(self, audio_format: AudioFormat, counters: MutableMapping[str, int]) -> None:
        self.frames: deque[bytes] = deque()
        self.counters = counters
        self.reconfigure(audio_format)
        self.restart_prefill()

    def reconfigure(self, audio_format: AudioFormat) -> None:
        self.frames.clear()
        self.audio_format = audio_format
        self.frame_ms = max(1.0, float(audio_format.frame_ms))
        self.target_frames = max(1, int(_PLAYOUT_TARGET_MS // self.frame_ms))
        self.max_frames = max(
            self.target_frames, int(_PLAYOUT_MAX_MS // self.frame_ms)
        )
        self.silence_pcm = bytes(int(audio_format.nominal_frame_bytes))
        self.last_pcm = b""
        self.plc_active = False

    def restart_prefill(self) -> None:
        self.started = False
        self.prefill_frames = 0

    def append(self, pcm: bytes) -> None:
        self.frames.append(pcm)
        limit = self.target_frames if self.plc_active else self.max_frames
        while len(self.frames) > limit:
            self.frames.popleft()
            self.counters["tx_playout_late_discard"] += 1
        self.counters["tx_playout_depth"] = len(self.frames)
        self.counters["tx_playout_peak"] = max(
            self.counters["tx_playout_peak"], len(self.frames)
        )

    def next_frame(self, sample_rate: int) -> bytes:
        if not self.started and self.frames:
            self.prefill_frames += 1
            self.started = (
                len(self.frames) >= self.target_frames
                or self.prefill_frames >= self.target_frames
            )
        if not self.started:
            return self.silence_pcm
        if self.frames:
            pcm = self.frames.popleft()
            if self.plc_active:
                pcm = _fade_in_pcm_frame(pcm, self.audio_format.sample_rate * 2 // 1000, self.audio_format)
            self.plc_active = False
        else:
            pcm = (
                self.silence_pcm
                if self.plc_active
                else _conceal_pcm_frame(self.last_pcm, len(self.silence_pcm), self.audio_format)
            )
            self.plc_active = True
            self.counters["tx_playout_plc"] += 1
        self.last_pcm = pcm
        return pcm
