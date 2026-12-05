"""A live decoder is prepared before publication and survives a WS restart."""

import asyncio
from dataclasses import replace
from io import BytesIO
import json
import shutil
import socket
from types import SimpleNamespace

import av
from PIL import Image
import pytest

from custom_components.voip_stack.drivers.ws import video_transcoder
from custom_components.voip_stack.ha.media import relay_codecs
from custom_components.voip_stack.ha.web import video_ws_view as view
from custom_components.voip_stack.core import rtp, sdp, video_rtp
from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
from .sip_peer_sockets import bind_media_pair

pytestmark = pytest.mark.ha


class Browser:
    def __init__(self):
        self.messages, self.frames, self.input = (asyncio.Queue() for _ in range(3))

    async def send_json(self, value):
        self.messages.put_nowait(value)

    async def send_bytes(self, value):
        self.frames.put_nowait(value)

    async def close(self, **_kwargs):
        self.input.put_nowait(None)

    def force_close(self):
        self.input.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self):
        value = await self.input.get()
        if value is None:
            raise StopAsyncIteration
        return value


async def test_real_prepared_decoder_is_adopted_by_restarted_browser_worker(
    hass, socket_enabled, monkeypatch, tmp_path,
):
    ffmpeg = shutil.which("ffmpeg")
    assert ffmpeg, "This qualification requires the installed FFmpeg executable"
    from custom_components.voip_stack.drivers.ws.runtime import BrowserMediaRuntime
    runtime = SimpleNamespace(media=BrowserMediaRuntime())
    sessions, transcoders = runtime.media.sessions_for("video"), runtime.media.transcoders
    ended = asyncio.Event()
    store = {"call_id": "prepared-real-decoder"}
    monkeypatch.setattr(view, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(relay_codecs, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(view, "call_projection", lambda _: None)
    phone_views = SimpleNamespace(diagnostics=lambda _endpoint_id: store, publish=lambda *, endpoint_id: None)
    monkeypatch.setattr(view, "phone_views", lambda _hass: phone_views)
    monkeypatch.setattr(view, "debug_mode", lambda _: False)
    monkeypatch.setattr(view, "listen_for_media_call_end", lambda *a, **_kwargs: (ended, lambda: None))
    local, control = bind_media_pair()
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    source = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    source.bind(("127.0.0.1", 0))
    source.setblocking(False)
    stream = MediaStream(local.getsockname()[1], rtp_socket=local, rtcp_socket=control)
    initial = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG")
    session = view._VideoMediaSession(call_id=store["call_id"],
        local_rtp_port=stream.local_port, media_stream=stream,
        rtp_socket=local, rtcp_socket=control, remote_rtp_host="127.0.0.1",
        remote_rtp_port=peer.getsockname()[1], remote_rtcp_host="127.0.0.1",
        remote_rtcp_port=peer.getsockname()[1], remote_rtcp_mux=True,
        video_format=initial, local_direction="recvonly", transcoding_enabled=True)
    first, second = Browser(), Browser()
    workers, plans = [], []
    sender = None
    forwarder = None
    process = None
    loop = asyncio.get_running_loop()

    async def jpeg(sequence):
        encoded = BytesIO()
        Image.new("RGB", (64, 64), "blue").save(encoded, format="JPEG")
        for packet in video_rtp.packetize_jpeg(encoded.getvalue(), payload_type=26,
                sequence=sequence, timestamp=sequence * 9000, ssrc=0x12345678):
            await loop.sock_sendto(peer, rtp.build_packet(packet), ("127.0.0.1", stream.local_port))
        frame = await asyncio.wait_for(first.frames.get(), 2)
        pixel = Image.open(BytesIO(frame[6:])).convert("RGB").getpixel((32, 32))
        assert pixel[2] > 220 and pixel[0] < 30 and pixel[1] < 30

    try:
        workers.append(asyncio.create_task(view._run_video_session(hass, first, session, endpoint_id="phone")))
        await asyncio.wait_for(first.messages.get(), 2)
        fd = local.fileno(), control.fileno()
        transports = stream.rtp_transport, stream.rtcp_transport
        initial_attachment = session.media_attachment
        await jpeg(1)
        candidate = SimpleNamespace(video_format=initial, send_video_format=initial,
            recv_video_format=sdp.RtpVideoFormat(payload_type=34, encoding="H263"),
            remote_video_rtp_host="127.0.0.1", remote_video_rtp_port=peer.getsockname()[1],
            remote_video_rtcp_host="127.0.0.1", remote_video_rtcp_port=peer.getsockname()[1],
            remote_video_rtcp_mux=True, remote_video_payload_types=(34,),
            remote_video_connection_held=False, source_host="127.0.0.1")
        prepared = await session.generation_updates.prepare(candidate, local_direction="recvonly")
        plans.append(prepared)
        process = prepared.pipeline.transcoder.process
        assert process is not None and process.returncode is None
        assert prepared.pipeline.transcoder.ready and prepared.restart_required
        assert session.recv_video_format is initial and session.media_generation == 0
        assert session.media_attachment is initial_attachment and initial_attachment.current
        # A real newly bound FFmpeg decoder exists, while the old JPEG worker
        # still decodes media through the same permanent SIP sockets.
        await jpeg(10)
        prepared.commit()
        await prepared.finalize()
        async with asyncio.timeout(2):
            while True:
                update = await first.messages.get()
                if update.get("restart_required"):
                    break
        assert session.media_generation == 1 and session.recv_video_format.encoding == "H263"
        assert (local.fileno(), control.fileno()) == fd
        assert (stream.rtp_transport, stream.rtcp_transport) == transports
        staged = stream.state["browser_video_pipeline"][1]
        assert staged.transcoder.process is process
        await first.close()
        await asyncio.wait_for(workers[0], 2)
        assert not stream.closed and process.returncode is None
        from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
        assert video_leg(stream).peer.rx_ssrc is None

        current = replace(session, media_attachment=None, generation_updates=None)
        workers.append(asyncio.create_task(view._run_video_session(hass, second, current, endpoint_id="phone")))
        negotiated = await asyncio.wait_for(second.messages.get(), 2)
        assert negotiated["receive"]["encoding"] == "VP8"
        assert "browser_video_pipeline" not in stream.state
        assert len(transcoders) == 1 and next(iter(transcoders.values()))[0].process is process
        assert (local.fileno(), control.fileno()) == fd
        assert (stream.rtp_transport, stream.rtcp_transport) == transports
        async def send_from_negotiated_peer():
            while True:
                raw = await loop.sock_recv(source, 65535)
                await loop.sock_sendto(peer, raw, ("127.0.0.1", stream.local_port))
        forwarder = asyncio.create_task(send_from_negotiated_peer())
        sender = await asyncio.create_subprocess_exec(ffmpeg,
            "-hide_banner", "-loglevel", "error", "-re", "-f", "lavfi",
            "-i", "color=c=red:s=176x144:r=10", "-t", "2.5", "-an",
            "-c:v", "h263", "-pix_fmt", "yuv420p", "-g", "5",
            "-f", "rtp", "-payload_type", "34",
            f"rtp://127.0.0.1:{source.getsockname()[1]}?pkt_size=1200",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        decoder = av.CodecContext.create("vp8", "r")
        frames = []
        async with asyncio.timeout(6):
            while len(frames) < 3:
                encoded = await second.frames.get()
                assert encoded[0] == 1
                for frame in decoder.decode(av.Packet(encoded[6:])):
                    image = frame.to_image()
                    assert image.size == (176, 144)
                    red, green, blue = image.getpixel((88, 72))
                    assert red > 220 and green < 30 and blue < 30
                    frames.append(image)
        frames[-1].save(tmp_path / "prepared-h263-vp8.png")
        (tmp_path / "prepared-decoder.json").write_text(json.dumps({
            "prepared_pid": process.pid, "adopted_pid": staged.transcoder.process.pid,
            "decoded_frames": len(frames), "rtp_rtcp_fd": fd,
            "rtp_port_before_after": [stream.local_port, current.local_rtp_port],
            "worker_generation": current.generation_updates.state.applied_media_generation,
            "media_generation": current.media_generation,
        }, indent=2))
    finally:
        ended.set()
        await first.close()
        await second.close()
        await asyncio.gather(*workers, return_exceptions=True)
        for plan in plans:
            await plan.rollback()
        await stream.close()
        if forwarder is not None:
            forwarder.cancel()
            await asyncio.gather(forwarder, return_exceptions=True)
        source.close()
        peer.close()
        if sender is not None:
            if sender.returncode is None:
                sender.terminate()
            await sender.communicate()
    assert process is not None and process.returncode is not None
    assert not sessions and not transcoders
    assert local.fileno() == control.fileno() == -1
