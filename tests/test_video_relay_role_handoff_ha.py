"""A new routing orientation keeps both real video legs and their RTP state."""

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.drivers.sip.streams import PermanentMediaStreams
from custom_components.voip_stack.ha.media import media_ports
from custom_components.voip_stack.core import rtp, sdp, video_rtcp
from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay, VideoRtpPeer
from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
from .sip_peer_sockets import bind_media_pair

pytestmark = pytest.mark.ha


async def test_new_video_role_connection_preserves_sockets_and_routes_both_directions(monkeypatch, socket_enabled):
    stream_owners = PermanentMediaStreams()
    runtime = SimpleNamespace(rtp_port_pool=stream_owners.pool, media_streams=stream_owners)
    monkeypatch.setattr(media_ports, "require_runtime_data", lambda _: runtime)
    local = [bind_media_pair() for _ in range(2)]
    remote = [bind_media_pair() for _ in range(2)]
    streams = [media_ports.acquire_media_stream(object(), pair[0].getsockname()[1],
        rtp_socket=pair[0], rtcp_socket=pair[1]) for pair in local]
    formats = [sdp.RtpVideoFormat(payload_type=pt, encoding="H264", packetization_mode=1)
        for pt in (103, 108)]
    peers = [VideoRtpPeer("127.0.0.1", pair[0].getsockname()[1], pair[1].getsockname()[1], fmt)
        for pair, fmt in zip(remote, formats)]
    first = SipVideoRtpRelay(left=peers[0], right=peers[1],
        left_stream=streams[0], right_stream=streams[1])
    replacement = SipVideoRtpRelay(left=peers[1], right=peers[0],
        left_stream=streams[1], right_stream=streams[0])
    loop = asyncio.get_running_loop()

    async def verify(source, sequence):
        destination = 1 - source
        packet = rtp.RtpPacket(formats[source].payload_type, sequence, sequence * 9000,
            0x11223344 + source, b"\x65\x88\x84\x21", marker=True)
        await loop.sock_sendto(remote[source][0], rtp.build_packet(packet),
            ("127.0.0.1", streams[source].local_port))
        async with asyncio.timeout(1):
            while True:
                raw, sender = await loop.sock_recvfrom(remote[destination][0], 65535)
                if len(raw) < 12 or raw[0] >> 6 != 2 or raw[1] & 127 != formats[destination].payload_type:
                    continue
                actual = rtp.parse_packet(raw)
                if actual.sequence == sequence:
                    break
        assert actual.payload_type == formats[destination].payload_type
        assert (actual.sequence, actual.timestamp, actual.ssrc, actual.payload) == (
            packet.sequence, packet.timestamp, packet.ssrc, packet.payload)
        assert sender[1] == streams[destination].local_port

    try:
        await first.start()
        identities = [(stream.rtp_socket, stream.rtcp_socket, stream.rtp_transport,
            stream.rtcp_transport, stream.lease) for stream in streams]
        await verify(0, 10)
        await verify(1, 20)
        receive_states = [video_leg(stream).peer.receive_state for stream in streams]
        await replacement.prepare()
        assert all(stream.attachment.owner is first for stream in streams)
        await verify(0, 11)
        replacement.commit()
        await first.stop()
        await verify(0, 12)
        await verify(1, 21)
        assert [(stream.rtp_socket, stream.rtcp_socket, stream.rtp_transport,
            stream.rtcp_transport, stream.lease) for stream in streams] == identities
        assert all(stream.attachment.owner is replacement for stream in streams)
        assert [video_leg(stream).peer.receive_state for stream in streams] == receive_states
        assert replacement.left_stream is streams[1] and replacement.right_stream is streams[0]
        control = video_rtcp.build_receiver_compound(0x11223344, 0x11223345)
        await loop.sock_sendto(remote[0][1], control, ("127.0.0.1", streams[0].local_port + 1))
        async with asyncio.timeout(1):
            while True:
                actual, sender = await loop.sock_recvfrom(remote[1][1], 65535)
                if actual == control:
                    break
        assert actual == control and sender[1] == streams[1].local_port + 1
        assert len(runtime.rtp_port_pool.snapshot().used_ports) == 2
    finally:
        await asyncio.gather(first.stop(), replacement.stop())
        await asyncio.gather(*(stream.close() for stream in streams))
        for pair in (*local, *remote):
            for sock in pair:
                sock.close()
    assert not runtime.rtp_port_pool.snapshot().used_ports
