# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Clock waiting cues on the negotiated output without replacing the participant."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import aclosing

from ..audio_format import LOCAL_PCM_FORMAT, AudioFormat, PcmFormat
from ..audio_pcm import PcmFrameConverter
from ..task_runtime import create_deferred_task

_LOGGER = logging.getLogger(__name__)


class WaitingOutput:
    """One local generator paced on the receiving port's accepted clock.

    Packet bridges run this in the audio worker. Native document pairs use
    their existing frame ports. The bridge still owns both input attachments.
    """

    def __init__(self) -> None:
        self.target: object | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    def stop(self) -> None:
        self.target = None
        for task in self._tasks:
            task.cancel()

    async def close(self) -> None:
        self.stop()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def suppress(self, target: object, pcm: bytes, fmt: AudioFormat, *, comfort: bool = False) -> bool:
        """Prioritize remote hold music and an operator still speaking during REFER."""
        if self.target is not target:
            return False
        if comfort:
            return True
        # A-law's decoded silence is +/-8. Do not treat it as music.
        if fmt.pcm_format == PcmFormat.S16LE:
            audible = any(abs(value) > 8 for value in memoryview(pcm).cast("h"))
        else:
            audible = any(pcm)
        if audible:
            self.stop()
        return not audible

    def start(self, target: object, kind: str, country: str, *,
              current: Callable[[], bool], output_format: Callable[[], AudioFormat],
              send: Callable[[bytes, AudioFormat], object]) -> None:
        self.stop()
        self.target = target

        async def run() -> None:
            from ..waiting_tone import hold_tone_audio, ringback_audio
            loop = asyncio.get_running_loop()
            converter = None
            deadline = loop.time()
            async with aclosing(hold_tone_audio() if kind == "hold" else ringback_audio(country)) as source:
                async for pcm in source:
                    if not current():
                        return
                    fmt = output_format()
                    if converter is None or converter.dst != fmt:
                        converter = PcmFrameConverter(LOCAL_PCM_FORMAT, fmt)
                    for frame in converter.convert(pcm):
                        await asyncio.sleep(max(0, deadline - loop.time()))
                        if not current() or self.target is not target:
                            return
                        if output_format() != fmt:
                            break
                        send(frame, fmt)
                        # Avoid a burst after event-loop stalls.
                        interval = fmt.frame_ms / 1000
                        deadline = max(deadline + interval, loop.time() + interval / 2)

        def finished(task: asyncio.Task[None]) -> None:
            self._tasks.discard(task)
            if not task.cancelled() and (error := task.exception()) is not None:
                if not self._tasks:
                    self.target = None
                _LOGGER.warning("Waiting audio stopped (%s)", type(error).__name__)

        task = create_deferred_task(run(), name="voip-conversation-wait")
        self._tasks.add(task)
        task.add_done_callback(finished)
