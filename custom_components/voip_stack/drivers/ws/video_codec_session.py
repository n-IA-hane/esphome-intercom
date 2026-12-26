# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Negotiated codec/transport view shared by SIP video frame consumers.

This record owns no call, socket, offer, or WebSocket. A driver supplies the
permanent accepted SIP stream and the current consumer capability.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import socket

from ...core import sdp
from ...core.media.video_revision import VideoGenerationWorker
from ...core.video_rtp import RtpSenderState
from ...pbx.call.session import CallToken
from ...pbx.bridge.media_leg import MediaAttachment
from .video_port import PacketAddress, VideoCodecPort


@dataclass(slots=True)
class VideoCodecSession:
    call_id: str
    local_rtp_port: int
    remote_rtp_host: str
    remote_rtp_port: int
    remote_rtcp_host: str
    remote_rtcp_port: int
    remote_rtcp_mux: bool
    video_format: sdp.RtpVideoFormat
    local_direction: str
    # ``video_format`` is the local-TX contract kept for compatibility;
    # local RX can retain a different offer/answer receiver contract.
    local_video_format: sdp.RtpVideoFormat | None = None
    signaling_host: str = ""
    remote_video_payload_types: tuple[int, ...] = ()
    remote_connection_held: bool = False
    camera_send_enabled: bool = False
    transcoding_enabled: bool = False
    debug_mode: bool = False
    rtp_source: RtpSenderState | None = None
    rtp_socket: socket.socket | None = None
    rtcp_socket: socket.socket | None = None
    media_stream: VideoCodecPort | None = None
    media_attachment: MediaAttachment[PacketAddress, bytes] | None = None
    receiver_protocols: tuple | None = None
    on_media_stream_changed: Callable[[], None] | None = None
    request_remote_keyframe: Callable[[], Awaitable[bool]] | None = None
    media_generation: int = 0
    removed: bool = False
    update_event: asyncio.Event = field(default_factory=asyncio.Event)
    endpoint_id: str = ""
    generation_updates: VideoGenerationWorker | None = None
    call_token: CallToken | None = None
    document_id: str = ""
    participant_id: str = ""
    current_guard: Callable[[], bool] | None = None

    recv_video_formats: tuple[sdp.RtpVideoFormat, ...] = ()
    active_receive_format: sdp.RtpVideoFormat | None = None
    send_video_formats: tuple[sdp.RtpVideoFormat, ...] = ()

    @property
    def requires_receive_transcoding(self) -> bool:
        """Return whether the browser's receive path needs transcoding."""

        return not sdp.browser_video_receive_supported(self.recv_video_format)

    @property
    def media_current(self) -> bool:
        return bool(self.media_attachment is not None and self.media_attachment.current
            and (self.current_guard is None or self.current_guard()))

    @property
    def send_video_format(self) -> sdp.RtpVideoFormat:
        return self.video_format

    @property
    def recv_video_format(self) -> sdp.RtpVideoFormat:
        return self.local_video_format or self.video_format

    @property
    def browser_send_format(self) -> sdp.RtpVideoFormat:
        return self.send_video_format

    @property
    def browser_receive_format(self) -> sdp.RtpVideoFormat:
        if not self.requires_receive_transcoding:
            return self.active_receive_format or self.recv_video_format
        return sdp.RtpVideoFormat(
            payload_type=103,
            encoding="VP8",
            clock_rate=90000,
            direction=self.recv_video_format.direction,
            rtcp_feedback=("nack pli", "ccm fir"),
        )

    @property
    def can_send(self) -> bool:
        return bool(
            self.camera_send_enabled
            and not self.remote_connection_held
            and self.local_direction in {"sendonly", "sendrecv"}
            and sdp.browser_video_send_supported(self.send_video_format)
        )

    @property
    def can_receive(self) -> bool:
        return bool(
            self.local_direction in {"recvonly", "sendrecv"}
            and (not self.requires_receive_transcoding or self.transcoding_enabled)
        )
