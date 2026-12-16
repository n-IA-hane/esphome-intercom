# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose optional FFmpeg workers with the entry's active transcoder inventory."""

from __future__ import annotations

import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ...core.sdp import RtpVideoFormat
from ...core.media.video_conversion import VideoTranscoderError
from ...drivers.ws.video_transcoder import FfmpegVideoTranscoder
from ..runtime.entry import require_runtime_data

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...drivers.ws.runtime import BrowserMediaRuntime


def _ffmpeg_binary(hass: HomeAssistant) -> str:
    manager = hass.data.get("ffmpeg")
    configured = str(getattr(manager, "binary", "") or "").strip()
    binary = configured or shutil.which("ffmpeg") or ""
    if not binary:
        raise VideoTranscoderError("FFmpeg is unavailable; continuing audio-only")
    return binary


@dataclass(slots=True)
class RelayCodecs:
    """Bind the host-selected executable and the exact entry-owned converter inventory."""
    hass: HomeAssistant
    _media: BrowserMediaRuntime | None = field(default=None, init=False)

    def binary(self) -> str:
        return _ffmpeg_binary(self.hass)

    async def register(self, owner: object, close: Callable[[], Awaitable[None]]) -> None:
        if self._media is None:
            self._media = require_runtime_data(self.hass).media
        self._media.register_transcoder(owner, close)

    async def unregister(self, owner: object) -> None:
        if self._media is None:
            return
        self._media.unregister_transcoder(owner)

    def worker(self, *, call_id: str, input_format: RtpVideoFormat, output_format: RtpVideoFormat,
               output_port: int, owner: object) -> FfmpegVideoTranscoder:
        return FfmpegVideoTranscoder(
            host=self, call_id=call_id, input_format=input_format, output_format=output_format,
            output_port=output_port, resource_owner=owner, manage_registration=False,
        )
