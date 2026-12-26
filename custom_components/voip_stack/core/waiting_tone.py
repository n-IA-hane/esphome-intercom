# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""A short waiting cue for existing telephone playback attachments."""

from functools import cache
import math
import struct

from .audio_format import LOCAL_PCM_FORMAT

WAITING_TONE_MS = 140


@cache
def waiting_tone() -> bytes:
    """One quiet 660 Hz cue, with 10 ms fades and whole playback frames."""
    rate = LOCAL_PCM_FORMAT.sample_rate
    count = rate * WAITING_TONE_MS // 1000
    fade = rate // 100
    return struct.pack(f"<{count}h", *(
        round(2000 * math.sin(math.tau * 660 * i / rate) * min(1, i / fade, (count - 1 - i) / fade))
        for i in range(count)
    ))
