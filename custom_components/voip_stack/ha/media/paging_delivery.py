# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Deliver one finite HA stream or one live caller to admitted paging outputs."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import Protocol, TypedDict

from homeassistant.components import tts
from homeassistant.core import HomeAssistant

from ...apps.paging import PagingState, PagingStatus
from ...core.transactions import after_commit, on_rollback, preserve
from ...core.audio_format import LOCAL_PCM_FORMAT
from ...core.trace import call_progress
from ..runtime.entry import require_runtime_data
from ...core.audio_pcm import mix_pcm_frames
from ...core.media.pcm_input import PcmInput
from ...drivers.sip.audio_paging import LIVE_FRAMES, paging_port
from ...pbx.application import ApplicationCall
from ...pbx.call.application import AudioStream
from . import announcement_media

_LOGGER = logging.getLogger(__name__)
PAGING_OUTPUT_ENDED = "The paging output ended"
_CHUNK_BYTES = 4096
type OutputKey = tuple[str, str]


class PagingSourceData(TypedDict, total=False):
    """The validated announce service fields which select the finite source."""

    options: Mapping[str, object]
    tts_entity_id: str
    language: str
    message: str
    media: str | Mapping[str, str]


class PagingSink(Protocol):
    """A prepared paging output that owns its PCM encoder and pacing."""

    @property
    def closed(self) -> asyncio.Event: ...
    @property
    def counters(self) -> Mapping[str, int]: ...
    @property
    def can_receive(self) -> bool: ...
    def acquire_input(self) -> PcmInput: ...
    async def play_pcm_stream(self, chunks: AudioStream) -> None: ...
    async def drain_output(self) -> None: ...


@dataclass(slots=True)
class _Output:
    media: PagingSink
    close: Callable[[], Awaitable[None]]
    queue: asyncio.Queue[bytes | None] | None
    task: asyncio.Task[None] | None = None
    reply: PcmInput | None = None
    in_worker: bool = False


class PagingDelivery:
    """Own one source lifetime and the independent delivery task for each output."""

    def __init__(
        self,
        hass: HomeAssistant,
        call: ApplicationCall,
        status: PagingStatus,
        data: PagingSourceData,
        *,
        live_media: Callable[[], object] | None = None,
        live_input: Callable[[], AudioStream] | None = None,
        live_output: Callable[[AudioStream], Awaitable[None]] | None = None,
    ) -> None:
        self._hass = hass
        self._call = call
        self._status = status
        self._data = data
        self._live_media = live_media
        self._live_input = live_input
        self._live_output = live_output
        self._page = None
        self._host_reply_ready = asyncio.Event()
        self._reply_task: asyncio.Task[None] | None = None
        self._outputs: dict[OutputKey, _Output] = {}
        self._live_task: asyncio.Task[None] | None = None
        self._live_ended = False
        self._stopped = False
        self._stream: tts.ResultStream | None = None
        self._input: AsyncGenerator[bytes, None] | None = None
        self._read: asyncio.Task[bytes] | None = None
        self._input_started = False
        self._input_complete = False
        self._input_closed = asyncio.Event()
        self.deadline = 0.0
        self.source_error = ""

    @property
    def two_way(self) -> bool:
        return self._live_output is not None

    @property
    def accepting(self) -> bool:
        """Return whether this exact page can adopt a new output."""
        return self._call.current and not self._status.finishing and not self._stopped and not self._live_ended

    @property
    def has_outputs(self) -> bool:
        """Return whether any output was admitted to this page."""
        return bool(self._outputs)

    def has_account_output(self, endpoint_id: str) -> bool:
        """Return whether an account has an admitted client."""
        return any(identity == endpoint_id for identity, _ in self._outputs)

    @property
    def output_tasks(self) -> dict[OutputKey, asyncio.Task[None]]:
        """Read the tasks of committed outputs, grouped by exact candidate."""
        return {key: output.task for key, output in self._outputs.items() if output.task is not None}

    @property
    def workers(self) -> tuple[asyncio.Task[None], ...]:
        """Capture the workers joined by the page's cancellation barrier."""
        tasks = tuple(self.output_tasks.values())
        return tasks + tuple(task for task in (self._live_task, self._reply_task) if task is not None)

    async def drain(self) -> None:
        """Wait for the live caller to finish, then for every committed output."""
        if self._reply_task is not None and self._live_task is not None:
            # Admission is complete. A departing room must not end any other room.
            listeners = set(self.output_tasks.values())
            while listeners:
                done, _ = await asyncio.wait(
                    (self._live_task, self._reply_task, *listeners), return_when=asyncio.FIRST_COMPLETED
                )
                if self._reply_task in done:
                    await self._reply_task
                    return
                if self._live_task in done:
                    await self._live_task
                    return
                listeners.difference_update(done)
            return
        if self._live_task is not None:
            await self._live_task
        await asyncio.gather(*self.output_tasks.values())

    def ensure_source(self) -> None:
        """Acquire the finite HA stream before answering the first ready recipient."""
        if self.source_error:
            raise ConnectionError(self.source_error)
        if self._live_input is not None or self._stream is not None:
            return
        options = {**self._data.get("options", {}), **announcement_media.tts_audio_output()}
        try:
            if media := self._data.get("media"):
                identity = media if isinstance(media, str) else media["media_content_id"]
                self._stream = tts.async_create_audio_stream(self._hass, options)
                self._input = self._owned_media_pcm(identity)
                self._stream.async_set_audio_stream(tts.PcmFormat(16000, 2, 1), self._input)
            else:
                self._stream = tts.async_create_stream(
                    self._hass, self._data["tts_entity_id"], self._data.get("language"), options
                )
                self._stream.async_set_message(self._data["message"])
        except Exception as error:
            self.source_error = str(error)
            raise

    def accept(
        self,
        endpoint_id: str,
        candidate_id: str,
        media: PagingSink,
        close: Callable[[], Awaitable[None]],
    ) -> bool:
        """Install a prepared sink in the Dial transaction and start it after commit."""
        key = (endpoint_id, candidate_id)
        if key in self._outputs or not self.accepting:
            return False
        client = self._status.clients[endpoint_id][candidate_id]
        previous_client = client.copy()
        preserve(self._status, "state")
        output = _Output(
            media, close, asyncio.Queue(maxsize=LIVE_FRAMES) if self._live_input is not None else None
        )
        self._outputs[key] = output

        def withdraw() -> None:
            if self._outputs.get(key) is output:
                self._outputs.pop(key)
                client.clear()
                client.update(previous_client)

        def start() -> None:
            if self._outputs.get(key) is not output or not self.accepting:
                return
            output.task = self._call.spawn(
                self._play_output(key, output), name=f"voip-page-output-{endpoint_id}-{candidate_id}"
            )
            self._update_page()
            if self._live_input is not None and self._live_task is None:
                self._live_task = self._call.spawn(self._broadcast_live(self._live_input), name="paging-live-source")
                if self._live_output is not None:
                    self._reply_task = self._call.spawn(self._return_audio(self._live_output), name="paging-return")

        on_rollback(withdraw)
        client["status"] = "playing"
        self._status.state = PagingState.PLAYING
        after_commit(start)
        return True

    def _update_page(self):
        """Publish current SIP listeners and only the document slots needing HA."""
        if self._page is None:
            return
        source, epoch = self._page
        if not source.live or source.epoch != epoch:
            return
        members, documents = [], []
        for index, output in enumerate(self._outputs.values()):
            if output.task is None or output.task.done() or output.media.closed.is_set():
                continue
            port = paging_port(output.media)
            output.in_worker = port is not None and port.process is source.process
            if output.in_worker:
                members.append((port.key, port.epoch))
            else:
                documents.append(index)
        source.post("page", members, documents, self.two_way)
        if documents:
            self._host_reply_ready.set()

    async def _owned_media_pcm(self, identity: str) -> AsyncGenerator[bytes, None]:
        self._input_started = True
        used = 0
        sample_bytes = LOCAL_PCM_FORMAT.container_bytes_per_sample
        bytes_per_second = LOCAL_PCM_FORMAT.sample_rate * LOCAL_PCM_FORMAT.channels * sample_bytes
        try:
            if self._stopped or not self._call.current:
                return
            budget = int(max(0, self.deadline - self._call.time()) * bytes_per_second)
            budget -= budget % sample_bytes
            async with aclosing(announcement_media.async_audio_stream(self._hass, identity)) as chunks:
                while not self._stopped and self._call.current:
                    if self._call.time() >= self.deadline:
                        raise ConnectionError("Announcement source exceeded its duration limit")
                    read = self._read = self._call.spawn(anext(chunks), name="paging-source-read")
                    try:
                        chunk = await read
                    except StopAsyncIteration:
                        if used % sample_bytes:
                            raise ConnectionError("Announcement source ended inside a PCM sample")
                        self._input_complete = True
                        return
                    except asyncio.CancelledError:
                        if self._stopped or not self._call.current:
                            return
                        raise
                    finally:
                        await asyncio.gather(read, return_exceptions=True)
                        self._read = None
                    used += len(chunk)
                    if used > budget:
                        raise ConnectionError("Announcement source exceeded its PCM byte limit")
                    yield chunk
        except Exception as error:
            # HA consumes this iterator in a Core-owned producer. Let it see
            # EOF; the page reports the decoder error to each receiving client.
            self.source_error = str(error)
        finally:
            self._input_closed.set()

    async def _finite_chunks(self) -> AsyncGenerator[bytes, None]:
        if self._stream is None:
            raise RuntimeError("The paging output has no finite source")
        pending = bytearray()
        try:
            async with aclosing(self._stream.async_stream_result()) as chunks:
                async for chunk in chunks:
                    view = memoryview(chunk)
                    while view:
                        size = min(_CHUNK_BYTES - len(pending), len(view))
                        pending.extend(view[:size])
                        view = view[size:]
                        if len(pending) == _CHUNK_BYTES:
                            yield bytes(pending)
                            pending.clear()
            if len(pending) % LOCAL_PCM_FORMAT.container_bytes_per_sample:
                raise ConnectionError("Announcement source ended inside a PCM sample")
            if pending:
                yield bytes(pending)
            if self.source_error:
                raise ConnectionError(self.source_error)
            if self._input is not None and not self._input_complete:
                raise ConnectionError("Announcement source did not complete")
        except Exception as error:
            self.source_error = str(error)
            raise

    @staticmethod
    async def _live_chunks(queue: asyncio.Queue[bytes | None]) -> AsyncGenerator[bytes, None]:
        while (chunk := await queue.get()) is not None:
            yield chunk

    async def _play_output(self, key: OutputKey, output: _Output) -> None:
        endpoint_id, candidate_id = key
        media = output.media
        client = self._status.clients[endpoint_id][candidate_id]
        if not self._call.current or self._stopped:
            client["status"] = "stopped"
            await output.close()
            return

        async def play() -> None:
            chunks = self._finite_chunks() if output.queue is None else self._live_chunks(output.queue)
            async with aclosing(chunks):
                await media.play_pcm_stream(chunks)

        errors = media.counters["tx_error"]
        suppressed = media.counters["tx_suppressed"]
        task_key = f"{endpoint_id}:{candidate_id}"
        playback = self._call.spawn(play(), name=f"paging-output-playback:{task_key}")
        closed = self._call.spawn(media.closed.wait(), name=f"paging-output-closed:{task_key}")
        try:
            if self.two_way and media.can_receive:
                output.reply = media.acquire_input()
            target = require_runtime_data(self._hass).endpoints.get(endpoint_id)
            recipient = target.name if target else endpoint_id
            facts = self._call.facts
            if output.reply is not None:
                call_progress(_LOGGER, facts.generation, "Connected: %s <-> %s | Paging", facts.caller, recipient)
            else:
                call_progress(_LOGGER, facts.generation, "Listening: %s -> %s | Paging", facts.caller, recipient)
            done, _ = await asyncio.wait((playback, closed), return_when=asyncio.FIRST_COMPLETED)
            if closed in done:
                raise ConnectionError(PAGING_OUTPUT_ENDED)
            await playback
            await media.drain_output()
            if self.source_error:
                raise ConnectionError(self.source_error)
            if media.counters["tx_error"] != errors or media.counters["tx_suppressed"] != suppressed:
                raise ConnectionError("Paging audio could not be transmitted")
            client["status"] = "completed" if self._call.current and not self._stopped else "stopped"
        except asyncio.CancelledError:
            client["status"] = "timeout" if self._status.deadline_expired else "stopped"
        except Exception as error:
            client.update(status="failed", reason=str(error))
        finally:
            if output.reply is not None:
                output.reply.close()
                output.reply = None
            playback.cancel()
            closed.cancel()
            await asyncio.gather(playback, closed, return_exceptions=True)
            try:
                await output.close()
            except Exception as error:
                client.update(status="failed", reason=str(error))
            self._update_page()

    async def _return_audio(self, send: Callable[[AudioStream], Awaitable[None]]) -> None:
        """Only the live caller owns the return stream. Never feed replies into fanout."""
        await self._host_reply_ready.wait()
        async with aclosing(self._mixed_replies()) as frames:
            await send(frames)

    async def _mixed_replies(self) -> AsyncGenerator[bytes, None]:
        # Each attachment has already decoded and reframed to the same PCM clock.
        period = LOCAL_PCM_FORMAT.frame_ms / 1000
        deadline = self._call.time()
        while self.accepting:
            frames = []
            for index, output in enumerate(self._outputs.values()):
                if (output.in_worker or output.reply is None
                        or output.media.closed.is_set() or not output.media.can_receive):
                    continue
                frame = output.reply.read_live_frame(max_backlog=LIVE_FRAMES)
                if frame is not None and len(frame) == LOCAL_PCM_FORMAT.nominal_frame_bytes:
                    if self._page is None:
                        frames.append(frame)
                    else:
                        source, epoch = self._page
                        if source.live and source.epoch == epoch:
                            source.post("page_reply", index, data=frame)
            if frames:
                yield mix_pcm_frames(frames)
            # The caller's media port sends silence on empty ticks. Skip late ticks
            # instead of replaying a burst or holding up a different room.
            now = self._call.time()
            deadline += period
            if deadline <= now:
                deadline = now + period
            await self._call.delay(deadline - now)

    async def _broadcast_chunk(self, chunk: bytes | None) -> None:
        for (endpoint_id, candidate_id), output in tuple(self._outputs.items()):
            consumer = output.task
            queue = output.queue
            if (queue is None or consumer is None or consumer.done() or not self._call.current
                    or output.in_worker and chunk is not None):
                continue
            pending = self._call.spawn(
                queue.put(chunk), name=f"paging-live-enqueue:{endpoint_id}:{candidate_id}"
            )
            try:
                await asyncio.wait((pending, consumer), return_when=asyncio.FIRST_COMPLETED)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def _broadcast_live(self, source: Callable[[], AudioStream]) -> None:
        try:
            await self._call.answer()
            self._call.require_current()
            port = paging_port(self._live_media()) if self._live_media is not None else None
            if port is not None:
                self._page = (port, port.epoch)
                self._update_page()
            else:
                self._host_reply_ready.set()
            async with aclosing(source()) as chunks:
                async for chunk in chunks:
                    view = memoryview(chunk)
                    for offset in range(0, len(view), _CHUNK_BYTES):
                        await self._broadcast_chunk(bytes(view[offset:offset + _CHUNK_BYTES]))
        except Exception as error:
            self.source_error = str(error)
        finally:
            self._live_ended = True
            if self._page is not None:
                source_port, epoch = self._page
                self._page = None
                if source_port.live and source_port.epoch == epoch:
                    source_port.post("page")
            if self._call.current and not self._stopped:
                await self._broadcast_chunk(None)

    async def stop_source(self) -> None:
        """Release the page's decoder, then drain HA's finite stream and remove its token."""
        self._stopped = True
        try:
            if self._read is not None:
                self._read.cancel()
                await asyncio.gather(self._read, return_exceptions=True)
            if self._input is not None:
                if not self._input_started:
                    await self._input.aclose()
                    self._input_closed.set()
                await self._input_closed.wait()
                if self._stream is not None:
                    async with aclosing(self._stream.async_stream_result()) as chunks:
                        async for _ in chunks:
                            pass
        finally:
            if self._stream is not None:
                self._stream.delete()
