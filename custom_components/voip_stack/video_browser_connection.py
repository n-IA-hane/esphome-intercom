"""Attach an existing browser to an accepted video leg without a SIP offer."""

from __future__ import annotations

from .core.video_rtp import RtpSenderState
from .video_media_leg import VideoHoldConnection, video_leg


class VideoBrowserConnection:
    """Prepare video alongside the browser's audio in the common transaction."""

    def __init__(self, session, stream, contract, *, direction, camera_send):
        self.session, self.stream, self.contract = session, stream, contract
        self.direction, self.camera_send = direction, bool(camera_send)
        self.prepared = None
        self.hold = None
        self.worker_update = None
        self.previous_decoder = (session.generation_updates.state.depacketizer
            if session.generation_updates is not None else None)
        self.previous_stream = session.media_stream
        self.previous_attachment = session.media_attachment
        self.previous_source = session.rtp_source
        self.previous_fields = {name: getattr(session, name) for name in (
            "local_rtp_port", "signaling_host", "remote_rtp_host", "remote_rtp_port", "remote_rtcp_host",
            "remote_rtcp_port", "remote_rtcp_mux", "remote_video_payload_types", "video_format",
            "local_video_format", "local_direction", "remote_connection_held", "camera_send_enabled", "removed")}
        self.stopped = False

    @property
    def prepared_attachments(self):
        return ((self.prepared,) if self.prepared is not None else ()) + (
            self.hold.prepared_attachments if self.hold is not None else ())

    async def prepare(self):
        if self.stopped or self.session.receiver_protocols is None:
            raise RuntimeError("The browser video receiver is unavailable")
        protocols = self.session.receiver_protocols
        if self.stream is not None:
            self.prepared = self.stream.prepare_consumer(self.session,
                protocols[0].datagram_received, protocols[1].datagram_received)
        if (self.previous_stream is not self.stream and self.previous_attachment is not None
                and self.previous_attachment.current):
            self.hold = VideoHoldConnection(self.previous_stream)
            await self.hold.prepare()
        if self.stream is not None:
            await self.stream.start()
        for prepared in self.prepared_attachments:
            prepared.validate()
        from .video_receive_generation import prepare_video_session_update
        from types import SimpleNamespace
        self.worker_update = await prepare_video_session_update(self.session,
            self.contract if self.contract is not None else SimpleNamespace(video_format=None),
            local_direction=self.direction)
        return self

    def validate(self):
        if self.stopped or self.worker_update is None:
            raise RuntimeError("The browser video worker is not prepared")
        for prepared in self.prepared_attachments:
            prepared.validate()
        self.worker_update.validate()

    def activate(self):
        attachment = self.prepared.committed if self.prepared is not None else None
        if self.stopped or (self.stream is not None and (attachment is None or not attachment.current)):
            raise RuntimeError("The browser video connection was not committed")
        if self.hold is not None:
            self.hold.activate()
        session = self.session
        if self.stream is None:
            session.media_attachment = None
            session.local_direction = "inactive"
            self.worker_update.commit(connection_attachment=self.hold.attachment)
            return
        session.media_stream, session.media_attachment = self.stream, attachment
        session.local_rtp_port = self.stream.local_port
        session.rtp_socket, session.rtcp_socket = self.stream.rtp_socket, self.stream.rtcp_socket
        source = self.stream.state.get("video_sender")
        if source is None:
            import asyncio
            source = RtpSenderState.create(clock_rate=self.contract.send_video_format.clock_rate,
                now=asyncio.get_running_loop().time())
            self.stream.state["video_sender"] = source
        from .sip_video_relay import VideoRtpPeer
        peer = VideoRtpPeer(self.contract.remote_video_rtp_host,
            self.contract.remote_video_rtp_port,
            self.contract.remote_video_rtcp_port or self.contract.remote_video_rtp_port + 1,
            self.contract.send_video_format, local_video_format=self.contract.recv_video_format,
            rtcp_host=self.contract.remote_video_rtcp_host or self.contract.remote_video_rtp_host,
            signaling_host=str(getattr(self.contract, "signaling_host", "")
                or getattr(self.contract, "source_host", "") or self.contract.remote_video_rtp_host),
            connection_held=self.contract.remote_video_connection_held)
        state = video_leg(self.stream)
        state.accept(state.retained_peer(peer))
        session.signaling_host = peer.signaling_host
        session.rtp_source = source
        session.camera_send_enabled = self.camera_send
        self.worker_update.commit(connection_attachment=attachment)
        if session.on_media_stream_changed is not None:
            session.on_media_stream_changed()

    def rollback_activation(self):
        """Restore session projections after the common token rollback."""
        if ((self.prepared is not None and self.session.media_attachment is not self.prepared.committed)
                or self.previous_stream.attachment is not self.previous_attachment):
            return
        session = self.session
        session.media_stream, session.media_attachment = self.previous_stream, self.previous_attachment
        session.rtp_source = self.previous_source
        session.rtp_socket, session.rtcp_socket = self.previous_stream.rtp_socket, self.previous_stream.rtcp_socket
        for name, value in self.previous_fields.items():
            setattr(session, name, value)
        session.media_generation += 1
        if self.worker_update is not None and not self.worker_update.worker.closed.is_set():
            self.worker_update.worker.apply_processing(session, session.media_generation, self.previous_decoder)
        session.update_event.set()
        if session.on_media_stream_changed is not None:
            session.on_media_stream_changed()

    async def stop(self):
        self.stopped = True
        if self.worker_update is not None:
            await self.worker_update.rollback()
        if self.prepared is not None and self.prepared.committed is not None:
            self.prepared.committed.detach()
        if self.hold is not None:
            await self.hold.stop()

    async def finalize(self):
        if self.worker_update is not None:
            await self.worker_update.finalize()
