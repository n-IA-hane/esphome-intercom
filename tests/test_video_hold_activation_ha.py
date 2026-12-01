"""A failed initial browser commit restores the retained video contract."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.voip_stack import media_ports
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.media_leg import MediaConnection
from custom_components.voip_stack.sip_video_relay import VideoRtpPeer
from custom_components.voip_stack.video_media_leg import VideoHoldConnection, video_leg
from .sip_peer_sockets import bind_media_pair

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("withdrawn", [False, True])
@pytest.mark.parametrize("successor", [False, True])
async def test_failed_video_activation_restores_only_its_exact_contract(
    monkeypatch, socket_enabled, withdrawn, successor,
):
    runtime = SimpleNamespace(rtp_port_pool={})
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    local_pair, remote_pair = bind_media_pair(), bind_media_pair()
    stream = media_ports.acquire_media_stream(object(), local_pair[0].getsockname()[1],
        rtp_socket=local_pair[0], rtcp_socket=local_pair[1])
    fmt = sdp.RtpVideoFormat(103, encoding="H264", packetization_mode=1)
    peer = VideoRtpPeer("127.0.0.1", remote_pair[0].getsockname()[1],
        remote_pair[1].getsockname()[1], fmt)
    original = VideoHoldConnection(stream, peer)
    proposed = replace(peer, video_format=replace(fmt, direction="recvonly"),
        local_video_format=replace(fmt, direction="recvonly"))
    if withdrawn:
        proposed = replace(proposed, port=0, rtcp_port=0,
            advertised_port=0, advertised_rtcp_port=0, connection_held=True)
    candidate = None
    try:
        await original.start()
        initial_peer = video_leg(stream).peer
        initial_token = stream.attachment
        identity = (stream.rtp_socket, stream.rtcp_socket, stream.rtp_transport,
            stream.rtcp_transport, stream.lease,
            stream.rtp_socket.fileno(), stream.rtcp_socket.fileno())
        candidate = VideoHoldConnection(stream, proposed)
        await candidate.prepare()
        connection = MediaConnection(*candidate.prepared_attachments)
        connection.commit(flush=False)
        candidate.activate()
        assert stream.attachment is not initial_token
        assert video_leg(stream).peer is (None if withdrawn else candidate.peer)
        assert connection.rollback()
        if successor:
            newer = replace(peer, video_format=replace(fmt, direction="sendonly"),
                local_video_format=replace(fmt, direction="sendonly"))
            video_leg(stream).accept(newer)
            assert not candidate.rollback_activation()
            assert video_leg(stream).peer is newer
        else:
            assert candidate.rollback_activation()
            assert video_leg(stream).peer is initial_peer
            assert not candidate.rollback_activation()
        await candidate.stop()
        assert stream.attachment is initial_token and initial_token.current
        assert (stream.rtp_socket, stream.rtcp_socket, stream.rtp_transport,
            stream.rtcp_transport, stream.lease,
            stream.rtp_socket.fileno(), stream.rtcp_socket.fileno()) == identity
        assert not stream.lease.released
        # The restored consumer still receives independent UDP packets using
        # its original receive history, not a newly created socket/receiver.
        received = original.received
        loop = asyncio.get_running_loop()
        for sequence in (100, 101):
            packet = rtp.build_packet(rtp.RtpPacket(103, sequence, sequence * 9000,
                0x11223344, b"\x65\x88\x84\x21", marker=True))
            await loop.sock_sendto(remote_pair[0], packet, ("127.0.0.1", stream.local_port))
        async with asyncio.timeout(1):
            while original.received < received + 2:
                await asyncio.sleep(.001)
    finally:
        if candidate is not None:
            await candidate.stop()
        await original.stop()
        await stream.close()
        for sock in (*local_pair, *remote_pair):
            sock.close()
    assert not runtime.rtp_port_pool["used"]
    assert not runtime.rtp_port_pool["leases"]
