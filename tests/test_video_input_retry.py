"""Retry only a failed child reporting a known bind collision."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.voip_stack.core.sdp import RtpVideoFormat
from custom_components.voip_stack.drivers.ws import video_transcoder as vt


@pytest.mark.parametrize(
    "reason,attempts,recover",
    [
        ("Address already in use", 3, False),
        ("Address in use", 3, False),
        ("Address in use", 2, True),
        ("Permission denied", 1, False),
        ("Cannot assign requested address", 1, False),
    ],
)
async def test_bind_retry(monkeypatch, caplog, reason, attempts, recover):
    caplog.set_level(logging.DEBUG, logger=vt.__name__)
    ports = iter((32004, 32006, 32008))
    monkeypatch.setattr(vt, "_available_udp_port", lambda: next(ports))
    monkeypatch.setattr(vt, "_process_owns_udp_ports", lambda pid, rtp, rtcp: (rtp, rtcp) == (32006, 32007))
    children = []

    async def spawn(*args, **kwargs):
        if children:
            children[-1].wait.assert_awaited_once()
        running = recover and bool(children)
        stderr = asyncio.StreamReader()
        if not running:
            stderr.feed_data(f"[udp @ test] bind failed: {reason}\n".encode())
        stderr.feed_eof()
        child = SimpleNamespace(
            pid=1,
            terminate=Mock(),
            returncode=None if running else 183,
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
        if recover:
            await worker.async_start()
            assert worker.ready and worker.input_port == 32006
            for child, port in zip(children, (32004, 32006), strict=True):
                assert f"m=video {port} ".encode() in child.stdin.write.call_args.args[0]
        else:
            with pytest.raises(vt.VideoTranscoderError, match="exited before binding"):
                await worker.async_start()
            assert not worker.ready
        assert len(children) == attempts
        assert "reason=early_exit returncode=183 stderr=bind" in caplog.text
    finally:
        await worker.async_close()
