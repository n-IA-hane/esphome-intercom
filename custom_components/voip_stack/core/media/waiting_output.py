# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Clock waiting cues on the negotiated output without replacing the participant."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing

from ..audio_format import LOCAL_PCM_FORMAT, AudioFormat, PcmFormat
from ..audio_pcm import PcmFrameConverter
from ..task_runtime import create_deferred_task
from ..utilities.queue_utils import put_drop_oldest
from .pcm_playout import PcmPlayout

_LOGGER = logging.getLogger(__name__)


class ProgressFrames:
    """Bound provisional audio to 200 ms on the existing local PCM clock."""

    def __init__(self) -> None:
        self.frames: asyncio.Queue[bytes] = asyncio.Queue(maxsize=10)

    def feed(self, pcm: bytes) -> None:
        put_drop_oldest(self.frames, pcm)

    async def stream(self) -> AsyncGenerator[bytes]:
        while True:
            yield await self.frames.get()


def audible(pcm: bytes, fmt: AudioFormat) -> bool:
    """Ignore zero PCM and the +/-8 offset of decoded A-law silence."""
    if fmt.pcm_format == PcmFormat.S16LE:
        return any(abs(value) > 8 for value in memoryview(pcm).cast("h"))
    return any(pcm)


class WaitingOutput:
    """One local generator paced on the receiving port's accepted clock.

    Packet bridges run this in the audio worker. Native document pairs use
    their existing frame ports. The bridge still owns both input attachments.
    """

    def __init__(self) -> None:
        self.target: object | None = None
        self.kind = ""
        self.progress: ProgressFrames | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._pending: tuple[PcmPlayout, Callable[[], None]] | None = None

    def defer_for_voice(self, playout: PcmPlayout, start: Callable[[], None]) -> bool:
        """Keep the live microphone's playout clock until its last audible frame."""
        if any(audible(frame, playout.audio_format) for frame in playout.frames):
            self._pending = (playout, start)
            return True
        return False

    def on_playout_tick(self) -> None:
        if self._pending is not None:
            playout, start = self._pending
            if not any(audible(frame, playout.audio_format) for frame in playout.frames):
                self._pending = None
                start()

    def stop(self) -> None:
        self._pending = None
        self.target = None
        self.kind = ""
        self.progress = None
        for task in self._tasks:
            task.cancel()

    async def close(self) -> None:
        self.stop()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    def suppress(self, target: object, pcm: bytes, fmt: AudioFormat, *, comfort: bool = False) -> bool:
        """Only transfer ringback may yield to the previous speaker's voice."""
        if self.target is not target:
            return False
        if self.kind != "ringback" or comfort or not audible(pcm, fmt):
            return True
        self.stop()
        return False

    def feed(self, pcm: bytes) -> None:
        if self.progress is not None:
            self.progress.feed(pcm)

    def start(self, target: object, kind: str, country: str, *,
              current: Callable[[], bool], output_format: Callable[[], AudioFormat],
              send: Callable[[bytes, AudioFormat], object]) -> None:
        self.stop()
        self.target = target
        self.kind = kind
        progress = self.progress = ProgressFrames() if kind == "progress" else None

        async def run() -> None:
            from ..waiting_tone import busy_audio, hold_tone_audio, ringback_audio
            loop = asyncio.get_running_loop()
            converter = None
            deadline = loop.time()
            if kind == "ringback":
                # Wait until the next complete playout interval. Live speech
                # arriving on the existing bridge then wins before the first
                # local frame, including a one-turn 180 followed by a 200.
                deadline += max(LOCAL_PCM_FORMAT.frame_ms, output_format().frame_ms) / 1000
            audio = (progress.stream() if progress is not None else
                     busy_audio() if kind == "busy" else
                     hold_tone_audio() if kind == "hold" else ringback_audio(country))
            async with aclosing(audio) as source:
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
                # Losing a cue cannot release the call's microphone gate.
                _LOGGER.warning("Waiting audio stopped (%s)", type(error).__name__)

        task = create_deferred_task(run(), name="voip-conversation-wait")
        self._tasks.add(task)
        task.add_done_callback(finished)
