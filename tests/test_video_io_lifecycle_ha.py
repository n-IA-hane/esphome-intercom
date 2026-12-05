"""Video I/O acquisition runs actual owners with controlled codec boundaries."""

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("cancel", [False, True])
async def test_partial_receive_transcoder_setup_releases_port_and_codec(socket_enabled, cancel):
    from custom_components.voip_stack.drivers.ws.video_ws_io import async_open_receive_transcoder

    acquired = asyncio.Event()
    instances = []

    class CodecBoundary:
        def __init__(self, **kwargs):
            self.port = kwargs["output_port"]
            self.close_count = 0
            instances.append(self)

        async def async_start(self):
            acquired.set()
            if cancel:
                await asyncio.Event().wait()
            raise RuntimeError("independent codec startup failure")

        async def async_close(self):
            self.close_count += 1

    session = SimpleNamespace(call_id="partial-video", recv_video_format=object())
    task = asyncio.create_task(async_open_receive_transcoder(
        object(), session, transcoder_factory=CodecBoundary, max_packets=3, max_bytes=4096
    ))
    await asyncio.wait_for(acquired.wait(), 1)
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
        await task
    await asyncio.sleep(0)
    assert instances[0].close_count == 1
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", instances[0].port))


async def test_failed_initial_leg_acquisition_closes_both_owned_sockets(socket_enabled, monkeypatch):
    from custom_components.voip_stack.drivers.ws.video_ws_io import async_open_video_receiver

    rtp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rtcp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rtp.bind(("127.0.0.1", 0))
    rtcp.bind(("127.0.0.1", 0))
    from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
    port = rtp.getsockname()[1]
    stream = MediaStream(port, rtp_socket=rtp, rtcp_socket=rtcp)
    session = SimpleNamespace(media_stream=stream, media_attachment=None, local_rtp_port=port)
    attempted = []

    async def fail_endpoint(*_args, **kwargs):
        attempted.append(kwargs["sock"])
        raise OSError("initial video endpoint failed")

    # Fail the actual acquisition boundary with valid owned descriptors. An
    # externally closed descriptor is rejected earlier by the binding guard.
    monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", fail_endpoint)
    try:
        with pytest.raises(OSError, match="initial video endpoint failed"):
            await async_open_video_receiver(session, asyncio.DatagramProtocol(), asyncio.DatagramProtocol())
        assert attempted == [rtp]
        assert rtp.fileno() == rtcp.fileno() == -1
        assert session.media_attachment is None
        assert stream.attachment is None
    finally:
        await stream.close()


@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_consumer_closes_only_worker_io_before_codec_cleanup(monkeypatch, cancel):
    from custom_components.voip_stack.ha.web import video_ws_view as view

    class TransportBoundary:
        closed = False

        def close(self):
            self.closed = True

        def is_closing(self):
            return self.closed

        def get_extra_info(self, name):
            assert name == "sockname"
            return ("127.0.0.1", 49152)

    rtp, transcode, rtcp = (TransportBoundary() for _ in range(3))
    startup, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class CodecBoundary:
        def __init__(self, **kwargs):
            pass

        async def async_start(self):
            startup.set()
            if cancel:
                await asyncio.Event().wait()
            raise RuntimeError("bounded codec startup failure")

        async def async_close(self):
            cleanup.set()
            await release.wait()

    acquired = []

    async def open_transport(factory, **kwargs):
        protocol = factory()
        transport = transcode
        acquired.append(transport)
        return transport, protocol

    monkeypatch.setattr(asyncio.get_running_loop(), "create_datagram_endpoint", open_transport)
    monkeypatch.setattr(view, "FfmpegVideoTranscoder", CodecBoundary)
    session = SimpleNamespace(remote_rtp_host="192.0.2.1", remote_rtp_port=40000,
        remote_rtcp_host="192.0.2.1", remote_rtcp_port=40001, remote_rtcp_mux=False,
        signaling_host="192.0.2.1", rtp_socket=None, rtcp_socket=rtcp, local_rtp_port=41000,
        browser_receive_format=object(), requires_receive_transcoding=True,
        call_id="cleanup-order", recv_video_format=object())
    from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
    stream = MediaStream(session.local_rtp_port)
    stream.rtp_transport, stream.rtcp_transport = rtp, rtcp
    stream.start = AsyncMock()
    session.media_stream, session.media_attachment = stream, None
    websocket = SimpleNamespace(send_json=AsyncMock(), close=AsyncMock())
    task = asyncio.create_task(view._run_video_session(object(), websocket, session, endpoint_id="desk"))
    try:
        await asyncio.wait_for(startup.wait(), 1)
        if cancel:
            task.cancel()
        await asyncio.wait_for(cleanup.wait(), 1)
        assert transcode.closed and not rtp.closed and not rtcp.closed
        assert session.media_attachment is None
        assert not task.done()
    finally:
        release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        await stream.close()
        assert rtp.closed and rtcp.closed
