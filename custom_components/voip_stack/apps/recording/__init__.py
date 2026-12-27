# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Conversation recording owned by a Call resource until its archive is finalized."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ...core.audio_format import AudioFormat
from ...core.media_archive import ArchiveEntry, ArchiveWriter, MediaArchive
from ...core.task_cleanup import async_wait_for_cleanup, run_cleanup
from ...core.task_runtime import create_deferred_task
from ...pbx.account.phone_endpoint import PhoneEndpoint


@dataclass(slots=True)
class CallRecording:
    endpoint: PhoneEndpoint
    archive: MediaArchive
    writer: ArchiveWriter
    max_seconds: float | None
    finished: Callable[[CallRecording], None]
    detach: Callable[[], Awaitable[None] | None] | None = None
    task: asyncio.Task[None] | None = None
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    result: ArchiveEntry | None = None
    error: str = ""

    def start(self) -> None:
        """Register the single runner before any capture or finalization can complete."""
        if self.task is not None:
            raise RuntimeError("The recording already has a runner")
        self.task = create_deferred_task(self.run(), name=f"voip-recording-{self.writer.identity}")

    def capture(self, side: str, pcm: bytes, fmt: AudioFormat, *, captured_at: float | None = None) -> None:
        # A worker can answer just as the call is revoked or the service is
        # cancelled. Never write PCM until its Call resource is published.
        if self.task is None:
            return
        try:
            offset = None if captured_at is None else max(0.0, captured_at - self.writer.started)
            self.writer.offer(pcm, fmt, channel="caller" if side == "left" else "callee", offset=offset)
        except Exception:
            self.end("capture_error")

    def end(self, reason: str) -> None:
        if reason in {"capture_error", "decode_error", "writer_overrun"}:
            self.error = reason
        self.stopped.set()

    async def run(self) -> None:
        try:
            async with asyncio.TaskGroup() as group:
                stopped = group.create_task(self.stopped.wait())
                failed = group.create_task(self.writer.failed.wait())
                try:
                    await asyncio.wait((stopped, failed), timeout=self.max_seconds,
                        return_when=asyncio.FIRST_COMPLETED)
                finally:
                    stopped.cancel()
                    failed.cancel()
        finally:
            self.stopped.set()
            await run_cleanup(self._finalize, name=f"voip-recording-finish-{self.writer.identity}")

    async def detach_capture(self) -> None:
        detach, self.detach = self.detach, None
        if detach is not None:
            try:
                draining = detach()
                if draining is not None:
                    await draining
            except Exception:
                self.error = "capture_error"

    async def _finalize(self) -> None:
        await self.detach_capture()
        if self.error:
            self.writer.fail(self.error)
        try:
            self.result = await self.writer.finish()
        except Exception:
            self.error = "finalization_failed"
        self.error = self.error or self.writer.error
        self.finished(self)

    async def close(self, _reason: str = "stopped") -> None:
        """Wake the runner and retain the same final archive result for every waiter."""
        self.stopped.set()
        if self.task is not None and self.task is not asyncio.current_task():
            await async_wait_for_cleanup(self.task)
