# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bounded JPEG normalization shared by encoded-frame video drivers."""
from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from ...core.media.video_conversion import VideoTranscoderError
from .video_transcoder import FfmpegJpegNormalizer, VideoProcessHost
from .video_ws_frames import _async_validate_browser_jpeg

class VideoCallIdentity(Protocol):
    @property
    def call_id(self) -> str: ...


class BrowserJpegNormalizer:
    """Own the optional persistent browser JPEG normalization process."""

    def __init__(
        self,
        host: VideoProcessHost,
        session: VideoCallIdentity,
        counters: dict[str, int],
    ) -> None:
        self.host = host
        self.session = session
        self.counters = counters
        self.normalizer: FfmpegJpegNormalizer | None = None
        self.disabled = False

    async def normalize(
        self,
        access_unit: bytes,
        *,
        media_current: Callable[[], bool],
    ) -> bytes | None:
        if self.disabled:
            raise VideoTranscoderError("JPEG normalization is unavailable")
        await _async_validate_browser_jpeg(access_unit)
        if not media_current():
            return None
        if self.normalizer is None:
            self.normalizer = FfmpegJpegNormalizer(
                host=self.host,
                call_id=self.session.call_id,
            )
        try:
            normalized = await self.normalizer.async_normalize(access_unit)
        except (OSError, RuntimeError, VideoTranscoderError) as err:
            self.disabled = True
            self.counters["video_jpeg_normalizer_errors"] += 1
            raise VideoTranscoderError(
                f"browser JPEG normalization unavailable: {err}"
            ) from err
        if not media_current():
            return None
        self.counters["video_jpeg_normalized"] += 1
        return normalized

    async def async_close(self) -> None:
        if self.normalizer is not None:
            await self.normalizer.async_close()

