# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Duplex PCM bridge backend for any two permanent audio ports.

Input formats and paced output clocks are independent. There is no artificial
network hop when one or both participants use document frame media.
"""

from __future__ import annotations

import asyncio
import logging
from collections import Counter
from collections.abc import Callable, Mapping
from functools import partial
from math import floor, inf, nextafter
from typing import Protocol, Self, TYPE_CHECKING, TypedDict

from ...core.media.connection import ConnectionMediaPlan
from ...core.media.pcm_playout import PcmPlayout
from ..call.connection_ports import PreparedConnectionPort
from .media_leg import MediaConnection, ReceivedDigit
from .conversation_wait import ConversationWait
from ...core.media.waiting_output import WaitingOutput
from ...core.task_cleanup import async_wait_for_cleanup
from .video import ConnectionVideoUpgrade

if TYPE_CHECKING:
    from ...core.audio_format import AudioFormat
    from ..call.leg_driver import LegDriver
    from ..call.session import CallSession, SessionHandoff


type ObservePcm = Callable[[bytes, AudioFormat], None]
type ObserverEnded = Callable[[str], None]
type Unsubscribe = Callable[[], None]


class DuplexPcmPort(Protocol):
    @property
    def input_format(self) -> AudioFormat: ...
    @property
    def output_format(self) -> AudioFormat: ...
    @property
    def counters(self) -> Mapping[str, int]: ...
    @property
    def closed(self) -> bool: ...
    @property
    def can_send(self) -> bool: ...
    @property
    def burst_capture(self) -> bool: ...
    @property
    def paced_output(self) -> bool: ...
    @property
    def queued_pcm_frames(self) -> int: ...

    async def start(self) -> None: ...
    def prepare_consumer(
        self, owner: object, *, on_pcm: ObservePcm, native_pcm: bool,
        on_dtmf: Callable[[ReceivedDigit], None], on_discontinuity: Callable[[], None],
        restored: asyncio.Event,
    ) -> PreparedConnectionPort: ...
    def observe_pcm(self, callback: ObservePcm, on_error: ObserverEnded | None = None) -> Unsubscribe: ...
    def tick_pcm(self) -> None: ...
    def queue_pcm(self, pcm: bytes, source_format: AudioFormat) -> int: ...
    def send_queued_pcm(self) -> int: ...
    def send_pcm(self, pcm: bytes, source_format: AudioFormat) -> int: ...
    def reset_pcm_input(self) -> None: ...


class RevisedPcmPort(DuplexPcmPort, Protocol):
    def prepare_consumer(
        self, owner: object, *, on_pcm: ObservePcm, native_pcm: bool, media_update: PcmRevision | None = None,
        on_dtmf: Callable[[ReceivedDigit], None], on_discontinuity: Callable[[], None],
        restored: asyncio.Event,
    ) -> PreparedConnectionPort: ...


class PcmRevision(Protocol):
    @property
    def leg(self) -> RevisedPcmPort: ...


class ConnectionVideo(Protocol):
    @property
    def prepared_attachments(self) -> tuple[PreparedConnectionPort, ...]: ...
    async def prepare(self) -> object: ...
    def activate(self) -> None: ...
    async def stop(self) -> None: ...


class PcmConnectionSnapshot(TypedDict):
    pcm_pair: bool
    left: dict[str, int]
    right: dict[str, int]


_LOGGER = logging.getLogger(__name__)


class PcmDuplexConnection:
    def __init__(self, session: CallSession, left: DuplexPcmPort, right: DuplexPcmPort, *,
                 on_dtmf: Callable[[str, str, str], None] | None = None, provisional: bool = False,
                 media_plan: ConnectionMediaPlan | None = None) -> None:
        self.session = session
        self.media_plan = media_plan or ConnectionMediaPlan.capture(left, right)
        self.left_media, self.right_media = left, right
        self.audio_leg = right
        self.active_session: CallSession | None = None
        self.video_relay: ConnectionVideo | None = None
        self.video_attachment: ConnectionVideo | None = None
        self.on_media_route_changed = self.on_media_processing_changed = None
        self.on_dtmf = on_dtmf
        self._provisional = provisional
        self._participants: tuple[LegDriver, LegDriver] | None = None
        self._connection: MediaConnection | None = None
        self._committed = self._stopped = False
        self._clock_task: asyncio.Task[None] | None = None
        self.attachment_restored = asyncio.Event()
        self._stop_task: asyncio.Task[None] | None = None
        self.video_upgrade = ConnectionVideoUpgrade()
        self._audio_observers: dict[Unsubscribe, ObserverEnded | None] = {}
        self._playout = {
            target: PcmPlayout(source.input_format, Counter())
            for source, target in ((left, right), (right, left))
            if source.burst_capture and target.paced_output
        }
        self._dtmf_sequence = 0
        self.waiting = ConversationWait(left, right, self._select_wait, self._feed_progress)
        self.wait_output = WaitingOutput()
        self._worker_wait: tuple[object, str, str] | None = None

    def _select_wait(self, target: object | None, kind: str, country: str) -> None:
        self._worker_wait = None
        self.wait_output.stop()
        if self._stopped or not self._committed:
            return
        ports = (self.left_media, self.right_media)
        if self.connected:
            for port in ports:
                if (control := getattr(port, "control", None)) is not None:
                    # The media process owns both directions of this exact link.
                    control.post("waiting", target is not port, kind, country)
                    if target is not None and target is not port:
                        self._worker_wait = (target, kind, country)
                    return
        for port, prepared in zip(ports, self.prepared_attachments[:2]):
            if not prepared.attachment.current:
                continue
            if port is target and port.can_send:
                if (kind == "ringback" and (playout := self._playout.get(port)) is not None
                        and self.wait_output.defer_for_voice(playout, partial(self._select_wait, target, kind, country))):
                    return
                send = getattr(port, "send_waiting_frame", None)
                if send is None:
                    self._discontinuity(port)
                    port.reset_pcm_input()
                    send = port.send_pcm
                selected, token = port, prepared.attachment
                self.wait_output.start(selected, kind, country,
                    current=lambda: token.current and not self._stopped,
                    output_format=lambda: selected.output_format, send=send)
        for port, prepared in zip(ports, self.prepared_attachments[:2]):
            if prepared.attachment.current and (sync := getattr(port, "sync_direct", None)) is not None:
                sync()

    def _feed_progress(self, target: object, pcm: bytes) -> None:
        if not self._stopped and self._committed:
            if self.connected:
                for port in (self.left_media, self.right_media):
                    if (control := getattr(port, "control", None)) is not None:
                        control.post("waiting_pcm", data=pcm)
                        return
            if self.wait_output.target is target:
                self.wait_output.feed(pcm)

    def bind_participants(self, left: LegDriver, right: LegDriver) -> None:
        if self._connection is not None:
            raise RuntimeError("The PCM participants must precede preparation")
        self._participants = left, right

    def receive_dtmf(self, side: str, digit: str, transport: str, *, duration_ms: int = 160) -> bool:
        if not self.connected or side not in {"left", "right"}:
            return False
        if self.on_dtmf is not None:
            self.on_dtmf(side, digit, transport)
        return self.relay_dtmf(side, digit, duration_ms=duration_ms)

    def _received_dtmf(self, side: str, report: ReceivedDigit) -> None:
        if not self.connected or not report.first:
            return
        self.receive_dtmf(side, report.digit, report.transport, duration_ms=report.duration_ms)

    def relay_dtmf(self, source_side: str, digit: str, *, duration_ms: int = 160) -> bool:
        if source_side not in {"left", "right"}:
            return False
        return self.schedule_dtmf("right" if source_side == "left" else "left",
            digit, duration_ms=duration_ms) is not None

    def schedule_dtmf(self, destination_side: str, digit: str, *, duration_ms: int = 160) -> asyncio.Task[bool] | None:
        if not self.connected or not self._participants or destination_side not in {"left", "right"}:
            return None
        driver = self._participants[0 if destination_side == "left" else 1]
        connection = self._connection
        async def send() -> bool:
            if not self.connected or self._connection is not connection:
                return False
            return await driver.send_dtmf(digit, duration_ms=duration_ms)
        # Concurrent document and service commands share the destination's
        # serialized digit sender, but each has its own Call-owned completion.
        self._dtmf_sequence += 1
        return self.session.create_task(send(), name=f"connection-dtmf:{id(self):x}:{self._dtmf_sequence}")

    @property
    def media_route(self) -> str:
        return "ha_transcoding"

    @property
    def local_port(self) -> int:
        return int(getattr(self.right_media, "local_port", 0))

    @property
    def connected(self) -> bool:
        return bool(self._committed and not self._stopped and self._connection
            and len(self._connection.attachments) >= 2
            and all(attachment.current for attachment in self._connection.attachments[:2]))

    @property
    def prepared_attachments(self) -> tuple[PreparedConnectionPort, ...]:
        return self._connection.prepared if self._connection is not None else ()

    @property
    def video_components(self) -> tuple[ConnectionVideo, ...]:
        return tuple(item for item in (self.video_relay, self.video_attachment) if item is not None)

    def opposite(self, port: DuplexPcmPort) -> DuplexPcmPort:
        if port is self.left_media:
            return self.right_media
        if port is self.right_media:
            return self.left_media
        raise ValueError("Port is not a participant of this PCM connection")

    def _receive(self, target: DuplexPcmPort, pcm: bytes, format: AudioFormat) -> None:
        if not self.connected or self.wait_output.suppress(target, pcm, format):
            return
        if (control := getattr(target, "control", None)) is not None:
            control.microphone(pcm)
            return
        if (playout := self._playout.get(target)) is not None:
            playout.append(pcm)
            return
        # Backpressure remains bounded without merging the independently
        # negotiated media clocks. A 40-ms input can feed two 20-ms outputs.
        if target.queued_pcm_frames < 50:
            target.queue_pcm(pcm, format)

    def _discontinuity(self, target: DuplexPcmPort) -> None:
        if self.connected and (control := getattr(target, "control", None)) is not None:
            control.discontinuity(self.opposite(target))
            return
        if self.connected and (playout := self._playout.get(target)) is not None:
            playout.reconfigure(playout.audio_format)
            playout.restart_prefill()
            target.reset_pcm_input()

    async def prepare(self, *, audio_update: PcmRevision | None = None, **_technical_options: object) -> Self:
        if self._stopped:
            raise RuntimeError("The PCM connection has ended")
        components: list[PreparedConnectionPort] = []
        for side, source, target in (("left", self.left_media, self.right_media),
                                     ("right", self.right_media, self.left_media)):
            await source.start()
            prepare = (partial(audio_update.leg.prepare_consumer, media_update=audio_update)
                if audio_update is not None and audio_update.leg is source else source.prepare_consumer)
            components.append(prepare(self,
                on_pcm=partial(self._receive, target),
                # The accepted payload can have a different rate from this
                # port's primary codec. Only the destination converts it.
                native_pcm=True,
                on_dtmf=partial(self._received_dtmf, side),
                on_discontinuity=partial(self._discontinuity, target),
                restored=self.attachment_restored))
        for video in self.video_components:
            await video.prepare()
            components.extend(video.prepared_attachments)
        self._connection = MediaConnection(*components)
        self.validate()
        return self

    def validate(self) -> None:
        if self._stopped or self._committed or self._connection is None:
            raise RuntimeError("The PCM connection is no longer prepared")
        self._connection.validate()

    def activate(self) -> None:
        from ...core.transactions import on_rollback, preserve
        if self._stopped or self._connection is None:
            raise RuntimeError("The PCM connection has ended")
        attachments = tuple(prepared.attachment for prepared in self._connection.prepared)
        if not all(attachment.current for attachment in attachments):
            raise RuntimeError("The PCM connection did not acquire its attachments")
        preserve(self, "_committed", "_clock_task")
        on_rollback(self.rollback_activation)
        self._connection.attachments = attachments
        self.left_media.reset_pcm_input()
        self.right_media.reset_pcm_input()
        for video in self.video_components:
            video.activate()
        self._committed = True
        if self._clock_task is None:
            self._clock_task = self.session.create_task(self._clock(),
                name=f"pcm-clock:{id(self):x}")

    def commit(self, *, commit_owner: Callable[[Self], None] | None = None) -> Self:
        self.validate()
        assert self._connection is not None
        try:
            self._connection.commit(flush=False)
            self.activate()
            if commit_owner is not None:
                commit_owner(self)
            self._connection.flush()
        except BaseException:
            self.rollback_activation()
            raise
        return self

    async def _clock(self) -> None:
        loop = asyncio.get_running_loop()
        ports = tuple(port for port in (self.left_media, self.right_media)
                      if getattr(port, "control", None) is None)
        deadlines = [loop.time()] * len(ports)
        while self._committed and not self._stopped:
            if not self.connected:
                # The REFER sender can hang up after the worker started
                # ringing. Only a still-attached document can take over.
                if self._worker_wait is not None:
                    self._select_wait(*self._worker_wait)
                # A tentative handoff may return these exact attachments. Wait
                # for their restoration without clocking another owner's media.
                self.attachment_restored.clear()
                await self.attachment_restored.wait()
                deadlines = [loop.time()] * len(ports)
                continue
            await asyncio.sleep(max(0, min(deadlines) - loop.time()))
            now = loop.time()
            if not self.connected:
                continue
            for index, port in enumerate(ports):
                if not self.connected:
                    break
                if now < deadlines[index]:
                    continue
                port.tick_pcm()
                self.wait_output.on_playout_tick()
                format = port.output_format
                if self.wait_output.target is port:
                    deadlines[index] = now + format.frame_ms / 1000
                    continue
                if not port.paced_output:
                    # Forward only real complete quanta. Let the document
                    # writer consume between frames without adding a clock.
                    available = port.queued_pcm_frames
                    for frame_index in range(available):
                        if port.closed or not self.connected or not port.send_queued_pcm():
                            break
                        if frame_index + 1 < available:
                            await asyncio.sleep(0)
                elif (playout := self._playout.get(port)) is not None:
                    # Keep microphone samples at their capture rate until the
                    # current RTP encoder needs its next negotiated quantum.
                    # Early receive-only media stays an RTCP receiver. An
                    # established conversation clocks RTP even before capture,
                    # including when this early connection is promoted in place.
                    if not self._provisional or self.session.answer_committed or playout.started or playout.frames:
                        while not port.closed and not port.queued_pcm_frames:
                            port.queue_pcm(playout.next_frame(playout.audio_format.sample_rate), playout.audio_format)
                elif not port.queued_pcm_frames:
                    port.queue_pcm(bytes(format.nominal_frame_bytes), format)
                if port.paced_output:
                    port.send_queued_pcm()
                interval = format.frame_ms / 1000
                # Keep each port on its nominal grid through ordinary jitter.
                # Skip elapsed ticks after a stall instead of creating either
                # a relative clock or a burst of immediate catch-up packets.
                next_deadline = deadlines[index] + interval
                # Count a rounded boundary as elapsed so the next tick is strictly future.
                finished = nextafter(loop.time(), inf)
                if next_deadline <= finished:
                    next_deadline += (floor((finished - next_deadline) / interval) + 1) * interval
                    if next_deadline <= finished:
                        next_deadline += interval
                deadlines[index] = next_deadline

    def rollback_activation(self) -> bool:
        restored = self._connection.rollback() if self._connection is not None else False
        if restored:
            self._committed = False
            if self._clock_task is not None:
                self._clock_task.cancel()
        return restored

    async def rollback(self) -> None:
        self.rollback_activation()
        await self.stop()

    async def stop(self, *_reason: str) -> None:
        if self._stop_task is None:
            self._stopped = True
            if self._connection is not None:
                self._connection.detach()
            self.wait_output.stop()
            tasks = tuple(task for task in (self._clock_task, self.video_upgrade.close())
                if task is not None and task is not asyncio.current_task())
            for task in tasks:
                task.cancel()
            for remove, on_end in tuple(self._audio_observers.items()):
                remove()
                if on_end is not None:
                    try:
                        on_end("media_ended")
                    except Exception:
                        _LOGGER.exception("PCM observer failed while retiring its tap")

            async def finish() -> None:
                await asyncio.gather(*tasks, return_exceptions=True)
                await self.wait_output.close()
                for video in self.video_components:
                    await video.stop()

            self._stop_task = self.session.create_cleanup_task(finish(), name=f"pcm-retire:{id(self):x}")
        await async_wait_for_cleanup(self._stop_task)

    def observe_audio(self, callback: Callable[[str, bytes, AudioFormat], None],
                      on_error: ObserverEnded | None = None) -> Unsubscribe:
        def receive(side: str, pcm: bytes, format: AudioFormat) -> None:
            if self.connected:
                callback(side, pcm, format)

        def failed(reason: str) -> None:
            if remove in self._audio_observers:
                remove()
                if on_error is not None:
                    on_error(reason)

        removes = [port.observe_pcm(
            partial(receive, side), failed)
            for side, port in (("left", self.left_media), ("right", self.right_media))]

        def remove() -> None:
            self._audio_observers.pop(remove, None)
            for unsubscribe in removes:
                unsubscribe()

        self._audio_observers[remove] = on_error
        return remove

    def publish_video_connection(self, *, video_relay: ConnectionVideo | None = None,
                                 video_attachment: ConnectionVideo | None = None) -> tuple[ConnectionVideo, ...]:
        if self._connection is None:
            raise RuntimeError("The PCM connection has no prepared attachments")
        previous = self.video_components
        previous_preparations = {id(item) for component in previous for item in component.prepared_attachments}
        retained = tuple((prepared, attachment) for prepared, attachment in
            zip(self._connection.prepared, self._connection.attachments, strict=True)
            if id(prepared) not in previous_preparations)
        additions = tuple(prepared for component in (video_relay, video_attachment) if component is not None
            for prepared in component.prepared_attachments)
        attachments = tuple(prepared.attachment for prepared in additions)
        if not self.connected or any(not item.current for item in attachments):
            raise RuntimeError("The video attachment changed before publication")
        connection = MediaConnection(*(prepared for prepared, _ in retained), *additions)
        connection.attachments = (*(attachment for _, attachment in retained), *attachments)
        self._connection = connection
        self.video_relay, self.video_attachment = video_relay, video_attachment
        return previous

    def preserve_video_connection(self, handoff: SessionHandoff) -> None:
        handoff.preserve(self, "_connection", "video_relay", "video_attachment")

    def snapshot(self) -> PcmConnectionSnapshot:
        result: PcmConnectionSnapshot = {"pcm_pair": True, "left": dict(self.left_media.counters),
                  "right": dict(self.right_media.counters)}
        for port, playout in self._playout.items():
            counters = result["left"] if port is self.left_media else result["right"]
            counters.update(playout.counters)
        return result
