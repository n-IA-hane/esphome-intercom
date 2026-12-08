"""Independent UDP endpoints verify video connection changes on stable legs."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.drivers.sip.streams import PermanentMediaStreams
from custom_components.voip_stack.core import rtp, sdp, video_rtcp
from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection, StaleMediaConnection
from custom_components.voip_stack.ha.media import media_ports
from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay, VideoRtpPeer
from custom_components.voip_stack.drivers.sip.video_media_leg import VideoHoldConnection, video_leg
from .sip_peer_sockets import bind_media_pair

pytestmark = pytest.mark.ha


async def test_real_udp_hold_restore_and_replacement_keep_leg_socket_and_lease(monkeypatch, socket_enabled):
    stream_owners = PermanentMediaStreams()
    runtime = SimpleNamespace(rtp_port_pool=stream_owners.pool, media_streams=stream_owners)
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    hass = object()
    local_pairs = [bind_media_pair() for _ in range(3)]
    remote_pairs = [bind_media_pair() for _ in range(3)]
    streams = [media_ports.acquire_media_stream(hass, pair[0].getsockname()[1],
        rtp_socket=pair[0], rtcp_socket=pair[1]) for pair in local_pairs]
    peers = [VideoRtpPeer("127.0.0.1", pair[0].getsockname()[1], pair[1].getsockname()[1],
        sdp.RtpVideoFormat(payload_type=103, encoding="H264", packetization_mode=1)) for pair in remote_pairs]
    first = SipVideoRtpRelay(left=peers[0], right=peers[1], left_stream=streams[0], right_stream=streams[1])
    second = SipVideoRtpRelay(left=peers[0], right=peers[2], left_stream=streams[0], right_stream=streams[2])
    holds = []
    loop = asyncio.get_running_loop()
    source_identity = (streams[0].local_port, streams[0].rtp_socket, streams[0].rtcp_socket)
    lease_identity = streams[0].lease

    async def send(sequence, destination, *, delivered=True):
        packet = rtp.build_packet(rtp.RtpPacket(103, sequence, sequence * 9000, 0x11223344,
            b"\x65\x88\x84\x21", marker=True))
        await loop.sock_sendto(remote_pairs[0][0], packet, ("127.0.0.1", source_identity[0]))
        if delivered:
            async with asyncio.timeout(1):
                while True:
                    received, sender = await loop.sock_recvfrom(remote_pairs[destination][0], 65535)
                    if received == packet:
                        break
            assert sender[1] == streams[destination].local_port
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(loop.sock_recv(remote_pairs[destination][0], 65535), .03)

    try:
        await first.start()
        original_transports = (streams[0].rtp_transport, streams[0].rtcp_transport)
        await send(1, 1)
        hold = VideoHoldConnection(streams[0])
        holds.append(hold)
        await hold.prepare()
        await send(2, 1)
        transaction = MediaConnection(*hold.prepared_attachments)
        transaction.commit()
        hold.activate()
        await send(3, 1, delivered=False)
        assert hold.received == 1 and hold.peer.rx_ssrc == 0x11223344
        assert hold.restore()
        await hold.stop()
        await send(4, 1)

        parked = VideoHoldConnection(streams[0])
        holds.append(parked)
        await parked.start()
        await first.stop()
        await second.prepare()
        assert parked.current
        second.commit()
        await parked.stop()
        assert streams[0].attachment.owner is second
        await send(5, 2)
        control = video_rtcp.build_receiver_compound(0x11223344, 0)
        await loop.sock_sendto(remote_pairs[0][1], control, ("127.0.0.1", source_identity[0] + 1))
        async with asyncio.timeout(1):
            while True:
                actual, sender = await loop.sock_recvfrom(remote_pairs[2][1], 65535)
                if actual == control:
                    break
        assert actual == control and sender[1] == streams[2].local_port + 1
        assert (streams[0].local_port, streams[0].rtp_socket, streams[0].rtcp_socket) == source_identity
        assert (streams[0].rtp_transport, streams[0].rtcp_transport) == original_transports
        assert streams[0].lease is lease_identity and not lease_identity.released
        assert video_leg(streams[0]).peer.receive_state.ssrc == 0x11223344
        assert len(runtime.rtp_port_pool.snapshot().used_ports) == 3
    finally:
        for hold in holds:
            await hold.stop()
        await asyncio.gather(first.stop(), second.stop())
        await asyncio.gather(*(stream.close() for stream in streams))
        for pair in (*local_pairs, *remote_pairs):
            for sock in pair:
                sock.close()
    assert not runtime.rtp_port_pool.snapshot().used_ports
    assert not runtime.rtp_port_pool.snapshot().lease_counts
    assert not runtime.media_streams.snapshot()


async def test_failed_composite_prepare_leaves_previous_video_consumer(monkeypatch, socket_enabled):
    stream_owners = PermanentMediaStreams()
    runtime = SimpleNamespace(rtp_port_pool=stream_owners.pool, media_streams=stream_owners)
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    pairs = [bind_media_pair() for _ in range(2)]
    streams = [media_ports.acquire_media_stream(object(), pair[0].getsockname()[1],
        rtp_socket=pair[0], rtcp_socket=pair[1]) for pair in pairs]
    fmt = sdp.RtpVideoFormat(103, encoding="H264", packetization_mode=1)
    relay = SipVideoRtpRelay(left=VideoRtpPeer("127.0.0.1", 40000, 40001, fmt),
        right=VideoRtpPeer("127.0.0.1", 40002, 40003, fmt), left_stream=streams[0], right_stream=streams[1])
    previous = streams[0].prepare_consumer(object(), lambda *_args: None).commit()
    try:
        await relay.prepare()
        successor = streams[1].prepare_consumer(object(), lambda *_args: None).commit()
        with pytest.raises(StaleMediaConnection):
            MediaConnection(*relay.prepared_attachments).commit()
        await relay.stop()
        assert previous.current and successor.current
        assert all(not stream.closed for stream in streams)
    finally:
        await asyncio.gather(*(stream.close() for stream in streams))


async def test_accepted_video_reoffer_invalidates_prepared_connection_on_same_fds(monkeypatch, socket_enabled):
    """An accepted revision invalidates both halves of an older connection."""
    from dataclasses import replace

    stream_owners = PermanentMediaStreams()
    runtime = SimpleNamespace(rtp_port_pool=stream_owners.pool, media_streams=stream_owners)
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    pairs = [bind_media_pair() for _ in range(2)]
    streams = [media_ports.acquire_media_stream(object(), pair[0].getsockname()[1],
        rtp_socket=pair[0], rtcp_socket=pair[1]) for pair in pairs]
    fmt = sdp.RtpVideoFormat(103, encoding="H264", packetization_mode=1)
    original = VideoRtpPeer("127.0.0.1", 40000, 40001, fmt)
    hold = VideoHoldConnection(streams[0], original)
    connection = SipVideoRtpRelay(left=original,
        right=VideoRtpPeer("127.0.0.1", 40002, 40003, fmt),
        left_stream=streams[0], right_stream=streams[1])
    destination = streams[1].prepare_consumer(object(), lambda *_args: None).commit()
    try:
        await hold.start()
        identity = (streams[0].rtp_socket, streams[0].rtcp_socket,
                    streams[0].rtp_transport, streams[0].rtcp_transport, streams[0].lease)
        await connection.prepare()
        held_attachment = streams[0].attachment
        generation = streams[0].media_generation
        previous_peer = hold.peer
        accepted = replace(original, video_format=replace(fmt, direction="recvonly"),
            local_video_format=replace(fmt, direction="recvonly"))
        update = hold.prepare_media_update(accepted)
        update.commit()
        assert streams[0].media_generation == generation + 1
        assert hold.peer.receive_state is original.receive_state
        with pytest.raises(StaleMediaConnection):
            connection.commit()
        assert streams[0].attachment is held_attachment and hold.current
        assert streams[1].attachment is destination and destination.current
        assert (streams[0].rtp_socket, streams[0].rtcp_socket,
                streams[0].rtp_transport, streams[0].rtcp_transport, streams[0].lease) == identity
        assert video_leg(streams[0]).peer.video_format.direction == "recvonly"
        update.rollback()
        assert hold.peer is previous_peer and streams[0].media_generation == generation + 2
    finally:
        await connection.stop()
        await hold.stop()
        await asyncio.gather(*(stream.close() for stream in streams))
