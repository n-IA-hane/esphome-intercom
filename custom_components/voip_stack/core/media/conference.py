# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Shared conference clock, bounded input and N-1 PCM mixing."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
import logging
import time
from typing import Protocol

import numpy as np

from ..audio_format import AudioFormat, LOCAL_PCM_FORMAT
from ..audio_pcm import limit_pcm_sum

_LOGGER = logging.getLogger(__name__)

CONFERENCE_FORMAT = LOCAL_PCM_FORMAT
CONFERENCE_FRAME_BYTES = CONFERENCE_FORMAT.nominal_frame_bytes
CONFERENCE_TICK_S = CONFERENCE_FORMAT.frame_ms / 1000.0
_CONFERENCE_SILENCE = b"\x00" * CONFERENCE_FRAME_BYTES


def _silence() -> bytes:
    return _CONFERENCE_SILENCE


def mix_frames(frames: list[bytes]) -> list[bytes]:
    """Return an N-1 mix for each input 16 kHz s16le mono frame."""
    if not frames:
        return []
    normalized = [frame if len(frame) == CONFERENCE_FRAME_BYTES else _silence() for frame in frames]
    decoded = np.stack([np.frombuffer(frame, dtype="<i2") for frame in normalized]).astype(np.int32)
    mixed = decoded.sum(axis=0, dtype=np.int32)[None, :] - decoded
    return [limit_pcm_sum(row) for row in mixed]


class _Attachment(Protocol):
    @property
    def current(self) -> bool: ...


class _Output(Protocol):
    @property
    def can_send(self) -> bool: ...
    def tick_pcm(self) -> None: ...
    def send_pcm(self, frame: bytes, fmt: AudioFormat, /) -> int | None: ...


class _Member[Key](Protocol):
    @property
    def call_id(self) -> Key: ...
    @property
    def attachment(self) -> _Attachment | None: ...
    @property
    def media(self) -> _Output: ...
    in_fifo: list[bytes]
    dropped_frames: int
    tx_suppressed: int


type MixerClock = Callable[[], float]
type MixerSleep = Callable[[float], Awaitable[None]]
type MixFrames = Callable[[list[bytes]], list[bytes]]


class ConferenceMixer[Key: (str, int) = str]:
    """Mix the current consumer of each permanent port on one room clock."""

    name: str | int
    legs: Mapping[Key, _Member[Key]]
    _closed: bool

    def _clear_input(self, leg: _Member[Key]) -> None:
        leg.dropped_frames += len(leg.in_fifo)
        leg.in_fifo.clear()

    def _receive_pcm(self, leg: _Member[Key], pcm: bytes) -> None:
        if self.legs.get(leg.call_id) is not leg or self._closed:
            return
        if len(leg.in_fifo) >= 3:
            leg.in_fifo.pop(0)
            leg.dropped_frames += 1
        leg.in_fifo.append(pcm)

    def _input_frame(self, leg: _Member[Key]) -> bytes:
        """The media engine supplies CN on the mixer's existing pacing tick."""
        if leg.attachment is None or not leg.attachment.current:
            self._clear_input(leg)
            return _silence()
        if not leg.in_fifo:
            leg.media.tick_pcm()
        return leg.in_fifo.pop(0) if leg.in_fifo else _silence()

    async def _mix_loop(self, *, clock: MixerClock = time.monotonic,
                        sleep: MixerSleep = asyncio.sleep, mix: MixFrames = mix_frames) -> None:
        next_deadline = clock()
        while self.legs:
            now = clock()
            if now < next_deadline:
                await sleep(next_deadline - now)
            else:
                await sleep(0)
                if now - next_deadline > CONFERENCE_TICK_S:
                    # Never replay missed mixer ticks as a burst. Late audio
                    # is less useful than current audio in a live room.
                    next_deadline = now
            next_deadline += CONFERENCE_TICK_S
            leg_items = list(self.legs.items())
            input_frames = [self._input_frame(leg) for _call_id, leg in leg_items]
            for (_call_id, leg), mixed in zip(leg_items, mix(input_frames), strict=True):
                if leg.attachment is not None and leg.attachment.current:
                    if not leg.media.can_send:
                        leg.tx_suppressed += 1
                    try:
                        leg.media.send_pcm(mixed, CONFERENCE_FORMAT)
                    except Exception as err:
                        leg.dropped_frames += 1
                        _LOGGER.debug("Conference media send failed room=%s call_id=%s: %s",
                            self.name, leg.call_id, err)
