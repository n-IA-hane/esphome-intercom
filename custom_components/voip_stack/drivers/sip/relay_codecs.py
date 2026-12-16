# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""The codec workers and resource registration used by a SIP video relay."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from typing import Protocol

from ...core.sdp import RtpVideoFormat


class RelayVideoWorker(Protocol):
    @property
    def ready(self) -> bool: ...
    @property
    def process(self) -> asyncio.subprocess.Process | None: ...
    @property
    def stderr_tail(self) -> Sequence[str]: ...
    async def async_start(self) -> None: ...
    async def async_close(self) -> None: ...
    def send_rtp(self, data: bytes) -> None: ...


class RelayVideoCodecs(Protocol):
    async def register(self, owner: object, close: Callable[[], Awaitable[None]]) -> None: ...
    async def unregister(self, owner: object) -> None: ...
    def worker(self, *, call_id: str, input_format: RtpVideoFormat, output_format: RtpVideoFormat,
               output_port: int, owner: object) -> RelayVideoWorker: ...
