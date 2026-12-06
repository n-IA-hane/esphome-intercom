"""A codec clock change keeps RTP and RTCP on the same permanent source."""

import asyncio
import socket
import struct

import pytest

from tests.voip_phase1_support import rtp, sdp, sip_rtp_bridge
from tests.permanent_media_support import make_audio_leg


def compound_packets(raw):
    """Decode the RFC 3550 wire layout independently of the production parser."""
    packets = []
    while raw:
        first, kind, words = struct.unpack_from("!BBH", raw)
        size = (words + 1) * 4
        assert first >> 6 == 2 and 4 <= size <= len(raw)
        packets.append((kind, raw[4:size]))
        raw = raw[size:]
    return packets


@pytest.mark.parametrize("send_path", ["pcm", "encoded"])
@pytest.mark.parametrize("symmetric", [True, False])
async def test_codec_clock_change_keeps_actual_rtp_and_rtcp_source(symmetric, send_path):
    loop = asyncio.get_running_loop()
    sockets = []

    def datagram():
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        sockets.append(sock)
        return sock

    remote, control = datagram(), datagram()
    pcmu = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    pcm_rx = sdp.RtpPcmFormat(97, "PCM", 16000, 1, 20)
    pcm_tx = sdp.RtpPcmFormat(112, "PCM", 16000, 1, 20)
    peer = sip_rtp_bridge.RtpPeer(
        "127.0.0.1", remote.getsockname()[1], 0, pcmu.audio_format,
        rtp_format=pcmu, send_rtp_format=pcmu,
        inbound_rtp_formats=(pcmu, pcm_rx), outbound_rtp_formats=(pcmu, pcm_tx),
        match_received_codec=symmetric, rtcp_host="127.0.0.1",
        rtcp_port=control.getsockname()[1], rtcp_minimum_interval=5,
    )
    leg = make_audio_leg(peer)
    reports = None
    descriptors = (leg.stream.rtp_socket, leg.stream.rtcp_socket)
    sources = []
    try:
        await leg.start()
        reports = leg.rtcp
        assert reports is not None and reports.minimum_interval == 5
        transport = leg.transport
        for index, (incoming, payload) in enumerate((
            (pcmu, b"\xff" * 160),
            (pcm_rx, struct.pack("<320h", *([1000] * 320))),
            (pcmu, b"\xff" * 160),
        )):
            await loop.sock_sendto(remote, struct.pack(
                "!BBHII", 0x80, incoming.payload_type, index + 1, index * 320, 44,
            ) + payload, ("127.0.0.1", leg.local_port))
            async with asyncio.timeout(1):
                while leg.counters["rtp_rx"] < index + 1:
                    await asyncio.sleep(.001)
            expected = pcm_tx if symmetric and incoming == pcm_rx else pcmu
            assert leg.encoder.fmt == expected
            if send_path == "pcm":
                assert leg.send_pcm(struct.pack("<160h", *([2000] * 160)), pcmu.audio_format) == 1
            else:
                encoded = struct.pack("<320h", *([2000] * 320)) if expected == pcm_tx else b"\x3f" * 160
                assert leg.send_payload(encoded, expected)
            raw, address = await asyncio.wait_for(loop.sock_recvfrom(remote, 4096), 1)
            audio = rtp.parse_packet(raw)
            assert address[1] == leg.local_port
            assert audio.payload_type == expected.payload_type
            assert len(audio.payload) == (640 if expected == pcm_tx else 160)
            assert leg.transport is transport
            sources.append(audio.ssrc)
            reports.send_report()
            # A retired source's legal compound BYE may precede the current SR.
            async with asyncio.timeout(1):
                while True:
                    raw, address = await loop.sock_recvfrom(control, 4096)
                    packets = compound_packets(raw)
                    if not any(kind == 203 for kind, _body in packets):
                        break
            assert address[1] == leg.local_port + 1
            assert packets[0][0] == 200 and any(kind == 202 for kind, _body in packets)
            source, _seconds, _fraction, timestamp, count, octets = struct.unpack_from("!IIIIII", packets[0][1])
            assert source == audio.ssrc, "RTCP must describe the source emitted on RTP after the codec change"
            assert count == (1 if symmetric else index + 1)
            assert octets == (len(audio.payload) if symmetric else 160 * (index + 1))
            assert (timestamp - audio.timestamp) % (1 << 32) < expected.rtp_clock_rate
        assert (len(set(sources)) == 3) is symmetric
    finally:
        await leg.close()
        for sock in sockets:
            sock.close()
        assert leg.closed and all(sock.fileno() == -1 for sock in descriptors)
        if reports is not None:
            assert reports.closed and reports.task is None and reports.transport is None
