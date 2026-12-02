"""Production video WS runner, independent UDP sender and FFmpeg oracle."""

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
    from custom_components.voip_stack import video_ws_view as view
    from custom_components.voip_stack.core import rtp, sdp, video_rtp
    from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
    from custom_components.voip_stack.runtime_data import BrowserMediaRuntime
    from custom_components.voip_stack.sip_client import SipCallClient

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
    registry = SipEndpointRuntime(allow_dark_sessions=True)
    registry.upsert("gap-call", state="in_call", owner="ha_softphone")
    registry.attach_sip_client("gap-call", "gap-call", client, state="in_call")
    media = BrowserMediaRuntime()
    store = {"call_id": "gap-call"}
    ended = asyncio.Event()
    from custom_components.voip_stack import media_ports
    runtime = SimpleNamespace(media=media, sip=registry, rtp_port_pool={})
    monkeypatch.setattr(view, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(view, "call_projection", lambda _: registry)
    monkeypatch.setattr(view, "_ha_softphone_store", lambda *_: store)
    monkeypatch.setattr(view, "_publish_ha_softphone_state", lambda *a, **k: None)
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
    from custom_components.voip_stack import video_ws_view as view, media_ports
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
    from custom_components.voip_stack.sip_client import SipCallClient
    from .sip_peer_sockets import bind_media_pair

    original, control = bind_media_pair()
    client = SipCallClient(local_ip="127.0.0.1", local_name="owned", call_id="owned-dialog",
        local_sip_port=5060, local_rtp_port=0, video_rtp_socket=original, video_rtcp_socket=control)
    registry = SipEndpointRuntime(allow_dark_sessions=True)
    registry.upsert("owned-dialog", state="in_call", owner="ha_softphone")
    registry.attach_sip_client("owned-dialog", "owned-dialog", client, state="in_call")
    descriptor = {"video_rtp_socket": original, "video_rtcp_socket": control,
        "local_video_rtp_port": original.getsockname()[1]}
    if owner_kind != "client":
        registry.attach_media("owned-dialog", descriptor if owner_kind == "media" else {})
    runtime = SimpleNamespace(sip=registry, rtp_port_pool={})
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
        assert not runtime.rtp_port_pool["used"]
    finally:
        if session.media_stream is not None:
            await session.media_stream.close()
        await client.close()
        original.close()
        control.close()


async def test_video_stale_consumer_preparation_does_not_close_the_winner(socket_enabled):
    from custom_components.voip_stack.media_leg import MediaStream, StaleMediaConnection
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


async def test_live_video_ws_retargets_both_directions_without_moving_either_leg(monkeypatch, socket_enabled):
    from io import BytesIO
    from PIL import Image
    from aiohttp import WSMsgType
    from custom_components.voip_stack import video_ws_view as view, media_ports
    from custom_components.voip_stack.core import rtp, sdp, video_rtp
    from custom_components.voip_stack.media_leg import MediaConnection, MediaStream
    from custom_components.voip_stack.video_browser_connection import VideoBrowserConnection
    from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
    from custom_components.voip_stack.runtime_data import BrowserMediaRuntime
    from custom_components.voip_stack.sip_client import SipCallClient
    from .sip_peer_sockets import bind_media_pair

    pairs = [bind_media_pair() for _ in range(4)]
    source_pair, target_pair, remote_source, remote_target = pairs
    registry = SipEndpointRuntime(allow_dark_sessions=True)
    registry.upsert("video-retarget", state="in_call", owner="ha_softphone")
    client = SipCallClient(local_ip="127.0.0.1", local_name="retarget", call_id="video-retarget",
        local_sip_port=5060, local_rtp_port=0, video_rtp_socket=source_pair[0], video_rtcp_socket=source_pair[1])
    registry.attach_sip_client("video-retarget", "video-retarget", client, state="in_call")
    runtime = SimpleNamespace(sip=registry, media=BrowserMediaRuntime(), rtp_port_pool={})
    store = {"call_id": "video-retarget"}
    ended = asyncio.Event()
    monkeypatch.setattr(view, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    monkeypatch.setattr(view, "call_projection", lambda _: registry)
    monkeypatch.setattr(view, "_ha_softphone_store", lambda *_: store)
    monkeypatch.setattr(view, "_publish_ha_softphone_state", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(view, "debug_mode", lambda _: False)
    monkeypatch.setattr(view, "listen_for_media_call_end", lambda *_, **_kwargs: (ended, lambda: None))

    class WebSocket:
        def __init__(self):
            self.ready = asyncio.Event()
            self.messages, self.frames, self.controls = asyncio.Queue(), asyncio.Queue(), asyncio.Queue()
        async def send_json(self, payload):
            self.controls.put_nowait(payload)
            self.ready.set()
        async def send_bytes(self, frame):
            self.frames.put_nowait(frame)
        async def close(self, **_kwargs):
            self.messages.put_nowait(None)
        def __aiter__(self):
            return self
        async def __anext__(self):
            message = await self.messages.get()
            if message is None:
                raise StopAsyncIteration
            return message

    fmt = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG")
    session = view._VideoMediaSession(call_id="video-retarget", local_rtp_port=source_pair[0].getsockname()[1],
        remote_rtp_host="127.0.0.1", remote_rtp_port=remote_source[0].getsockname()[1],
        remote_rtcp_host="127.0.0.1", remote_rtcp_port=remote_source[1].getsockname()[1],
        remote_rtcp_mux=False, video_format=fmt, local_direction="sendrecv", camera_send_enabled=True,
        rtp_socket=source_pair[0], rtcp_socket=source_pair[1])
    view._bind_video_stream(object(), session)
    source_stream = session.media_stream
    target_stream = MediaStream(target_pair[0].getsockname()[1], rtp_socket=target_pair[0], rtcp_socket=target_pair[1])
    contract = SimpleNamespace(video_format=fmt, send_video_format=fmt, recv_video_format=fmt,
        remote_video_rtp_host="127.0.0.1", remote_video_rtp_port=remote_target[0].getsockname()[1],
        remote_video_rtcp_host="127.0.0.1", remote_video_rtcp_port=remote_target[1].getsockname()[1],
        remote_video_rtcp_mux=False, remote_video_payload_types=(26,), remote_video_connection_held=False)
    websocket = WebSocket()
    task = asyncio.create_task(view._run_video_session(object(), websocket, session, endpoint_id="phone"))
    connection = None
    loop = asyncio.get_running_loop()
    picture = BytesIO()
    Image.new("RGB", (16, 16), (230, 15, 20)).save(picture, "JPEG", quality=80, subsampling=2)
    jpeg = picture.getvalue()

    async def camera(timestamp, remote):
        websocket.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=view._VIDEO_HEADER.pack(1, 1, timestamp) + jpeg))
        decoder = video_rtp.JpegDepacketizer()
        async with asyncio.timeout(2):
            while True:
                raw, sender = await loop.sock_recvfrom(remote[0], 65535)
                if len(raw) >= 12 and raw[1] & 127 == 26:
                    result = decoder.push(rtp.parse_packet(raw))
                    if result is not None:
                        assert Image.open(BytesIO(result.data)).size == (16, 16)
                        return sender

    async def picture_to_browser(remote, local_port, sequence):
        for packet in video_rtp.packetize_jpeg(jpeg, payload_type=26, sequence=sequence,
                timestamp=sequence * 9000, ssrc=777):
            await loop.sock_sendto(remote[0], rtp.build_packet(packet), ("127.0.0.1", local_port))
        actual = await asyncio.wait_for(websocket.frames.get(), 2)
        assert Image.open(BytesIO(actual[view._VIDEO_HEADER.size:])).size == (16, 16)

    try:
        await asyncio.wait_for(websocket.ready.wait(), 2)
        assert (await camera(9000, remote_source))[1] == source_stream.local_port
        await picture_to_browser(remote_source, source_stream.local_port, 10)
        old_transport = source_stream.rtp_transport
        connection = VideoBrowserConnection(session, target_stream, contract, direction="sendrecv", camera_send=True)
        await connection.prepare()
        assert session.media_stream is source_stream
        transaction = MediaConnection(*connection.prepared_attachments)
        transaction.commit(flush=False)
        connection.activate()
        transaction.flush()
        async with asyncio.timeout(2):
            while (await websocket.controls.get()).get("type") != "media_update":
                pass
        assert session.media_stream is target_stream
        assert source_stream.rtp_transport is old_transport
        assert source_stream.rtp_socket is source_pair[0] and target_stream.rtp_socket is target_pair[0]
        assert (await camera(18000, remote_target))[1] == target_stream.local_port
        await picture_to_browser(remote_target, target_stream.local_port, 20)
        assert source_stream.attachment.owner is connection.hold
        transaction.rollback()
        connection.rollback_activation()
        await connection.stop()
        assert session.media_stream is source_stream and session.media_current
        async with asyncio.timeout(2):
            while (await websocket.controls.get()).get("type") != "media_update":
                pass
        assert (await camera(27000, remote_source))[1] == source_stream.local_port
    finally:
        websocket.messages.put_nowait(None)
        await asyncio.wait_for(task, 2)
        if connection is not None:
            await connection.stop()
        await client.close()
        await target_stream.close()
        for pair in pairs:
            for sock in pair:
                sock.close()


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
    from custom_components.voip_stack import video_ws_view as view
    from custom_components.voip_stack.endpoint_session import SessionPhase
    from custom_components.voip_stack.media_ws_session import (
        ClaimedMediaWebSocket,
        MediaWebSocketSession,
    )
    from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
    from custom_components.voip_stack.runtime_data import BrowserMediaRuntime
    from custom_components.voip_stack.websocket_owner import MediaWebSocketOwner

    runtime = SipEndpointRuntime(allow_dark_sessions=True)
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
            call.generation += 1
        elif change == "call_replaced":
            runtime.calls["owned"] = SimpleNamespace(
                live=True, generation=call.generation
            )
        elif change == "runtime_replaced":
            current_runtime[0] = SipEndpointRuntime(allow_dark_sessions=True)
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
        return None, snapshots[0]

    prepared = SimpleNamespace(
        context=SimpleNamespace(hass=object(), endpoint_id="phone", local_bridge=None),
        registry=runtime,
        local_call=None,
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
