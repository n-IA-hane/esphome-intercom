# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Capabilities borrowed by an encoded-frame worker from the admitted video stream."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, MutableMapping
from typing import Protocol

from ...core.media.rtp_peer import VideoRtpPeer
from ...pbx.bridge.media_leg import MediaAttachment, PreparedMediaAttachment


type PacketAddress = tuple[str, int]
type PacketReceiver = Callable[[bytes, PacketAddress], object]
type ResourceCloser = Callable[[], Awaitable[None] | None]


class VideoPeerState(Protocol):
    """Retained receive history and the currently accepted peer contract."""

    @property
    def peer(self) -> VideoRtpPeer | None: ...
    receiver_ssrc: int
    receive_observation: Callable[[VideoRtpPeer], None] | None

    def retained_peer(self, peer: VideoRtpPeer) -> VideoRtpPeer: ...
    def accept(self, peer: VideoRtpPeer | None) -> None: ...
    def capture_receive(self) -> None: ...


class VideoCodecPort(Protocol):
    """The worker may attach and observe this port through a generation change."""

    @property
    def local_port(self) -> int: ...
    @property
    def closed(self) -> bool: ...
    @property
    def connection_generation(self) -> int: ...
    @property
    def media_generation(self) -> int: ...
    @property
    def attachment(self) -> MediaAttachment[PacketAddress, bytes] | None: ...
    @property
    def rtp_transport(self) -> asyncio.DatagramTransport | None: ...
    @property
    def rtcp_transport(self) -> asyncio.DatagramTransport | None: ...
    @property
    def state(self) -> MutableMapping[str, object]: ...
    @property
    def resources(self) -> MutableMapping[str, tuple[object, ResourceCloser]]: ...

    def validate_binding(self, *, require_bound: bool = False) -> None: ...
    def video_leg(self, peer: VideoRtpPeer | None = None) -> VideoPeerState: ...
    def prepare_consumer(
        self, owner: object, on_data: PacketReceiver, on_control: PacketReceiver | None = None,
    ) -> PreparedMediaAttachment[PacketAddress, bytes]: ...
    async def start(self) -> None: ...
    def add_resource(self, name: str, resource: object, closer: ResourceCloser) -> None: ...
