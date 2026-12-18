"""Retry only a failed child reporting a known bind collision."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.voip_stack.core.sdp import RtpVideoFormat
from custom_components.voip_stack.drivers.ws import video_transcoder as vt

pytestmark = pytest.mark.ha


@pytest.mark.parametrize(
    "reason,attempts",
    [
        ("Address already in use", 3),
        ("Address in use", 3),
        ("Permission denied", 1),
        ("Cannot assign requested address", 1),
    ],
)
async def test_bind_retry_limit(monkeypatch, caplog, reason, attempts):
    caplog.set_level(logging.DEBUG, logger=vt.__name__)
    monkeypatch.setattr(vt, "_available_udp_port", lambda: 32004)
    children = []

    async def spawn(*args, **kwargs):
        stderr = asyncio.StreamReader()
        stderr.feed_data(f"[udp @ test] bind failed: {reason}\n".encode())
        stderr.feed_eof()
        child = SimpleNamespace(
            returncode=183,
            wait=AsyncMock(return_value=183),
            stdin=SimpleNamespace(write=Mock(), close=Mock(), drain=AsyncMock()),
            stderr=stderr,
        )
        children.append(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    worker = vt.FfmpegVideoTranscoder(
        host=SimpleNamespace(binary=lambda: "ffmpeg"),
        call_id="test",
        input_format=RtpVideoFormat(
            payload_type=123, encoding="H264", packetization_mode=1, profile_level_id="42801f"
        ),
        output_port=32002,
        manage_registration=False,
    )
    try:
        with pytest.raises(vt.VideoTranscoderError, match="exited before binding"):
            await worker.async_start()
        assert len(children) == attempts
        assert "reason=early_exit returncode=183 stderr=bind" in caplog.text
        assert not worker.ready
    finally:
        await worker.async_close()
