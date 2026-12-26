# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Apply committed SDP generations without acquiring another media owner."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from aiohttp import web

from ...core import sdp
from ...core.video_rtp import RtpReorderBuffer, RtpTimestampClock
from ...core.utilities.queue_utils import drain_queue
from ...pbx.bridge.media_leg import StaleMediaConnection
from .video_receive_state import VideoDepacketizer, VideoReceiveState
from .video_ws_io import _ByteBudgetQueue

if TYPE_CHECKING:
    from ...pbx.runtime.registry import CallRegistry
    from .video_codec_session import VideoCodecSession


@dataclass(frozen=True, slots=True)
class VideoGenerationHooks:
    pipeline_signature: Callable[[VideoCodecSession], tuple[object, ...]]
    negotiation_payload: Callable[..., dict[str, Any]]
    make_depacketizer: Callable[[str, sdp.RtpVideoFormat, CallRegistry | None,
        tuple[bytes, ...]], VideoDepacketizer | None]
    prepare_pipeline: Callable | None = None
    on_contract_committed: Callable[[], None] | None = None
    retain_inactive: bool = False


async def close_receive_pipeline(pipeline):
    pipeline.transport.close()
    await pipeline.transcoder.async_close()


@dataclass(slots=True)
class PreparedVideoSessionUpdate:
    worker: Any
    negotiated: Any
    direction: str
    candidate: Any
    generation: int
    stream: Any
    attachment: Any
    connection_generation: int
    stream_generation: int
    depacketizer: Any = None
    pipeline: Any = None
    pipeline_signature: tuple = ()
    restart_required: bool = False
    preserve_receive: bool = False
    committed: bool = False
    released: bool = False
    retired_pipelines: list = field(default_factory=list)

    def validate(self):
        session = self.worker.session
        self.stream.validate_binding()
        if (self.committed or self.released or self.worker.closed.is_set()
                or session.generation_updates is not self.worker
                or session.media_generation != self.generation
                or session.media_stream is not self.stream
                or session.media_attachment is not self.attachment
                or not self.attachment.current
                or not getattr(session, "media_current", True)
                or self.stream.connection_generation != self.connection_generation
                or self.stream.media_generation != self.stream_generation):
            raise StaleMediaConnection("The prepared browser video generation changed")

    def discard(self):
        if not self.released:
            self.released = True
            self.worker.rtp_send_lock.release()
            self.worker.media_reset_lock.release()

    def commit(self, *, connection_attachment=None):
        session = self.worker.session
        if connection_attachment is None:
            self.validate()
        elif (self.committed or self.released or self.worker.closed.is_set()
                or session.generation_updates is not self.worker
                or session.media_generation != self.generation
                or not connection_attachment.current
                or (self.negotiated.video_format is not None and connection_attachment.owner is not session)
                or session.media_stream is not connection_attachment.stream):
            raise StaleMediaConnection("The committed browser connection changed before video publication")
        from .media_session_updates import commit_video_session_update
        try:
            if self.negotiated.video_format is None:

                session.media_stream.video_leg().accept(None)
                session.removed = True
                session.local_direction = "inactive"
                session.camera_send_enabled = False
                session.media_generation += 1
                session.update_event.set()
            else:
                commit_video_session_update(session, self.negotiated, local_direction=self.direction)
                if self.restart_required:
                    # The next WS adopts this already-started decoder. The old
                    # worker explicitly acknowledges a restart, never processes
                    # the newly accepted format through its retired pipeline.
                    if self.pipeline is not None:
                        current = session.media_stream.resources.pop("browser_video_pipeline", None)
                        if current is not None:
                            self.retired_pipelines.append(current[0])
                        pipeline, self.pipeline = self.pipeline, None
                        session.media_stream.state["browser_video_pipeline"] = (self.pipeline_signature, pipeline)
                        session.media_stream.add_resource("browser_video_pipeline", pipeline,
                            lambda: close_receive_pipeline(pipeline))
                else:
                    self.worker.apply_processing(session, session.media_generation, self.depacketizer,
                        preserve_receive=self.preserve_receive and connection_attachment is None)
            self.committed = True
            if self.worker.hooks.on_contract_committed is not None:
                self.worker.hooks.on_contract_committed()
        finally:
            self.discard()

    async def finalize(self):
        for pipeline in self.retired_pipelines:
            await close_receive_pipeline(pipeline)
        self.retired_pipelines.clear()

    async def rollback(self):
        self.discard()
        if self.pipeline is not None:
            pipeline, self.pipeline = self.pipeline, None
            await close_receive_pipeline(pipeline)
        await self.finalize()


@dataclass(slots=True)
class VideoGenerationUpdates:
    session: VideoCodecSession
    state: VideoReceiveState
    registry: CallRegistry | None
    cached_parameter_sets: tuple[bytes, ...]
    queue: _ByteBudgetQueue
    media_queue: _ByteBudgetQueue
    access_units: _ByteBudgetQueue
    ws: web.WebSocketResponse
    ws_send_lock: asyncio.Lock
    rtp_send_lock: asyncio.Lock
    outbound_clock: RtpTimestampClock
    closed: asyncio.Event
    keepalive_updated: asyncio.Event
    store_counters: Callable[..., None]
    hooks: VideoGenerationHooks
    media_reset_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def prepare(self, negotiated, *, local_direction):
        session = self.session
        if session.media_attachment is None or not session.media_attachment.current:
            raise RuntimeError("The browser video worker has no current consumer")
        from .media_session_updates import video_session_contract_fields
        fields = (video_session_contract_fields(negotiated, local_direction=local_direction)
            if negotiated.video_format is not None else {})
        candidate = replace(session, **fields)
        signature = self.hooks.pipeline_signature(candidate)
        restart = negotiated.video_format is not None and signature != self.state.active_pipeline_signature
        plan = PreparedVideoSessionUpdate(self, negotiated, local_direction, candidate,
            session.media_generation, session.media_stream, session.media_attachment,
            session.media_stream.connection_generation, session.media_stream.media_generation,
            pipeline_signature=signature, restart_required=restart,
            preserve_receive=bool(self.state.applied_media_generation == session.media_generation
                and session.can_receive and candidate.can_receive
                and not session.remote_connection_held and not candidate.remote_connection_held
                and tuple(map(sdp.video_format_signature, session.recv_video_formats))
                    == tuple(map(sdp.video_format_signature, candidate.recv_video_formats))
                and sdp.video_format_signature(session.recv_video_format)
                    == sdp.video_format_signature(candidate.recv_video_format)
                and (session.remote_rtp_host, session.remote_rtp_port, session.remote_rtcp_host,
                     session.remote_rtcp_port, session.remote_rtcp_mux, session.signaling_host,
                     session.remote_video_payload_types)
                    == (candidate.remote_rtp_host, candidate.remote_rtp_port, candidate.remote_rtcp_host,
                        candidate.remote_rtcp_port, candidate.remote_rtcp_mux, candidate.signaling_host,
                        candidate.remote_video_payload_types)))
        reset_locked = send_locked = False
        try:
            if restart and candidate.requires_receive_transcoding:
                if not candidate.transcoding_enabled or self.hooks.prepare_pipeline is None:
                    raise RuntimeError("The accepted video codec has no receive decoder")
                plan.pipeline = await self.hooks.prepare_pipeline(candidate)
            await self.media_reset_lock.acquire()
            reset_locked = True
            await self.rtp_send_lock.acquire()
            send_locked = True
            plan.validate()
            if negotiated.video_format is not None and not restart:
                plan.depacketizer = self.hooks.make_depacketizer(session.call_id,
                    candidate.browser_receive_format, self.registry, self.cached_parameter_sets)
                if plan.depacketizer is None:
                    raise RuntimeError("The accepted browser video format has no depacketizer")
            return plan
        except BaseException:
            if send_locked:
                self.rtp_send_lock.release()
            if reset_locked:
                self.media_reset_lock.release()
            plan.released = True
            if plan.pipeline is not None:
                await close_receive_pipeline(plan.pipeline)
            raise

    def apply_processing(self, session, generation, depacketizer, *, preserve_receive=False):
        """Publish a prepared receive revision while both worker locks are held."""
        if preserve_receive:
            if self.state.browser_format.payload_type != session.browser_receive_format.payload_type:
                session.active_receive_format = self.state.browser_format
            self.state.browser_format = session.browser_receive_format
            # The consumer and stream were validated under both owner locks.
            # Publish the new send/direction revision without discarding RX.
            receiver = session.media_stream.state.get("video_browser_receiver")
            if receiver is not None and receiver.state is self.state:
                receiver.receive_generation = generation
            self.state.applied_media_generation = generation
            self.outbound_clock.reset_browser()
            return
        self.state.receive_switch_pending = False
        self.state.browser_format = session.browser_receive_format
        self.state.route.remote_host = str(session.remote_rtp_host)
        self.state.route.remote_port = int(session.remote_rtp_port)
        self.state.route.remote_rtcp_host = str(session.remote_rtcp_host or session.remote_rtp_host)
        self.state.route.remote_rtcp_port = int(session.remote_rtcp_port)
        self.state.route.remote_rtcp_host_explicit = bool(session.remote_rtcp_host
            and session.remote_rtcp_host != session.remote_rtp_host)
        self.state.route.remote_rtcp_offset = (0 if session.remote_rtcp_mux
            else int(session.remote_rtcp_port) - int(session.remote_rtp_port))
        self.state.route.latched_source = self.state.route.latched_ssrc = self.state.route.latched_rtcp_source = None
        self.state.depacketizer = depacketizer
        self.state.reorder, self.state.input_reorder = RtpReorderBuffer(), RtpReorderBuffer()
        self.state.admission_duplicates = 0
        drain_queue(self.queue)
        if self.media_queue is not self.queue:
            drain_queue(self.media_queue)
        drain_queue(self.access_units)
        self.state.needs_key_frame = True
        self.state.extended_sequence.reset()
        self.state.highest_sequence = 0
        self.state.last_keyframe_feedback = 0.0
        self.outbound_clock.reset_browser()
        self.state.applied_media_generation = generation

    async def refresh(self, generation: int) -> bool:
        """Atomically discard packets and codec state from an older SDP generation."""

        if self.session.media_generation == self.state.applied_media_generation:
            return True
        async with self.media_reset_lock:
            while not self.closed.is_set():
                generation = int(self.session.media_generation)
                if generation == self.state.applied_media_generation:
                    return True
                if self.hooks.pipeline_signature(self.session) != self.state.active_pipeline_signature:
                    if self.state.restart_notified_generation == generation:
                        return False
                    async with self.ws_send_lock:
                        generation = int(self.session.media_generation)
                        if self.hooks.pipeline_signature(self.session) == self.state.active_pipeline_signature:
                            continue
                        payload = self.hooks.negotiation_payload(self.session, message_type="media_update")
                        payload["restart_required"] = True
                        payload["restart_reason"] = "video_pipeline_changed"
                        await self.ws.send_json(payload)
                    self.state.restart_notified_generation = generation
                    self.state.counters["video_pipeline_restarts"] += 1
                    self.store_counters()
                    if generation != self.session.media_generation:
                        continue
                    return False
                async with self.rtp_send_lock:
                    generation = int(self.session.media_generation)
                    if self.hooks.pipeline_signature(self.session) != self.state.active_pipeline_signature:
                        continue
                    # Camera revocation publishes before the SIP direction
                    # update. Keep an already decoded, unchanged RX chain.
                    route = self.state.route
                    preserve = bool(not self.state.needs_key_frame
                        and self.session.media_current and self.session.can_receive
                        and not self.session.removed
                        and self.session.media_stream.state.get("video_browser_receive") is self.state
                        and self.session.media_stream.state.get("video_browser_consumer") is self.session
                        and not self.session.remote_connection_held
                        and sdp.video_format_signature(self.state.browser_format)
                            == sdp.video_format_signature(self.session.browser_receive_format)
                        and (route.remote_host, route.remote_port, route.remote_rtcp_host,
                             route.remote_rtcp_port, route.remote_rtcp_offset)
                            == (str(self.session.remote_rtp_host), int(self.session.remote_rtp_port),
                                str(self.session.remote_rtcp_host or self.session.remote_rtp_host),
                                int(self.session.remote_rtcp_port), 0 if self.session.remote_rtcp_mux
                                else int(self.session.remote_rtcp_port) - int(self.session.remote_rtp_port)))
                    if preserve:
                        self.apply_processing(self.session, generation, None, preserve_receive=True)
                        return True
                    depacketizer = self.hooks.make_depacketizer(self.session.call_id,
                        self.session.browser_receive_format, self.registry, self.cached_parameter_sets)
                    if depacketizer is None:
                        raise RuntimeError("The accepted browser video format has no depacketizer")
                    self.apply_processing(self.session, generation, depacketizer)
                    return True
            return False

    async def run(self) -> None:
        """Apply committed re-INVITEs and notify the attached browser."""

        observed_generation = int(self.session.media_generation)
        while not self.closed.is_set():
            await self.session.update_event.wait()
            self.session.update_event.clear()
            generation = int(self.session.media_generation)
            if generation == observed_generation:
                continue
            if self.session.removed and not self.hooks.retain_inactive:
                return
            if not await self.refresh(generation):
                return
            observed_generation = self.state.applied_media_generation
            self.keepalive_updated.set()
            async with self.ws_send_lock:
                await self.ws.send_json(
                    self.hooks.negotiation_payload(self.session, message_type="media_update")
                )
