# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""PCM attachment, paced workers and audio queues of an application on a permanent port."""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from collections import deque
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Mapping, MutableMapping
import contextlib
from fractions import Fraction
from math import ceil
from typing import Protocol, Self, TYPE_CHECKING

from ...core.audio_format import AudioFormat, LOCAL_PCM_FORMAT
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.task_runtime import create_deferred_task
from ...core.utilities.queue_utils import put_drop_oldest
from .attachment_playback import AttachmentPlayback
from ..call.connection_ports import CurrentAttachment, PreparedConnectionPort
from .media_leg import PcmAudioPort, ReceivedDigit
from .pcm_connection import DuplexPcmPort
from ...core.media.pcm_input import PcmInput

if TYPE_CHECKING:
    from ..call.application import AudioStream, ApplicationHost


_RX_QUEUE_FRAMES = 50
_TX_QUEUE_FRAMES = 50
# Limit a temporary speed-up to a quarter second of accumulated lateness.
_MAX_PROMPT_LATENESS = 0.250
# SIP has no playout-complete acknowledgement. Keep the existing paced RTP
# silence flowing briefly after outgoing announcements so a normal peer jitter
# buffer can render the final speech before BYE. Baresip defaults to 100-200 ms.
_OUTGOING_PLAYOUT_TAIL_SECONDS = 0.2


class ApplicationAudioPort(PcmAudioPort, DuplexPcmPort, Protocol):
    @property
    def media_generation(self) -> int: ...
    def flush_pending(self) -> None: ...


class RetirableMedia(Protocol):
    async def stop(self) -> None: ...


class ApplicationCounters(MutableMapping[str, int]):
    """Write application statistics locally and read the port's live counters."""

    def __init__(self, port: Mapping[str, int]) -> None:
        self.port = port
        self.local = dict(drop_rx_queue=0, rx_suppressed=0, tx_silence=0,
            pipeline_runs=0, speech_gate_opens=0)

    def __getitem__(self, key: str) -> int:
        return self.local[key] if key in self.local else self.port[key]

    def __setitem__(self, key: str, value: int) -> None:
        self.local[key] = value

    def __delitem__(self, key: str) -> None:
        del self.local[key]

    def __iter__(self) -> Iterator[str]:
        return iter(dict.fromkeys((*self.port, *self.local)))

    def __len__(self) -> int:
        return len(self.port.keys() | self.local.keys())


class ApplicationPcmAttachment(ABC):
    """Stream decoded PCM through the already acquired participant port."""

    def __init__(self, audio_leg: ApplicationAudioPort, session_call_id: str) -> None:
        self.audio_leg = audio_leg
        self.session_call_id = session_call_id
        self.on_dtmf: Callable[[str, str, str], None] | None = None
        self.application: ApplicationHost | None = None
        self.video_relay: RetirableMedia | None = None
        self.video_hold: RetirableMedia | None = None
        self.closed = asyncio.Event()
        self.rx_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=_RX_QUEUE_FRAMES)
        self.tx_queue: asyncio.Queue[tuple[bytes, AudioFormat]] = asyncio.Queue(maxsize=_TX_QUEUE_FRAMES)
        self._consumer_task: asyncio.Task[None] | None = None
        self._tx_task: asyncio.Task[None] | None = None
        self._input: PcmInput | None = None
        self._reply: deque[tuple[float, bytes]] | None = None
        self._start_lock, self._stop_lock = asyncio.Lock(), asyncio.Lock()
        self._cleanup_done = asyncio.Event()
        self._completed = self._accepting_input = False
        self._last_output_deadline = 0.0
        self._continued_format: AudioFormat | None = None
        self._tx_remainder: tuple[bytes, AudioFormat] | None = None
        self._prepared: PreparedConnectionPort | None = None
        self._attachment: CurrentAttachment | None = None
        self.output_playback = AttachmentPlayback(self)
        self.counters = ApplicationCounters(self.audio_leg.counters)

    receive_format = LOCAL_PCM_FORMAT

    @abstractmethod
    def make_signaling(self) -> object:
        """Supply the current application policy for a port that negotiates offers."""


    @property
    def can_receive(self) -> bool:
        return bool(self.audio_leg.can_receive)

    @property
    def can_send(self) -> bool:
        return bool(self.audio_leg.can_send)

    def observe_pcm(self, callback: Callable[[bytes, AudioFormat], None]) -> Callable[[], None]:
        return self.audio_leg.observe_pcm(callback)

    def _cancel_reply(self) -> None:
        if self._reply is not None:
            self._reply = None
            if (control := getattr(self.audio_leg, "control", None)) is not None:
                control.input(self, False)

    def _receive_pcm(self, frame: bytes, _format: AudioFormat) -> None:
        if self.closed.is_set():
            return
        # A caller on hold can send music in place of microphone audio.
        if not self.can_send and getattr(self.application, "reply_preroll_ms", 0) > 0:
            self.counters["rx_suppressed"] += 1
            return
        if self._reply is not None:
            self._reply.append((asyncio.get_running_loop().time(), frame))
            return
        if not self._accepting_input:
            self.counters["rx_suppressed"] += 1
            return
        if put_drop_oldest(self.rx_queue, frame):
            self.counters["drop_rx_queue"] += 1

    def _receive_dtmf(self, report: ReceivedDigit) -> None:
        if report.first and self.on_dtmf is not None:
            self.on_dtmf("left", report.digit, report.transport)

    async def prepare(self) -> Self:
        if self.closed.is_set() or self._cleanup_done.is_set():
            raise RuntimeError("The application audio connection has ended")
        await self.audio_leg.start()
        self._prepared = self.audio_leg.prepare_application_consumer(self,
            make_signaling=self.make_signaling,
            on_pcm=self._receive_pcm, pcm_format=self.receive_format,
            on_dtmf=self._receive_dtmf, on_discontinuity=self._drain_rx)
        return self

    def validate(self) -> None:
        if self.closed.is_set() or self._prepared is None:
            raise RuntimeError("The application audio connection is not prepared")
        self._prepared.validate()

    def commit(self) -> None:
        self.validate()
        assert self._prepared is not None
        self._attachment = self._prepared.commit(flush=False)
        self.activate()
        self._prepared.finish()
        self.audio_leg.flush_pending()

    @property
    def prepared_attachments(self) -> tuple[PreparedConnectionPort, ...]:
        return (self._prepared,) if self._prepared is not None else ()

    def activate(self) -> None:
        if self._prepared is None or not self._prepared.attachment.current:
            raise RuntimeError("The prepared application connection was not committed")
        self._attachment = self._prepared.attachment
        if self._tx_task is None or self._tx_task.done():
            self._tx_task = create_deferred_task(self._send_loop(), name=f"voip-application-pcm:{self.session_call_id}")

    async def start(self) -> None:
        async with self._start_lock:
            if self._attachment is not None and self._attachment.current:
                return
            await self.prepare()
            self.commit()

    async def stop(self) -> None:
        """Detach this app; the signaling leg keeps RTP, codecs and ports."""
        async with self._stop_lock:
            if self._cleanup_done.is_set():
                return
            self.closed.set()
            if self._input is not None:
                self._input.close()
            # A stopped sender cannot finish queued PCM. Wake both drainers
            # and blocked producers without admitting audio after detachment.
            self._release_remainder()
            self.tx_queue.shutdown(immediate=True)
            if self._attachment is not None:
                self._attachment.detach()
            current = asyncio.current_task()
            playback_task = self.output_playback.cancel_all()
            tasks = [task for task in (self._consumer_task, self._tx_task, playback_task)
                     if task is not None and task is not current]
            for task in tasks:
                task.cancel()
            async def drain() -> None:
                try:
                    await asyncio.gather(*tasks, return_exceptions=True)
                finally:
                    try:
                        if self.video_relay is not None:
                            await self.video_relay.stop()
                    finally:
                        if self.video_hold is not None:
                            await self.video_hold.stop()

            try:
                await async_wait_for_cleanup(create_deferred_task(
                    drain(), name=f"voip-application-media-close:{self.session_call_id}"))
            finally:
                self._cleanup_done.set()

    def initial_output_wait(self) -> float:
        """Maximum time to keep the first prompt queued while the port starts."""
        return 0.0

    async def _send_loop(self) -> None:
        if (control := getattr(self.audio_leg, "control", None)) is not None:
            await control.play(self)
            return
        loop = asyncio.get_running_loop()
        deadline = last_tick = interval = 0.0
        generation = self.audio_leg.media_generation
        wait = self.initial_output_wait()
        wait_until = loop.time() + wait if wait else 0.0
        while not self.closed.is_set() and self._attachment is not None and self._attachment.current:
            # Keep the media clock independent of the minimum wire spacing.
            # Even a late wake sends at most one packet per half interval.
            earliest = last_tick + interval / 2
            await asyncio.sleep(max(0, max(deadline, earliest) - loop.time()))
            if self.closed.is_set() or not self._attachment.current:
                break
            now = loop.time()
            fmt = self.audio_leg.output_format
            continuous = self._continued_format == fmt and generation == self.audio_leg.media_generation
            if not continuous and deadline < earliest:
                deadline = last_tick + interval
            if now < max(deadline, earliest):
                continue
            # Continue the normal silence clock. Release the queued audio
            # on the very next tick after the port accepts its return path.
            if wait_until and (now >= wait_until or self.audio_leg.counters.get("rtp_rx") or not self.can_receive):
                wait_until = 0.0
            interval = fmt.frame_ms / 1000
            generation = self.audio_leg.media_generation
            sent = self._emit_tick(fmt, not wait_until)
            last_tick = loop.time()
            if sent:
                self._last_output_deadline = last_tick + interval
            # Only buffered audio on this same output may recover lost time.
            # Never accelerate idle silence, a replacement prompt or a reoffer.
            more = sent and (self._tx_remainder is not None or not self.tx_queue.empty())
            self._continued_format = fmt if more else None
            late = last_tick - deadline
            if not deadline or late > _MAX_PROMPT_LATENESS or (not continuous and late >= interval / 2):
                deadline = last_tick
            deadline += interval

    def _emit_tick(self, fmt: AudioFormat, ready: bool) -> bool:
        queued = ready and (self._tx_remainder is not None or not self.tx_queue.empty())
        if queued:
            self._queue_output_tick(fmt)
        else:
            self.audio_leg.queue_pcm(bytes(fmt.nominal_frame_bytes), fmt)
            self.counters["tx_silence"] += 1
        return bool(self.audio_leg.send_queued_pcm()) and queued

    def _release_remainder(self) -> None:
        if self._tx_remainder is not None:
            self._tx_remainder = None
            self.tx_queue.task_done()

    def _queue_output_tick(self, target: AudioFormat) -> None:
        """Keep unsent samples in the application across an encoder revision."""
        remaining = Fraction(target.nominal_frame_samples, target.sample_rate)
        source = target
        while remaining > 0 and not self.audio_leg.queued_pcm_frames:
            if self._tx_remainder is None:
                if self.tx_queue.empty():
                    # Complete the last packet on the same resampler clock.
                    size = ceil(remaining * source.sample_rate) * source.container_bytes_per_sample * source.channels
                    self.audio_leg.queue_pcm(bytes(size), source)
                    break
                self._tx_remainder = self.tx_queue.get_nowait()
            pcm, source = self._tx_remainder
            stride = source.container_bytes_per_sample * source.channels
            size = ceil(remaining * source.sample_rate) * stride
            self.audio_leg.queue_pcm(pcm[:size], source)
            if len(pcm) <= size:
                self._release_remainder()
                remaining -= Fraction(len(pcm) // stride, source.sample_rate)
            else:
                self._tx_remainder = pcm[size:], source
                break

    def _drain_rx(self) -> None:
        if self._reply is not None:
            self._reply.clear()
        while not self.rx_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self.rx_queue.get_nowait()

    def acquire_input(self) -> PcmInput:
        """Open an exact reader that releases only its own receive queue."""
        if self.closed.is_set() or self._input is not None or self._accepting_input:
            raise RuntimeError("Local call audio is closed or already has an input consumer")
        reply, self._reply = self._reply, None
        self._drain_rx()
        if reply:
            earliest = asyncio.get_running_loop().time() - getattr(self.application, "reply_preroll_ms", 0) / 1000
            for timestamp, frame in reply:
                if timestamp >= earliest:
                    self.rx_queue.put_nowait(frame)

        def release() -> None:
            if self._input is reader:
                self._accepting_input = False
                if (control := getattr(self.audio_leg, "control", None)) is not None:
                    control.input(self, False)
                self._input = None
                self.rx_queue = asyncio.Queue(maxsize=_RX_QUEUE_FRAMES)

        reader = PcmInput(self.rx_queue, release)
        self._input = reader
        self._accepting_input = True
        if reply is None and (control := getattr(self.audio_leg, "control", None)) is not None:
            control.input(self, True)
        return reader

    async def input_pcm_stream(self) -> AsyncIterator[bytes]:
        """Let one application consume the existing bounded decoded input."""
        reader = self.acquire_input()
        try:
            async for frame in reader:
                yield frame
        finally:
            reader.close()

    async def _enqueue_output(self, pcm: bytes, source_format: AudioFormat) -> None:
        try:
            await self.tx_queue.put((pcm, source_format))
        except asyncio.QueueShutDown as error:
            raise ConnectionError("The call ended while queuing announcement audio") from error

    async def play_pcm_stream(self, chunks: AudioStream, *, source_format: AudioFormat | None = None) -> None:
        """Queue typed native PCM; the permanent leg performs needed conversion."""
        source_format = source_format if source_format is not None else LOCAL_PCM_FORMAT
        pending = bytearray()
        size = source_format.nominal_frame_bytes
        async for chunk in chunks:
            if self.closed.is_set():
                return
            pending.extend(chunk)
            while len(pending) >= size:
                await self._enqueue_output(bytes(pending[:size]), source_format)
                del pending[:size]
        if pending:
            pending.extend(bytes(size - len(pending)))
            await self._enqueue_output(bytes(pending), source_format)

    def start_consumer(
        self, consumer: Callable[[], Coroutine[object, object, None]], *,
        create_task: Callable[[Coroutine[object, object, None]], asyncio.Task[None]] | None = None,
    ) -> asyncio.Task[None]:
        """Attach one audio consumer without replacing the RTP transport."""
        if self.closed.is_set() or (
            self._consumer_task is not None and not self._consumer_task.done()
        ):
            raise RuntimeError("Local call media already has a consumer or is closed")
        self._consumer_task = (create_task(consumer()) if create_task is not None else
            create_deferred_task(consumer(), name=f"voip-application-input:{self.session_call_id}"))
        return self._consumer_task

    async def stop_consumer(self, *, expected: asyncio.Task[None] | None = None) -> None:
        """Detach application work while retaining the same RTP transport."""
        if expected is not None and self._consumer_task is not expected:
            return
        task, self._consumer_task = self._consumer_task, None
        self._cancel_reply()
        if self._input is not None:
            self._input.close()
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def drain_output(self) -> None:
        """Overlap replies with the end of a prompt, or protect final playout."""
        preroll = getattr(self.application, "reply_preroll_ms", 0)
        if preroll and self._input is None:
            # Only the last part of the caller's audio overlaps the next turn.
            # Never run recognition during playback, or wait for a BYE guard
            # when the call will continue. SIP hold can suspend transmission.
            self._reply = deque(maxlen=min(_RX_QUEUE_FRAMES, ceil(preroll / self.receive_format.frame_ms)))
            if (control := getattr(self.audio_leg, "control", None)) is not None:
                control.input(self, True)
        await self.tx_queue.join()
        if preroll and not self.closed.is_set():
            return
        remaining = self._last_output_deadline + _OUTGOING_PLAYOUT_TAIL_SECONDS - asyncio.get_running_loop().time()
        if remaining > 0:
            await asyncio.sleep(remaining)
        if self.closed.is_set() or not self.can_send:
            raise RuntimeError("The call ended or stopped accepting announcement audio")

    def discard_output(self) -> None:
        """Remove interrupted playback before another application takes over."""
        self._cancel_reply()
        self._continued_format = None
        if (control := getattr(self.audio_leg, "control", None)) is not None:
            control.discard(self)
        self._release_remainder()
        while not self.tx_queue.empty():
            self.tx_queue.get_nowait()
            self.tx_queue.task_done()
