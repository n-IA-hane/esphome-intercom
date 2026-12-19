# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Interruptible prompts and explicit menu/PIN policies on call-owned input."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from typing import Protocol

from ...core.audio_format import AudioFormat
from ..call.application import AudioStream, PlaybackHandle

from ..call.dtmf import DigitCollection, DigitCompletion, DigitPolicy, DtmfAcquisition


class PromptPlayback(Protocol):
    """Start the prompt on its already captured application attachment."""

    def __call__(self, chunks: AudioStream, *, source_format: AudioFormat | None = None) -> PlaybackHandle: ...


class CallIVR:
    """Keep the digit interrupting a prompt in the shared acquisition."""

    def __init__(self, start_playback: PromptPlayback, acquisition: DtmfAcquisition) -> None:
        self.__start_playback, self.__acquisition = start_playback, acquisition
        self.__playback: PlaybackHandle | None = None
        self.closed = False
        acquisition.on_digit(self._interrupt)

    @property
    def has_digits(self) -> bool:
        return self.__acquisition.pending

    def _interrupt(self) -> None:
        if self.__playback is not None and not self.__playback.interrupted:
            self.__playback.interrupt()

    async def play[Result](self, chunks: AudioStream, *, source_format: AudioFormat | None = None,
                           until: asyncio.Future[Result] | None = None) -> bool:
        """Return false on keypad interruption; external cancellation propagates."""
        async with aclosing(chunks):
            if self.closed or self.has_digits:
                return False
            self.__acquisition.require_current()
            playback = self.__start_playback(chunks, source_format=source_format)
            self.__playback = playback
            try:
                if playback.task is None:
                    raise RuntimeError("The playback owner did not admit its producer")
                if until is not None:
                    # The keypad deadline also bounds readiness and playback.
                    # An interrupted producer may already be closing its source.
                    await asyncio.wait((playback.task, until), return_when=asyncio.FIRST_COMPLETED)
                    if not playback.task.done() and not playback.interrupted:
                        return False
                await playback.task
                return not playback.interrupted and self.__acquisition.current
            except asyncio.CancelledError:
                waiter = asyncio.current_task()
                if (waiter is not None and waiter.cancelling()) or self.closed:
                    raise
                return False
            finally:
                if self.__playback is playback:
                    self.__playback = None
                await playback.stop()

    async def next_digit(self, timeout: float | None) -> str:
        return await self.__acquisition.next_digit(timeout)

    async def collect_digits(self, policy: DigitPolicy) -> DigitCollection:
        """Collect the interrupting key and subsequent input under one policy."""
        return await self.__acquisition.collect(policy)

    async def collect(self, *, maximum: int = 10, timeout: float | None,
                      terminator: str = "#", require_terminator: bool = False) -> str | None:
        """Menus finish on a pause or optional terminator; secrets may require it."""
        result = await self.collect_digits(DigitPolicy(maximum=maximum,
            allowed="0123456789", terminator=terminator, cancel_digit="*",
            first_digit_timeout=timeout, inter_digit_timeout=timeout,
            complete_on_pause=not require_terminator,
            complete_at_maximum=not require_terminator))
        if result.completion is DigitCompletion.CANCEL:
            return None
        if not result.received:
            raise TimeoutError("Keypad input did not complete before its deadline")
        return result.digits

    async def close(self) -> None:
        self.closed = True
        self.__acquisition.close()
        playback, self.__playback = self.__playback, None
        if playback is not None:
            await playback.stop()
