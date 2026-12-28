# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Playback owned by one committed PCM attachment and application.

Applications choose content and error policy. This owner handles repetition,
drain, interruption and exact-resource retirement for both prompts and hold
audio. An old stop never clears audio queued by a new application.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import aclosing
from collections.abc import AsyncGenerator, Callable
from typing import Protocol, TYPE_CHECKING

from ...core.audio_format import AudioFormat
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.trace import call_progress
from ..call.application import ApplicationHost, AudioStream

if TYPE_CHECKING:
    from ..call.connection_ports import CurrentAttachment

_LOGGER = logging.getLogger(__name__)


class PlaybackMedia(Protocol):
    """The concrete attachment operations consumed by the one playback owner."""

    @property
    def application(self) -> ApplicationHost | None: ...
    @property
    def _attachment(self) -> CurrentAttachment | None: ...
    @property
    def closed(self) -> asyncio.Event: ...
    async def play_pcm_stream(self, chunks: AudioStream, *, source_format: AudioFormat | None = None) -> None: ...
    async def drain_output(self) -> None: ...
    def discard_output(self) -> None: ...


class PlaybackRevoked(RuntimeError):
    pass


class PlaybackLease:
    def __init__(self, owner: AttachmentPlayback, application: ApplicationHost, source: Callable[[], AudioStream], *,
                 repeat: bool, source_format: AudioFormat | None, on_error: Callable[[Exception], None] | None) -> None:
        self.owner, self.application, self.source = owner, application, source
        self.attachment = owner.media._attachment
        self.control = application.session.control
        self.repeat, self.source_format, self.on_error = repeat, source_format, on_error
        self.task: asyncio.Task[None] | None = None
        self.interrupted = False
        self.error: Exception | None = None
        self._initial_silence: int | None = None
        self._gap_packets = 0

    def observe_playout(self, silence: int) -> None:
        """Count empty output ticks only between acknowledgements of this prompt."""
        if self._initial_silence is None:
            self._initial_silence = silence
        self._gap_packets = silence - self._initial_silence

    @property
    def current(self) -> bool:
        media, session = self.owner.media, self.application.session
        return (self.owner.active is self and media.application is self.application
                and media._attachment is self.attachment and self.attachment is not None
                and self.attachment.current and not media.closed.is_set()
                and session.live and session.control is self.control
                and self.control.application is self.application)

    def interrupt(self) -> None:
        self.interrupted = True
        self.owner.cancel(self)

    async def stop(self) -> None:
        self.owner.cancel(self)
        if self.task is not None and self.task is not asyncio.current_task():
            await async_wait_for_cleanup(asyncio.gather(self.task, return_exceptions=True))

    async def _run(self) -> None:
        try:
            while self.current:
                frames = False
                async with aclosing(self.source()) as source:
                    async def observed() -> AsyncGenerator[bytes, None]:
                        nonlocal frames
                        async for chunk in source:
                            if not self.current:
                                raise PlaybackRevoked("The playback attachment has changed")
                            frames = frames or bool(chunk)
                            yield chunk
                    if self.source_format is None:
                        await self.owner.media.play_pcm_stream(observed())
                    else:
                        await self.owner.media.play_pcm_stream(observed(), source_format=self.source_format)
                    if not self.current:
                        raise PlaybackRevoked("The playback attachment has changed")
                    await self.owner.media.drain_output()
                if self.repeat and not frames:
                    raise ValueError("The hold recording contains no audio")
                if not self.repeat:
                    if self._gap_packets > 0 and self.current:
                        call_progress(_LOGGER, self.application.session.generation,
                                      "%s | Audio ran out during playback. Sent %s silent packets",
                                      self.application.owner, self._gap_packets)
                    return
        except PlaybackRevoked:
            return
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.error = error
            if self.on_error is None:
                raise
            if self.current:
                self.on_error(error)
        finally:
            self.owner.release(self)


class AttachmentPlayback:
    def __init__(self, media: PlaybackMedia) -> None:
        self.media = media
        self.active: PlaybackLease | None = None

    def start(self, application: ApplicationHost, source: Callable[[], AudioStream], *,
              repeat: bool = False, source_format: AudioFormat | None = None,
              on_error: Callable[[Exception], None] | None = None,
              name: str = "attachment-playback") -> PlaybackLease:
        """Start one source on the exact committed application attachment."""
        if self.active is not None:
            if self.active.current:
                raise RuntimeError("The attachment already has a playback producer")
            self.cancel(self.active)
        lease = PlaybackLease(self, application, source, repeat=repeat,
            source_format=source_format, on_error=on_error)
        self.active = lease
        if not lease.current:
            self.active = None
            raise PlaybackRevoked("The application no longer owns this playback attachment")
        lease.task = application.session.create_task(lease._run(), name=name)
        return lease

    def cancel(self, lease: PlaybackLease) -> None:
        # Flush while the captured producer still owns this output, before
        # any await. A caller returning later cannot flush a successor.
        if self.active is lease:
            if lease.current:
                self.media.discard_output()
            self.active = None
        if lease.task is not None and lease.task is not asyncio.current_task() and not lease.task.done():
            lease.task.cancel()

    def release(self, lease: PlaybackLease) -> None:
        if self.active is lease:
            if lease.current and lease.error is not None:
                self.media.discard_output()
            self.active = None

    def cancel_all(self) -> asyncio.Task[None] | None:
        lease = self.active
        if lease is not None:
            self.cancel(lease)
        return lease.task if lease is not None else None
