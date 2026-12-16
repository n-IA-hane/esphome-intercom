# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bounded PCM transport for a paging document."""

from __future__ import annotations

import asyncio

from ...core.audio_format import LOCAL_PCM_FORMAT
from ...core.audio_pcm import PcmFrameConverter
from ...core.media.pcm_input import PcmInput
from ...core.utilities.queue_utils import put_drop_oldest
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task


BROWSER_PAGING_PCM = LOCAL_PCM_FORMAT
_OUTPUT_FRAMES = 8
_PLAYOUT_TAIL = 0.2


class BrowserPagingMedia:
    """Bounded PCM output consumed by the existing authenticated media socket."""

    def __init__(self, playback, *, two_way=False):
        self.playback = playback
        self.can_receive = two_way
        self._reply_queue: asyncio.Queue[bytes] | None = None
        self.tx_queue = asyncio.Queue(maxsize=_OUTPUT_FRAMES)
        self.closed = asyncio.Event()
        self.can_send = True
        self.counters = {"tx_error": 0, "tx_suppressed": 0, "ws_tx": 0, "drop_direction": 0}
        self.last_output_deadline = 0.0

    @property
    def direction(self) -> str:
        return "sendrecv" if self.can_receive else "recvonly"

    def acquire_input(self) -> PcmInput:
        """Only the committed page mixer can consume this document's replies."""
        if not self.can_receive or self.closed.is_set() or self._reply_queue is not None:
            raise RuntimeError("The paging document has no available input")
        queue = self._reply_queue = asyncio.Queue(maxsize=_OUTPUT_FRAMES)

        def release() -> None:
            self._reply_queue = None

        return PcmInput(queue, release)

    def receive(self, connection: object, pcm: bytes) -> bool:
        if (self._reply_queue is None or self.closed.is_set() or not self.playback.ready_for(connection)
                or len(pcm) != BROWSER_PAGING_PCM.nominal_frame_bytes):
            return False
        put_drop_oldest(self._reply_queue, pcm)
        return True

    async def while_open(self, operation):
        if self.closed.is_set():
            if asyncio.iscoroutine(operation):
                operation.close()
            raise ConnectionError("The browser paging recipient disconnected")
        pending = asyncio.ensure_future(operation)
        ended = None
        try:
            ended = create_deferred_task(self.closed.wait(), name="voip-paging-document-disconnect")
            done, _ = await asyncio.wait({pending, ended}, return_when=asyncio.FIRST_COMPLETED)
            if ended in done or self.closed.is_set():
                raise ConnectionError("The browser paging recipient disconnected")
            return await pending
        finally:
            pending.cancel()
            children = [pending]
            if ended is not None:
                ended.cancel()
                children.append(ended)
            await async_wait_for_cleanup(asyncio.gather(*children, return_exceptions=True))

    async def _enqueue_frame(self, frame):
        """The bounded queue owns admission and interrupts puts on shutdown."""
        try:
            await self.tx_queue.put(frame)
        except asyncio.QueueShutDown as error:
            raise ConnectionError("The browser paging recipient disconnected") from error

    async def play_pcm_stream(self, chunks, *, source_format=BROWSER_PAGING_PCM):
        converter = PcmFrameConverter(source_format, BROWSER_PAGING_PCM)
        frame_bytes = source_format.nominal_frame_bytes
        pending = bytearray()
        async for chunk in chunks:
            # Bound staging even if a stream producer supplies a large chunk.
            view = memoryview(chunk)
            for offset in range(0, len(view), frame_bytes):
                pending.extend(view[offset:offset + frame_bytes])
                while len(pending) >= frame_bytes:
                    raw = bytes(pending[:frame_bytes])
                    del pending[:frame_bytes]
                    for frame in converter.convert(raw):
                        await self._enqueue_frame(frame)
        if pending:
            pending.extend(bytes(frame_bytes - len(pending)))
            for frame in converter.convert(bytes(pending)):
                await self._enqueue_frame(frame)

    async def drain_output(self):
        await self.while_open(self.tx_queue.join())
        remaining = self.last_output_deadline + _PLAYOUT_TAIL - asyncio.get_running_loop().time()
        if remaining > 0:
            await self.while_open(asyncio.sleep(remaining))

    def discard_output(self):
        while not self.tx_queue.empty():
            self.tx_queue.get_nowait()
            self.tx_queue.task_done()

    async def stop(self, _reason="ended"):
        self.closed.set()
        self.can_send = False
        # Unblock a full-queue producer without letting it refill a drained call.
        self.tx_queue.shutdown(immediate=True)
