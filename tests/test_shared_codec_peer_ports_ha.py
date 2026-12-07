"""The independent codec peer owns both advertised RTP and RTCP ports."""

import asyncio
import errno
import socket

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.core.video_rtcp import parse_compound
from custom_components.voip_stack.drivers.sip.audio_rtcp import (
    AudioRtcpSession,
    audio_rtcp_target,
)
from tests.support.shared_codec_peer import CASES, CodecPeer, audio_sdp

pytestmark = pytest.mark.ha


async def test_codec_peer_reserves_rtcp_before_signalling_and_releases_both(socket_enabled):
    case = next(case for case in CASES if case.name == "G722")
    peer = CodecPeer(case, "isolated-codec-peer", "test-only")
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    owned = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    owned.bind(("127.0.0.1", 0))
    owned.setblocking(False)
    reports = None
    transport = None
    target = audio_rtcp_target(audio_sdp(case, peer.media_port))
    try:
        assert target == ("127.0.0.1", peer.media_port + 1)
        with pytest.raises(OSError) as conflict:
            probe.bind(target)
        assert conflict.value.errno == errno.EADDRINUSE

        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(
            lambda: peer, local_addr=("127.0.0.1", 0)
        )
        assert transport.get_extra_info("sockname") != target
        reports = AudioRtcpSession(
            local_port=owned.getsockname()[1], remote_host=target[0],
            remote_port=target[1], local_ssrc=0x11223344, clock_rate=8000,
            minimum_interval=5,
        )
        await reports.start(sock=owned, start_reports=False)
        reports.send_report()
        async with asyncio.timeout(2):
            raw, address = await loop.sock_recvfrom(peer.rtcp, 4096)
        assert address[1] == reports.local_port
        assert [packet.packet_type for packet in parse_compound(raw)] == [201, 202]
        assert peer.signalling == []
        with pytest.raises(sip.SipError, match="missing CRLF CRLF"):
            peer.datagram_received(b"invalid SIP", address)
    finally:
        if reports is not None:
            await reports.close()
        else:
            owned.close()
        await peer.close()
        probe.close()
    assert peer.media.fileno() == peer.rtcp.fileno() == -1
    for port in (peer.media_port, target[1]):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as released:
            released.bind(("127.0.0.1", port))
