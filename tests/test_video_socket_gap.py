"""Production video WS runner, independent UDP sender and FFmpeg oracle."""

from custom_components.voip_stack.drivers.sip.streams import PermanentMediaStreams
from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
from contextlib import asynccontextmanager
import json
import socket
import subprocess
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.ha


async def test_sps_pps_sent_in_websocket_gap_survive_to_next_reader(
    monkeypatch, socket_enabled, tmp_path
):
    from custom_components.voip_stack.ha.web import video_ws_view as view
    from custom_components.voip_stack.core import rtp, sdp, video_rtp
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.drivers.ws.runtime import BrowserMediaRuntime
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    encoded = subprocess.check_output(
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=160x120:r=10",
            "-frames:v",
            "2",
            "-c:v",
            "libx264",
            "-threads",
            "1",
            "-profile:v",
            "baseline",
            "-level:v",
            "3.1",
            "-tune",
            "zerolatency",
            "-f",
            "h264",
            "pipe:1",
        ]
    )
    nals = video_rtp.split_annex_b(encoded)
    parameters = [n for n in nals if n[0] & 31 in {7, 8}]
    pictures = [n for n in nals if n[0] & 31 == 5]
    deltas = [n for n in nals if n[0] & 31 == 1]
    assert deltas
    assert [n[0] & 31 for n in parameters] == [7, 8] and pictures
    sockets = []
    for _ in range(4):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        sockets.append(sock)
    original, control, peer, feedback = sockets
    target = original.getsockname()
    control_target = control.getsockname()
    client = SipCallClient(
        local_ip="127.0.0.1",
        local_name="gap", call_id="gap-call",
        local_sip_port=5060,
        local_rtp_port=0,
        video_rtp_socket=original,
        video_rtcp_socket=control,
    )
    registry = CallRegistry(allow_dark_sessions=True)
    registry.upsert("gap-call", state="in_call", owner='browser_phone')
    sip_calls.attach_sip_client(registry, "gap-call", "gap-call", client, state="in_call")
    media = BrowserMediaRuntime()
    store = {"call_id": "gap-call"}
    ended = asyncio.Event()
    from custom_components.voip_stack.ha.media import media_ports
    stream_owners = PermanentMediaStreams()
    runtime = SimpleNamespace(media=media, sip=registry, rtp_port_pool=stream_owners.pool, media_streams=stream_owners)
    monkeypatch.setattr(view, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(view, "call_projection", lambda _: registry)
    phone_views = SimpleNamespace(diagnostics=lambda _endpoint_id: store, publish=lambda *, endpoint_id: None)
    monkeypatch.setattr(view, "phone_views", lambda _hass: phone_views)
    monkeypatch.setattr(view, "debug_mode", lambda _: False)
    monkeypatch.setattr(
        view, "listen_for_media_call_end", lambda *a, **_kwargs: (ended, lambda: None)
    )

    class WebSocket:
        def __init__(self):
            self.ready = asyncio.Event()
            self.finish = asyncio.Event()
            self.frames = asyncio.Queue()

        async def send_json(self, _):
            self.ready.set()

        async def send_bytes(self, data):
            self.frames.put_nowait(data)

        def force_close(self):
            self.finish.set()

        def __aiter__(self):
            return self

        async def __anext__(self):
            await self.finish.wait()
            raise StopAsyncIteration

    def session():
        return view._VideoMediaSession(
            call_id="gap-call",
            local_rtp_port=target[1],
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=peer.getsockname()[1],
            remote_rtcp_host="127.0.0.1",
            remote_rtcp_port=feedback.getsockname()[1],
            remote_rtcp_mux=False,
            video_format=sdp.RtpVideoFormat(
                payload_type=103, profile_level_id="42e01f", packetization_mode=1
            ),
            local_direction="recvonly",
            rtp_socket=client.video_rtp_socket,
            rtcp_socket=client.video_rtcp_socket,
        )

    loop = asyncio.get_running_loop()
    task = None
    second = None
    seq = 10

    async def send(nals, timestamp):
        nonlocal seq
        for i, nal in enumerate(nals):
            await loop.sock_sendto(
                peer,
                rtp.build_packet(
                    rtp.RtpPacket(
                        103, seq, timestamp, 123, nal, marker=i == len(nals) - 1
                    )
                ),
                target,
            )
            seq += 1

    try:
        first = WebSocket()
        snapshot = session()
        view._bind_video_stream(object(), snapshot)
        task = asyncio.create_task(
            view._run_video_session(object(), first, snapshot, endpoint_id="phone")
        )
        await asyncio.wait_for(first.ready.wait(), 1)
        first.finish.set()
        await asyncio.wait_for(task, 1)
        task = None
        assert registry.get_session("gap-call").live and not media.sessions_for("video")
        observed = {
            "original_rtp_fd_after_ws_close": original.fileno(),
            "original_rtcp_fd_after_ws_close": control.fileno(),
            "gap_parameter_nals": [n[0] & 31 for n in parameters],
            "rtp_tuple": target,
            "rtcp_tuple": control_target,
        }
        # No browser reader exists now. Only the authoritative SIP owner may retain these bytes.
        await send(parameters, 9000)
        await asyncio.sleep(0.02)
        second = WebSocket()
        snapshot = session()
        view._bind_video_stream(object(), snapshot)
        task = asyncio.create_task(
            view._run_video_session(object(), second, snapshot, endpoint_id="phone")
        )
        await asyncio.wait_for(second.ready.wait(), 1)
        await send(deltas, 15000)
        await send(pictures, 18000)
        frame = await asyncio.wait_for(second.frames.get(), 1)
        data = frame[view._VIDEO_HEADER.size :]
        (tmp_path / "recovered.h264").write_bytes(data)
        observed["received_nals"] = [n[0] & 31 for n in video_rtp.split_annex_b(data)]
        decoded = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "h264",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgb24",
                "pipe:1",
            ],
            input=data,
            capture_output=True,
        )
        observed["ffmpeg_returncode"] = decoded.returncode
        observed["ffmpeg_error"] = decoded.stderr.decode()
        (tmp_path / "gap-observed.json").write_text(json.dumps(observed, indent=2))
        assert decoded.returncode == 0, observed
        assert len(decoded.stdout) == 160 * 120 * 3
        pixel = decoded.stdout[(60 * 160 + 80) * 3 :][:3]
        assert pixel[0] > 150 and pixel[1] < 50 and pixel[2] < 50
        assert (
            client.video_rtp_socket is original and client.video_rtcp_socket is control
        )
        borrowed = (snapshot.rtp_socket, snapshot.rtcp_socket)
        assert borrowed == (original, control)
        assert snapshot.media_stream is client.video_stream
        assert snapshot.media_stream.rtp_socket is original
        await client.close()
        assert original.fileno() == control.fileno() == -1
        ended.set()
        await asyncio.wait_for(task, 2)
        task = None
        assert store["video_drop_wait_keyframe"] == 1
        observed.update(sip_closed_originals=True, no_duplicate_descriptors=True,
            maximum_extra_fds=0, video_drop_wait_keyframe=store["video_drop_wait_keyframe"])
        (tmp_path / "gap-observed.json").write_text(json.dumps(observed, indent=2))
    finally:
        if second is not None:
            second.finish.set()
        if task is not None:
            await asyncio.wait_for(task, 2)
        await client.close()
        for sock in sockets:
            sock.close()
    assert (
        not media.sessions_for("video") and original.fileno() == control.fileno() == -1
    )


@pytest.mark.parametrize("owner_kind", ["client", "media", "client_with_incomplete_media"])
async def test_video_websocket_uses_the_canonical_stream(monkeypatch, socket_enabled, owner_kind):
    from custom_components.voip_stack.ha.web import video_ws_view as view
    from custom_components.voip_stack.ha.media import media_ports
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from .sip_peer_sockets import bind_media_pair

    original, control = bind_media_pair()
    client = SipCallClient(local_ip="127.0.0.1", local_name="owned", call_id="owned-dialog",
        local_sip_port=5060, local_rtp_port=0, video_rtp_socket=original, video_rtcp_socket=control)
    registry = CallRegistry(allow_dark_sessions=True)
    registry.upsert("owned-dialog", state="in_call", owner='browser_phone')
    sip_calls.attach_sip_client(registry, "owned-dialog", "owned-dialog", client, state="in_call")
    descriptor = {"video_rtp_socket": original, "video_rtcp_socket": control,
        "local_video_rtp_port": original.getsockname()[1]}
    if owner_kind != "client":
        registry.attach_media("owned-dialog", descriptor if owner_kind == "media" else {})
    stream_owners = PermanentMediaStreams()
    runtime = SimpleNamespace(sip=registry, rtp_port_pool=stream_owners.pool, media_streams=stream_owners)
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(view, "call_projection", lambda _: registry)
    monkeypatch.setattr(socket.socket, "dup", lambda _: pytest.fail("A permanent stream must not duplicate descriptors"))
    session = view._VideoMediaSession(call_id="owned-dialog", local_rtp_port=original.getsockname()[1],
        remote_rtp_host="127.0.0.1", remote_rtp_port=40000, remote_rtcp_host="127.0.0.1",
        remote_rtcp_port=40001, remote_rtcp_mux=False, video_format=sdp.RtpVideoFormat(103),
        local_direction="recvonly", rtp_socket=original, rtcp_socket=control)
    try:
        view._bind_video_stream(object(), session)
        stream = session.media_stream
        assert stream.rtp_socket is original and stream.rtcp_socket is control
        await stream.start()
        first = stream.prepare_consumer(object(), lambda *_args: None).commit()
        second = stream.prepare_consumer(object(), lambda *_args: None).commit()
        assert not first.detach() and second.current
        assert second.detach() and original.fileno() >= 0 and control.fileno() >= 0
        packets = asyncio.Queue()
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            peer.sendto(b"queued-during-ws-gap", original.getsockname())
            await asyncio.sleep(.01)
            stream.prepare_consumer(object(), lambda data, _: packets.put_nowait(data)).commit()
            assert await asyncio.wait_for(packets.get(), 1) == b"queued-during-ws-gap"
        finally:
            peer.close()
        await stream.close()
        assert original.fileno() == control.fileno() == -1
        assert not runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session.media_stream is not None:
            await session.media_stream.close()
        await client.close()
        original.close()
        control.close()


async def test_video_stale_consumer_preparation_does_not_close_the_winner(socket_enabled):
    from custom_components.voip_stack.pbx.bridge.media_leg import StaleMediaConnection
    from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
    from .sip_peer_sockets import bind_media_pair
    original, control = bind_media_pair()
    stream = MediaStream(original.getsockname()[1], rtp_socket=original, rtcp_socket=control)
    try:
        await stream.start()
        stale = stream.prepare_consumer(object(), lambda *_args: None)
        winner = stream.prepare_consumer(object(), lambda *_args: None).commit()
        with pytest.raises(StaleMediaConnection):
            stale.commit()
        assert winner.current and original.fileno() >= 0 and control.fileno() >= 0
    finally:
        await stream.close()


async def test_live_document_video_retargets_both_directions_without_moving_either_leg(hass, socket_enabled):
    """An unchanged document lease follows accepted consumers on permanent RTP legs."""
    from io import BytesIO
    import struct
    from PIL import Image
    from custom_components.voip_stack.core import rtp, sdp, video_rtp
    from custom_components.voip_stack.core.transactions import MutationJournal
    from functools import partial
    from custom_components.voip_stack.ha.media.relay_codecs import RelayCodecs
    from custom_components.voip_stack.drivers.ws.video_jpeg_normalizer import BrowserJpegNormalizer
    from custom_components.voip_stack.drivers.ws.frame_sip_video import FrameSipVideoConnection
    from custom_components.voip_stack.drivers.ws.frame_video_port import FrameVideoPort
    from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
    from custom_components.voip_stack.pbx.call.session import CallSession
    from custom_components.voip_stack.drivers.sip.sip_video_relay import VideoRtpPeer
    from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner
    from .sip_peer_sockets import bind_media_pair

    pairs = [bind_media_pair() for _ in range(4)]
    source_pair, target_pair, remote_source, remote_target = pairs
    streams = tuple(MediaStream(pair[0].getsockname()[1], rtp_socket=pair[0], rtcp_socket=pair[1])
        for pair in (source_pair, target_pair))
    frames, session = FrameVideoPort(), CallSession("video-retarget", 1)
    fmt = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", direction="sendrecv")
    peers = tuple(VideoRtpPeer("127.0.0.1", pair[0].getsockname()[1], pair[1].getsockname()[1],
        fmt, local_video_format=fmt) for pair in (remote_source, remote_target))
    owner = MediaWebSocketOwner(client_id="retained-document", user_id="owner")
    lease = frames.acquire_document(owner, is_current=lambda: session.live)
    components = []
    header = struct.Struct("!BBI")
    picture = BytesIO()
    Image.new("RGB", (16, 16), (230, 15, 20)).save(picture, "JPEG", quality=80, subsampling=2)
    jpeg = picture.getvalue()
    expected = Image.open(BytesIO(jpeg)).convert("RGB").tobytes()

    def assert_picture(data):
        # PIL independently decodes the recovered image, so valid RTP alone
        # cannot satisfy the media assertion.
        recovered = Image.open(BytesIO(data)).convert("RGB")
        assert recovered.size == (16, 16)
        assert recovered.tobytes() == expected

    async def connect(index, *, commit=True):
        connection = FrameSipVideoConnection(session, frames, streams[index], peers[index],
            make_jpeg_normalizer=partial(BrowserJpegNormalizer, RelayCodecs(hass)), is_current=lambda: session.live, document_direction="sendrecv")
        components.append(connection)
        await connection.prepare()
        if commit:
            connection.commit()
            await asyncio.wait_for(connection.started.wait(), 2)
            assert connection.connected
        return connection

    async def camera(timestamp, index):
        remote = (remote_source, remote_target)[index]
        assert lease.send(header.pack(1, 1, timestamp) + jpeg)
        decoder, packets = video_rtp.JpegDepacketizer(), []
        async with asyncio.timeout(2):
            while True:
                raw, sender = await hass.loop.sock_recvfrom(remote[0], 65535)
                packet = rtp.parse_packet(raw)
                if packet.payload_type != 26 or not packet.payload:
                    continue
                packets.append(packet)
                result = decoder.push(packet)
                if result is not None:
                    assert_picture(result.data)
                    assert sender[1] == streams[index].local_port
                    assert {packet.ssrc for packet in packets} == {streams[index].state["video_sender"].ssrc}
                    return packets

    async def picture_to_browser(index, sequence):
        remote = (remote_source, remote_target)[index]
        for packet in video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=sequence,
                timestamp=sequence * 9000, ssrc=777 + index):
            await hass.loop.sock_sendto(remote[0], rtp.build_packet(packet),
                ("127.0.0.1", streams[index].local_port))
        actual = await asyncio.wait_for(lease.receive(), 2)
        assert header.unpack_from(actual) == (1, 1, sequence * 9000)
        assert_picture(actual[header.size:])

    try:
        original = await connect(0)
        original_sender = streams[0].state["video_sender"]
        await camera(9000, 0)
        await picture_to_browser(0, 10)
        candidate = await connect(1, commit=False)
        identities = tuple((stream.rtp_socket, stream.rtcp_socket, stream.rtp_transport, stream.rtcp_transport)
            for stream in streams)
        previous = (frames.attachment, streams[0].attachment, frames.media_generation,
            streams[0].media_generation, original.leg.peer)
        # A failed common publication rolls back before the new worker runs;
        # the previous accepted connection remains the live consumer.
        with pytest.raises(RuntimeError, match="injected publication failure"):
            with MutationJournal():
                candidate.commit()
                assert candidate.connected
                raise RuntimeError("injected publication failure")
        await candidate.stop()
        assert original.connected and not candidate.connected
        assert (frames.attachment, streams[0].attachment, frames.media_generation,
            streams[0].media_generation, original.leg.peer) == previous
        assert frames.document is lease and lease.current and lease.owner is owner
        await camera(18000, 0)
        await picture_to_browser(0, 20)

        accepted = await connect(1)
        await original.stop()
        assert accepted.connected and frames.document is lease and lease.current
        assert tuple((stream.rtp_socket, stream.rtcp_socket, stream.rtp_transport, stream.rtcp_transport)
            for stream in streams) == identities
        await camera(27000, 1)
        await picture_to_browser(1, 30)

        returned = await connect(0)
        await accepted.stop()
        assert returned.connected and frames.document is lease and lease.current
        assert streams[0].state["video_sender"] is original_sender
        assert tuple((stream.rtp_socket, stream.rtcp_socket, stream.rtp_transport, stream.rtcp_transport)
            for stream in streams) == identities
        await camera(36000, 0)
        await picture_to_browser(0, 40)
    finally:
        for component in reversed(components):
            await component.stop()
        await frames.close()
        for stream in streams:
            await stream.close()
        for pair in pairs:
            for sock in pair:
                sock.close()
        await asyncio.sleep(0)
        assert not session.tasks, "All video consumers are Call-supervised and drained"


@pytest.mark.parametrize(
    "change",
    [
        "terminated",
        "generation",
        "call_replaced",
        "runtime_replaced",
        "owner_replaced",
        "owner_revoked",
        "shutdown",
        "media_removed",
        "media_updated",
    ],
)
async def test_handshake_rechecks_call_claim_and_current_media(monkeypatch, change):
    from aiohttp import web
    from custom_components.voip_stack.ha.web import video_ws_view as view
    from custom_components.voip_stack.pbx.call.phases import SessionPhase
    from custom_components.voip_stack.ha.web.media_ws_session import (
        ClaimedMediaWebSocket,
        MediaWebSocketSession,
    )
    from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
    from custom_components.voip_stack.drivers.ws.runtime import BrowserMediaRuntime
    from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner

    runtime = CallRegistry(allow_dark_sessions=True)
    call = runtime.create_session("owned")
    current_runtime = [runtime]
    media = BrowserMediaRuntime()
    owners = media.owners_for("video")
    owner = MediaWebSocketOwner(user_id="user", client_id="client")
    key = "phone|owned"
    owners[key] = owner
    lease = MediaWebSocketSession(
        media, owners, media.owner_lock_for("video"), key, owner, lambda: None
    )
    snapshots = [SimpleNamespace(call_id="owned", revision=1)]
    closed = []
    attached = []

    async def handshake(_):
        if change == "terminated":
            call.phase = SessionPhase.TERMINATED
        elif change == "generation":
            from custom_components.voip_stack.pbx.call.causes import TerminalReason
            from custom_components.voip_stack.pbx.call.termination import TerminationIntent
            await call.terminate(TerminationIntent(TerminalReason.LOCAL_HANGUP))
            successor = runtime.create_session("owned")
            assert successor.generation != call.generation
        elif change == "call_replaced":
            runtime.calls["owned"] = SimpleNamespace(
                live=True, generation=call.generation
            )
        elif change == "runtime_replaced":
            current_runtime[0] = CallRegistry(allow_dark_sessions=True)
        elif change == "owner_replaced":
            owners[key] = MediaWebSocketOwner()
        elif change == "owner_revoked":
            owner.revoke()
        elif change == "shutdown":
            media.shutdown.set()
        elif change == "media_removed":
            snapshots.clear()
        elif change == "media_updated":
            snapshots[:] = [SimpleNamespace(call_id="owned", revision=2)]

    async def close(**kwargs):
        closed.append(kwargs)

    ws = SimpleNamespace(prepare=handshake, close=close)

    def resolve():
        if not snapshots:
            raise web.HTTPConflict()
        return snapshots[0]

    prepared = SimpleNamespace(
        context=SimpleNamespace(hass=object(), endpoint_id="phone"),
        registry=runtime,
        resolve_current=resolve,
    )

    async def prepare_request(*args, **kwargs):
        return prepared

    @asynccontextmanager
    async def claim(*args, **kwargs):
        # This fixture isolates the video handshake/state guards. Account
        # authorization runs separately through the real HTTP media tests.
        yield ClaimedMediaWebSocket(ws, owner, lease, validate=lambda: None)

    async def run(*args, **kwargs):
        attached.append(args[2])

    monkeypatch.setattr(view, "async_prepare_media_websocket_request", prepare_request)
    monkeypatch.setattr(view, "async_claimed_media_websocket", claim)
    monkeypatch.setattr(view, "call_projection", lambda _: current_runtime[0])
    monkeypatch.setattr(view, "_bind_video_stream", lambda _, s: attached.append(s))
    monkeypatch.setattr(view, "_run_video_session", run)
    assert (
        await view.VoipVideoWebSocketView().get(SimpleNamespace(transport=None)) is ws
    )
    if change == "media_updated":
        assert (
            not closed and len(attached) == 2 and all(s.revision == 2 for s in attached)
        )
    else:
        assert not attached and closed == [
            {
                "code": 1008,
                "message": b"video media changed before attachment"
                if change == "media_removed"
                else b"video call changed before attachment",
            }
        ]
