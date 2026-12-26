# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare a negotiated video revision on its installed frame consumer."""

from __future__ import annotations

import asyncio
from typing import Protocol

from ..sdp_types import RtpVideoFormat


class NegotiatedVideo(Protocol):
    """Directional formats and remote transport selected for one video stream."""

    @property
    def video_format(self) -> RtpVideoFormat | None: ...
    @property
    def send_video_format(self) -> RtpVideoFormat | None: ...
    @property
    def recv_video_format(self) -> RtpVideoFormat | None: ...
    @property
    def recv_video_formats(self) -> tuple[RtpVideoFormat, ...]: ...
    @property
    def send_video_formats(self) -> tuple[RtpVideoFormat, ...]: ...
    @property
    def remote_video_rtp_host(self) -> str: ...
    @property
    def remote_video_rtp_port(self) -> int: ...
    @property
    def remote_video_rtcp_host(self) -> str: ...
    @property
    def remote_video_rtcp_port(self) -> int: ...
    @property
    def remote_video_rtcp_mux(self) -> bool: ...
    @property
    def remote_video_payload_types(self) -> tuple[int, ...]: ...
    @property
    def remote_video_connection_held(self) -> bool: ...


class VideoCodecRevision(Protocol):
    def validate(self) -> None: ...
    def commit(self) -> None: ...
    def discard(self) -> None: ...
    async def finalize(self) -> None: ...
    async def rollback(self) -> None: ...


class VideoGenerationWorker(Protocol):
    @property
    def closed(self) -> asyncio.Event: ...

    async def prepare(self, negotiated: NegotiatedVideo, *, local_direction: str) -> VideoCodecRevision: ...


class VideoRevisionOwner(Protocol):
    @property
    def generation_updates(self) -> VideoGenerationWorker | None: ...


async def prepare_video_session_update(
    session: VideoRevisionOwner, negotiated: NegotiatedVideo, *, local_direction: str,
) -> VideoCodecRevision:
    """Prepare the live worker before an accepted AV revision is published."""
    worker = session.generation_updates
    if worker is None or worker.closed.is_set():
        raise RuntimeError("The browser video worker is no longer available")
    return await worker.prepare(negotiated, local_direction=local_direction)
