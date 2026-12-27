# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Encoded document frames attached to one permanent accepted SIP video leg.

Only the remote SIP participation has RTP/RTCP state. The document contributes
access units on its existing frame port. Codec admission, packetization,
reordering, feedback and keepalives are the same workers used by the wire
video adapter; this component owns their replaceable consumer attachments.
"""

from __future__ import annotations

from .video_receive_state import bind_receive_state

import asyncio
from collections.abc import Callable
from functools import partial
import logging
from typing import Protocol

from ...core.task_cleanup import async_wait_for_cleanup
from ...core import rtp, sdp
from ...core.transactions import preserve
from ...core.video_rtcp import (
    build_fir, build_pli, build_receiver_compound, build_sender_compound, parse_compound,
)
from ...core.video_rtp import RtpSenderState
from .frame_video_port import FrameVideoFormat
from ...pbx.bridge.media_leg import MediaConnection, StaleMediaConnection
from .video_codec_session import VideoCodecSession
from .video_port import VideoCodecPort

from .video_receive import VideoReceiveHooks, VideoReceiveWorkers
from .video_receive_generation import VideoGenerationHooks, VideoGenerationUpdates
from .video_receive_state import (
    VideoReceiveRoute, VideoReceiveState, video_receive_counters,
    sync_video_reorder_counters, video_loss_requires_key_frame, log_missing_video_rtp,
)
from .video_rtcp_worker import VideoRtcpHooks, VideoRtcpWorkers
from .video_rtp_keepalive import run_symmetric_video_keepalive
from .video_ws_frames import (
    BrowserVideoSender, _VideoFrameCadence, _make_video_depacketizer,
    _VIDEO_HEADER, _VIDEO_ACCESS_UNIT, decode_browser_video_packet,
)
from .video_ws_io import _ByteBudgetQueue, _RtpVideoProtocol

_LOGGER = logging.getLogger(__name__)


class FrameJpegNormalizer(Protocol):
    async def normalize(self, access_unit: bytes, *, media_current: Callable[[], bool]) -> bytes | None: ...
    async def async_close(self) -> None: ...


def frame_format(format):
    """Retain the negotiated codec constraint, without importing RTP identity."""
    return FrameVideoFormat(format.encoding, format.clock_rate,
        codec=format.browser_codec, max_framerate=format.max_framerate,
        image_attributes=format.image_attributes)


class _FrameFeedback:
    def __init__(self, component):
        self.component = component

    async def send_json(self, control):
        if self.component.connected:
            if control.get("type") == "media_update":
                self.component.refresh_frame_contract()
            self.component.frames.notify(control)


class _FrameGeneration(VideoGenerationUpdates):
    async def prepare(self, negotiated, *, local_direction):
        if negotiated.video_format is not None and (
                (local_direction in {"sendrecv", "sendonly"} and not sdp.browser_video_send_supported(negotiated.send_video_format))
                or (local_direction in {"sendrecv", "recvonly"} and not sdp.browser_video_receive_supported(negotiated.recv_video_format))):
            raise RuntimeError("The document did not offer this video codec")
        return await super().prepare(negotiated, local_direction=local_direction)


class _StartingGeneration:
    """An accepted revision may arrive before the first worker gets CPU."""
    def __init__(self, component):
        self.component = component
        self.closed = component.closed

    async def prepare(self, negotiated, *, local_direction):
        await self.component.started.wait()
        current = self.component.codec.generation_updates
        if self.closed.is_set() or current is None or current is self:
            raise StaleMediaConnection("The document video worker did not start")
        return await current.prepare(negotiated, local_direction=local_direction)


class FrameSipVideoConnection:
    def __init__(self, session, frames, stream: VideoCodecPort, peer, *,
                 make_jpeg_normalizer: Callable[[VideoCodecSession, dict[str, int]], FrameJpegNormalizer], is_current,
                 document_direction, audio_connection=None, request_remote_keyframe=None, on_contract_changed=None):
        self.call = session
        self.make_jpeg_normalizer = make_jpeg_normalizer
        self.frames, self.stream = frames, stream
        self.leg = stream.video_leg()
        self.peer = self.leg.retained_peer(peer)
        self.is_current = is_current
        self.audio_connection = audio_connection
        self._attachment_restored = (audio_connection.attachment_restored if audio_connection is not None
                                     else asyncio.Event())
        self.direction = document_direction
        self.request_remote_keyframe = request_remote_keyframe
        self.on_contract_changed = on_contract_changed
        self._connection = self._worker = None
        self._committed = self._stopped = False
        self._previous_peer = self.leg.peer
        self._previous_contract = (frames.direction, frames.input_format, frames.output_format)
        self.closed = asyncio.Event()
        self.started = asyncio.Event()
        self._needs_keyframe = True
        self.input_frames = _ByteBudgetQueue(maxsize=3, max_bytes=4 * 1024 * 1024,
            item_size=lambda item: len(item[1]))
        self.codec = None

    @property
    def connected(self):
        return bool(self._committed and not self._stopped and self._connection
            and all(item.current for item in self._connection.attachments) and self.is_current())

    @property
    def prepared_attachments(self):
        return self._connection.prepared if self._connection is not None else ()

    async def prepare(self):
        if (self._stopped or self._committed or not self.is_current()
                or (self.direction in {"sendrecv", "sendonly"} and not sdp.browser_video_send_supported(self.peer.send_format))
                or (self.direction in {"sendrecv", "recvonly"} and not sdp.browser_video_receive_supported(self.peer.recv_format))):
            raise StaleMediaConnection("The accepted SIP video cannot attach document frames")
        self.queue = _ByteBudgetQueue(maxsize=256, max_bytes=2 * 1024 * 1024,
            item_size=lambda item: len(item[0]))
        self.rtcp_queue = _ByteBudgetQueue(maxsize=64, max_bytes=256 * 1024,
            item_size=lambda item: len(item[0]))
        self.access_units = _ByteBudgetQueue(maxsize=3, max_bytes=4 * 1024 * 1024,
            item_size=lambda item: len(item.data))
        self.protocol = _RtpVideoProtocol(self.queue,
            source_allowed=self.peer.accepts_rtp_source_host, min_datagram_bytes=rtp.RTP_HEADER_SIZE)
        self.rtcp_protocol = _RtpVideoProtocol(self.rtcp_queue,
            source_allowed=self.peer.accepts_rtcp_source_host, min_datagram_bytes=4)
        self.codec = VideoCodecSession(self.call.call_id, self.stream.local_port,
            self.peer.host, self.peer.port, self.peer.rtcp_host, self.peer.rtcp_port,
            self.peer.rtcp_port == self.peer.port, self.peer.send_format,
            self.direction, local_video_format=self.peer.recv_format,
            recv_video_formats=self.peer.recv_formats, send_video_formats=self.peer.send_formats,
            signaling_host=self.peer.signaling_host, remote_connection_held=self.peer.connection_held,
            camera_send_enabled=self.direction in {"sendrecv", "sendonly"},
            media_stream=self.stream, request_remote_keyframe=self.request_remote_keyframe,
            current_guard=lambda: self.connected)
        self.codec.generation_updates = _StartingGeneration(self)
        document = self.frames.prepare_consumer(self, self._frame, self._control)
        remote = self.stream.prepare_consumer(self.codec, self.protocol.datagram_received,
            self.rtcp_protocol.datagram_received)
        document.attachment.restored = remote.attachment.restored = self._attachment_restored
        self._connection = MediaConnection(document, remote)
        await self.stream.start()
        self.validate()
        return self

    def validate(self):
        if self._committed or self._stopped or self._connection is None or not self.is_current():
            raise StaleMediaConnection("The document/SIP video audio relation changed")
        self._connection.validate()

    def activate(self):
        attachments = tuple(prepared.attachment for prepared in self.prepared_attachments)
        if (self._stopped or len(attachments) != 2 or not self.is_current()
                or any(not item.current for item in attachments)):
            raise StaleMediaConnection("The document/SIP video consumers changed")
        self._connection.attachments = attachments
        preserve(self, "_committed", "_worker")
        preserve(self.codec, "media_attachment", "media_generation")
        preserve(self.leg, "peer", "_accepted_contract")
        preserve(self.stream, "media_generation")
        self.codec.media_attachment = attachments[1]
        self.leg.accept(self.peer)
        self.codec.media_generation = self.stream.media_generation
        self.frames.configure(self.direction, input_format=frame_format(self.peer.send_format),
            output_format=frame_format(self.peer.recv_format))
        self._committed = True
        self._worker = self.call.create_task(self._run(), name=f"frame-sip-video:{id(self):x}")
        if self.frames.document_can_send:
            self.frames.notify({"type": "force_key_frame", "feedback": "attachment"})

    def commit(self, *, document_direction=None):
        self.validate()
        try:
            if document_direction is not None:
                self._set_codec_direction(document_direction)
            self._connection.commit(flush=False)
            self.activate()
            self._connection.flush()
        except BaseException:
            self.rollback_activation()
            raise
        return self

    def _frame(self, frame, _addr):
        if not self.connected or not self.codec.can_send:
            return
        keyframe, _timestamp = self.frames.frame_header(frame)
        item = (self.codec.media_generation, frame)
        if self.input_frames.full() or not self.input_frames.can_fit(item):
            while not self.input_frames.empty():
                self.input_frames.get_nowait()
            self._needs_keyframe = True
            self.frames.notify({"type": "force_key_frame", "feedback": "backpressure"})
        if self._needs_keyframe and not keyframe:
            return
        self._needs_keyframe = False
        self.input_frames.put_nowait(item)

    def _control(self, control, _addr):
        if not self.connected:
            return
        if control == "request_key_frame" and hasattr(self, "feedback"):
            self.feedback.request_key_frame(asyncio.get_running_loop().time())
        elif control == "tx_epoch" and self.codec.rtp_source is not None:
            self.codec.rtp_source.clock.reset_browser()

    def _set_codec_direction(self, direction):
        self.direction = self.codec.local_direction = direction
        self.codec.camera_send_enabled = direction in {"sendrecv", "sendonly"}

    def set_direction(self, direction):
        if not self.connected:
            raise StaleMediaConnection("The document/SIP video relation changed")
        self._set_codec_direction(direction)
        self.frames.configure(direction)
        if self.frames.document_can_send:
            self.frames.notify({"type": "force_key_frame", "feedback": "direction"})

    def refresh_frame_contract(self):
        if not self.connected:
            return
        preserve(self, "direction", "peer")
        self.direction = "inactive" if self.codec.removed else self.codec.local_direction
        self.peer = self.leg.peer
        self.frames.configure(self.direction,
            input_format=frame_format(self.codec.send_video_format),
            output_format=frame_format(self.codec.browser_receive_format))
        if self.on_contract_changed is not None:
            self.on_contract_changed(self)

    async def _wait_until_attached(self):
        while self.call.live and not self.closed.is_set():
            if self.connected:
                return True
            audio_current = self.audio_connection is None or self.audio_connection.connected
            if (self._connection is None or
                    audio_current and all(item.current for item in self._connection.attachments)):
                # Current ports but an obsolete call or document cannot resume.
                return False
            self._attachment_restored.clear()
            await self._attachment_restored.wait()
        return False

    async def _run_attached_worker(self, worker):
        while await self._wait_until_attached():
            await worker()
            if self.connected:
                return

    async def _run(self):
        tasks = []
        normalizer = None
        try:
            if not await self._wait_until_attached():
                return
            codec = self.codec
            loop = asyncio.get_running_loop()
            route = VideoReceiveRoute.from_session(codec)
            route.latched_ssrc = self.peer.rx_ssrc
            if self.peer.rx_ssrc is not None:
                route.latched_source = (self.peer.host, self.peer.port)
            if self.peer.rtcp_source_port is not None:
                route.latched_rtcp_source = (self.peer.rtcp_host, self.peer.rtcp_source_port)
            source = self.stream.state.get("video_sender") or RtpSenderState.create(
                clock_rate=self.peer.send_format.clock_rate, now=loop.time())
            self.stream.state["video_sender"] = codec.rtp_source = source
            self.leg.receiver_ssrc = source.ssrc
            counters = self.counters = video_receive_counters(int(source.keepalives))
            state = VideoReceiveState(route, self.peer.recv_format,
                _make_video_depacketizer(self.call.call_id, self.peer.recv_format, None, ()),
                codec.media_generation, (), counters)
            bind_receive_state(self.stream, codec, state)
            self.feedback = VideoRtcpWorkers(codec, state, source.ssrc, source.clock,
                _FrameFeedback(self), asyncio.Lock(), self.closed, self.rtcp_queue, lambda: None,
                VideoRtcpHooks(build_pli, build_fir, build_receiver_compound,
                    build_sender_compound, parse_compound), loop, 5, 1, 32,
                transport=self.stream.rtcp_transport)

            sender = BrowserVideoSender(source, self.stream.rtp_transport, asyncio.Lock(),
                route.rtp_destination, loop)
            source.clock.reset_browser()
            normalizer = self.make_jpeg_normalizer(codec, counters)
            keepalive_updated = asyncio.Event()
            updates = _FrameGeneration(codec, state, None, (), self.queue, self.queue,
                self.access_units, _FrameFeedback(self), asyncio.Lock(), sender.send_lock,
                source.clock, self.closed, keepalive_updated, lambda: None,
                VideoGenerationHooks(lambda _candidate: (),
                    lambda _candidate, **_options: {"type": "media_update"}, _make_video_depacketizer,
                    on_contract_committed=self.refresh_frame_contract, retain_inactive=True))
            codec.generation_updates = updates

            def request_key_frame(now):
                # SIP may send its first frame as soon as the re-INVITE succeeds.
                # Before the browser attaches, those frames cannot be delivered.
                # Leave the feedback budget for acquire_document() in that case.
                lease = self.frames.document
                if lease is not None and lease.current and self.frames.document_can_receive:
                    self.feedback.request_key_frame(now)

            receiver = VideoReceiveWorkers(codec, state, self.queue, self.queue, self.access_units,
                self.closed, None, None, updates.refresh, request_key_frame, lambda: None,
                VideoReceiveHooks(decode_browser_video_packet, video_loss_requires_key_frame,
                    sync_video_reorder_counters), 1024 * 1024, 32,
                on_format_changed=lambda fmt: self.frames.switch_output(frame_format(fmt)))
            receiver.receive_state = self.peer.receive_state
            receiver.receive_generation = state.applied_media_generation
            self.stream.state["video_browser_receiver"] = receiver
            self.started.set()

            async def send_frames():
                cadence = _VideoFrameCadence()
                while self.connected:
                    generation, frame = await self.input_frames.get()
                    if generation != codec.media_generation:
                        counters["video_drop_error"] += 1
                        continue
                    try:
                        if not await updates.refresh(generation):
                            return
                        await sender.send_frame(frame, codec, closed=self.closed,
                            media_current=lambda: self.connected and codec.can_send
                                and codec.media_generation == generation,
                            counters=counters, cadence=cadence, store_counters=lambda: None,
                            jpeg_normalizer=normalizer)
                    except (OSError, RuntimeError, ValueError):
                        counters["video_drop_error"] += 1

            async def receive_frames():
                while self.connected:
                    frame = await self.access_units.get()
                    if self.connected:
                        self.frames.emit(_VIDEO_HEADER.pack(_VIDEO_ACCESS_UNIT,
                            int(frame.key_frame), frame.timestamp) + frame.data)

            workers = (receiver.rtp_to_access_units, send_frames, receive_frames,
                self.feedback.rtcp_reports, self.feedback.rtcp_to_browser_feedback,
                updates.run,
                partial(run_symmetric_video_keepalive, codec, closed=self.closed,
                    keepalive_updated=keepalive_updated, counters=counters, sender=sender,
                    rtp_send_lock=sender.send_lock, rtp_source=source,
                    transport=self.stream.rtp_transport, destination=route.rtp_destination,
                    store_counters=lambda: None, probe_interval=.25, probe_attempts=8,
                    refresh_interval=15))
            # Each coroutine is created only when its Call can adopt it. If
            # admission fails, later workers do not exist and the exact tasks
            # already admitted remain in this connection's teardown inventory.
            for worker in workers:
                coroutine = self._run_attached_worker(worker)
                task = self.call.create_task(coroutine,
                    name=f"frame-sip-video-worker:{id(coroutine):x}")
                tasks.append(task)
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if not task.cancelled():
                    task.result()
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.debug("Optional frame/SIP video ended call_id=%s", self.call.call_id, exc_info=True)
        finally:
            self._detach()
            for task in tasks:
                task.cancel()
            try:
                await async_wait_for_cleanup(asyncio.gather(*tasks, return_exceptions=True))
            finally:
                try:
                    if hasattr(self, "feedback"):
                        await self.feedback.stop_keyframe_requests()
                finally:
                    if normalizer is not None:
                        await normalizer.async_close()
                    if self._committed and hasattr(self, "counters"):
                        log_missing_video_rtp(_LOGGER, self.call.generation, self.codec, self.counters)

    def rollback_activation(self):
        if self._connection is None or not self._connection.rollback():
            return False
        self._committed = False
        if self.leg.peer is self.peer:
            self.leg.accept(self._previous_peer)
        direction, tx, rx = self._previous_contract
        self.frames.configure(direction, input_format=tx, output_format=rx)
        if self._worker is not None:
            self._worker.cancel()
        return True

    async def rollback(self):
        self.rollback_activation()
        await self.stop()

    def _detach(self):
        self._stopped = True
        self.closed.set()
        self.started.set()
        if self._connection is not None:
            owned = bool(self._connection.attachments and self._connection.attachments[0].current)
            if self.codec is not None and self.codec.media_attachment is not None and self.codec.media_attachment.current:
                self.leg.capture_receive()
            self._connection.detach()
            if owned:
                self.frames.configure("inactive")

    async def stop(self):
        self._detach()
        if self._worker is not None and self._worker is not asyncio.current_task():
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
