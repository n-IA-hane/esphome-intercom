"""A failed initial browser commit restores the retained video contract."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.drivers.sip.streams import PermanentMediaStreams
from custom_components.voip_stack.ha.media import media_ports
from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
from custom_components.voip_stack.drivers.sip.sip_video_relay import VideoRtpPeer
from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection, video_leg
from .sip_peer_sockets import bind_media_pair

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("withdrawn", [False, True])
@pytest.mark.parametrize("successor", [False, True, "same-peer", "consumer-round-trip"])
async def test_failed_video_activation_restores_only_its_exact_contract(
    monkeypatch, socket_enabled, withdrawn, successor,
):
    stream_owners = PermanentMediaStreams()
    runtime = SimpleNamespace(rtp_port_pool=stream_owners.pool, media_streams=stream_owners)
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
        if successor == "same-peer":
            # Even an unchanged SDP or a second withdrawal is a newer decision.
            current = video_leg(stream).peer
            video_leg(stream).accept(current)
            assert not candidate.rollback_activation()
            assert video_leg(stream).peer is current
        elif successor == "consumer-round-trip":
            newer = MediaConnection(stream.prepare_disconnect(object()))
            newer.commit()
            assert newer.rollback()
            assert stream.attachment is initial_token
            current = video_leg(stream).peer
            assert not candidate.rollback_activation()
            assert video_leg(stream).peer is current
        elif successor:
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
    assert not runtime.rtp_port_pool.snapshot().used_ports
    assert not runtime.rtp_port_pool.snapshot().lease_counts


@pytest.mark.parametrize("outcome", ["aborted", "new-contract", "replacement", "committed"])
async def test_initial_h264_packets_only_reach_the_committed_successor(socket_enabled, outcome):
    from custom_components.voip_stack.drivers.sip.video_media_leg import VideoStartup
    from custom_components.voip_stack.drivers.sip.media_stream import MediaStream

    pair = bind_media_pair()
    stream = MediaStream(pair[0].getsockname()[1], rtp_socket=pair[0], rtcp_socket=pair[1])
    peer = VideoRtpPeer("127.0.0.1", 5004, 5005, sdp.RtpVideoFormat(103, direction="sendonly"))
    startup = VideoStartup()
    startup.bind(stream)
    hold = VideoHoldConnection(stream, peer)
    try:
        await hold.start()
        source = ("127.0.0.1", 5004)
        packets = [rtp.build_packet(rtp.RtpPacket(103, seq, 90000, 123, b"\x65\x88\x84"))
                   for seq in range(65)]
        stream.receive(packets[0], ("127.0.0.2", 5004))
        for packet in packets:
            stream.receive(packet, source)
        assert not hold.received and hold.dropped == 2
        assert hold.peer.receive_state.ssrc is None
        delivered = []
        owner = object()
        if outcome == "replacement":
            stream.prepare_disconnect(object()).commit()
        if outcome == "new-contract":
            video_leg(stream).accept(replace(peer, advertised_port=5006))
        stream.prepare_consumer(owner, lambda data, _: delivered.append(data)).commit()
        startup.finish(None if outcome == "aborted" else owner)
        startup.finish(owner)
        assert delivered == (packets[:64] if outcome == "committed" else [])
        assert video_leg(stream).startup is None
        assert not startup.packets
    finally:
        await hold.stop()
        await stream.close()
        for sock in pair:
            sock.close()
