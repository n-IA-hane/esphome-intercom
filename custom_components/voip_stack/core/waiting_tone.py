# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Call progress on the existing PCM clock. Cadences match the dashboard."""

from collections.abc import AsyncGenerator
from functools import cache

import numpy as np

from .audio_format import LOCAL_PCM_FORMAT

WAITING_TONE_MS = 140
_BUSY_CADENCE_MS = (240, 240)
TRANSFER_FAILURE_SECONDS = 3 * sum(_BUSY_CADENCE_MS) / 1000


@cache
def _tone(frequencies: tuple[int, ...], duration_ms: int) -> bytes:
    rate = LOCAL_PCM_FORMAT.sample_rate
    count = rate * duration_ms // 1000
    samples = np.arange(count)
    fade = rate // 100
    envelope = np.minimum(np.minimum(samples, count - 1 - samples), fade) / fade
    wave = sum(np.sin(2 * np.pi * hz / rate * samples) for hz in frequencies)
    return bytes(np.rint(wave * (2000 / len(frequencies)) * envelope).astype("<i2"))


def waiting_tone() -> bytes:
    """One quiet 660 Hz cue, with 10 ms fades and whole playback frames."""
    return _tone((660,), WAITING_TONE_MS)


_DOUBLE_RING = ((400, 450), (400, 200, 400, 2000))
_RINGBACK = {
    "US": ((440, 480), (2000, 4000)), "CA": ((440, 480), (2000, 4000)),
    "GB": _DOUBLE_RING, "AU": _DOUBLE_RING,
    "AT": ((420,), (1000, 5000)), "PT": ((425,), (1000, 5000)),
    "FR": ((440,), (1500, 3500)), "SA": ((425,), (1200, 4600)),
}


async def _cadence(frequencies: tuple[int, ...], intervals: tuple[int, ...]) -> AsyncGenerator[bytes]:
    """The consumer owns timing and cancellation. Reuse the quiet frames."""
    frame = LOCAL_PCM_FORMAT.nominal_frame_bytes
    silence = bytes(frame)
    # Separate forwarded speech from the local encoder. With Opus the
    # decoder can otherwise predict the first tone from the last talker.
    yield silence
    while True:
        for index, ms in enumerate(intervals):
            if index % 2:
                for _ in range(int(ms // LOCAL_PCM_FORMAT.frame_ms)):
                    yield silence
            else:
                audio = _tone(frequencies, ms)
                for offset in range(0, len(audio), frame):
                    yield audio[offset:offset + frame]


def ringback_audio(country: str = "") -> AsyncGenerator[bytes]:
    """Return a ringing indication for a caller who has already been answered."""
    return _cadence(*_RINGBACK.get(country.upper(), ((425,), (1000, 4000))))


def hold_tone_audio() -> AsyncGenerator[bytes]:
    """Use the ordinary waiting cue every ten seconds during a hold."""
    return _cadence((660,), (WAITING_TONE_MS, 10000 - WAITING_TONE_MS))


def busy_audio() -> AsyncGenerator[bytes]:
    """Indicate an unsuccessful transfer after the referring phone has left."""
    return _cadence((425,), _BUSY_CADENCE_MS)
