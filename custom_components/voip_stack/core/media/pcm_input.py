# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One revocable consumer of a bounded decoded PCM queue."""

from __future__ import annotations

import asyncio
from collections.abc import Callable


class PcmInput:
    def __init__(self, queue: asyncio.Queue[bytes], release: Callable[[], None]) -> None:
        self._queue = queue
        self._release: Callable[[], None] | None = release

    def __aiter__(self) -> PcmInput:
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._queue.get()
        except asyncio.QueueShutDown:
            raise StopAsyncIteration from None

    def read_live_frame(self, *, max_backlog: int) -> bytes | None:
        """Take one frame on a mixer's clock without waiting for a silent peer."""
        try:
            while self._queue.qsize() > max_backlog:
                self._queue.get_nowait()
            return self._queue.get_nowait()
        except (asyncio.QueueEmpty, asyncio.QueueShutDown):
            return None

    def close(self) -> None:
        """Wake this reader without consuming frames queued for a successor."""
        release, self._release = self._release, None
        if release is not None:
            self._queue.shutdown(immediate=True)
            release()
