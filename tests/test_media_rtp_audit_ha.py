"""Actual UDP witnesses for shared sequences and retained media continuity."""

from custom_components.voip_stack.drivers.sip.media_stream import MediaStream

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
import socket
import struct
from unittest.mock import patch

import pytest

from custom_components.voip_stack.core import rtp, sdp, video_rtcp
from custom_components.voip_stack.core.audio_pcm import PcmFrameConverter as PcmFrameConverter
from custom_components.voip_stack.core.rtp_payload import RtpPayloadEncoder
from custom_components.voip_stack.core.sip_stun import is_stun_message
from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver as RtpAudioReceiver
from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer, SipRtpRelay, audio_reconfiguration_guard as audio_reconfiguration_guard
from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay, VideoRtpPeer

from .permanent_media_support import make_relay, close_relay

pytestmark = [pytest.mark.ha, pytest.mark.usefixtures("socket_enabled")]


def udp_socket():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    return sock


@asynccontextmanager
async def audio_path(fmt, *, events=False):
    left, right = udp_socket(), udp_socket()
    peers = [RtpPeer("127.0.0.1", sock.getsockname()[1], fmt.payload_type,
        fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt, inbound_rtp_formats=(fmt,), outbound_rtp_formats=(fmt,),
        dtmf_payload_type=101 if events else None, dtmf_clock_rate=8000,
        send_dtmf_payload_type=110 if events else None) for sock in (left, right)]
    observed = []
    relay = make_relay(peers[0], peers[1],
        on_dtmf=lambda side, digit, transport: observed.append((side, digit, transport)))
    try:
        await relay.start()
        yield relay, left, right, observed
    finally:
        await close_relay(relay)
        left.close()
        right.close()


async def exchange(source, packet, port, receiver):
    loop = asyncio.get_running_loop()
    await loop.sock_sendto(source, packet, ("127.0.0.1", port))
    return rtp.parse_packet(await receive_datagram(receiver))


async def receive_datagram(sock):
    async with asyncio.timeout(2):
        while True:
            data = await asyncio.get_running_loop().sock_recv(sock, 4096)
            if not is_stun_message(data):
                return data


async def test_rx_counts_each_admitted_packet_while_resampling_accumulates_a_frame():
    source = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10)
    destination = sdp.RtpPcmFormat(97, "L16", 16000, 1, 20)
    payload = struct.pack("!480h", *([1200] * 480))
    async with audio_path(source) as (relay, left, right, _observed):
        relay.reconfigure_peer("right", replace(relay.right, payload_type=97,
            audio_format=destination.audio_format, rtp_format=destination,
            send_rtp_format=destination, inbound_rtp_formats=(destination,),
            outbound_rtp_formats=(destination,)))
        loop = asyncio.get_running_loop()
        packets = [rtp.build_packet(rtp.RtpPacket(96, number + 1, number * 480,
            0x1234, payload)) for number in range(2)]
        await loop.sock_sendto(left, packets[0], ("127.0.0.1", relay.left_port))
        async with asyncio.timeout(1):
            while relay.left_media.receiver.receive_state.highest != 1:
                await asyncio.sleep(0)
        assert relay.left_rx_packets == 1
        assert relay.left_rx_bytes == len(packets[0])
        assert relay.right_tx_packets == 0
        forwarded = await exchange(left, packets[1], relay.left_port, right)
        assert forwarded.payload_type == 97 and len(forwarded.payload) == 640
        assert relay.left_rx_packets == 2 and relay.right_tx_packets == 1
        assert relay.left_rx_bytes == sum(map(len, packets))
        assert relay.dropped == 0


@pytest.mark.parametrize("rate", [16000, 48000])
async def test_first_different_clock_dtmf_after_four_thousand_audio_packets(rate):
    fmt = sdp.RtpPcmFormat(96, "L16", rate, 1, 10, max_frame_ms=20)
    payload = struct.pack(f"!{rate // 100}h", *([1250] * (rate // 100)))
    ssrc = 0x12345678
    async with audio_path(fmt, events=True) as (relay, left, right, observed):
        def event(seq, ts, digit, flags=10, duration=80):
            return rtp.build_packet(rtp.RtpPacket(
                101, seq, ts, ssrc, bytes((digit, flags)) + duration.to_bytes(2, "big"), True))
        await exchange(left, event(1, 8000, 1, flags=138), relay.left_port, right)
        for sequence in range(2, 4002):
            packet = rtp.build_packet(rtp.RtpPacket(96, sequence,
                (sequence - 2) * (rate // 100), ssrc, payload))
            forwarded = await exchange(left, packet, relay.left_port, right)
            assert forwarded.payload == payload
        await exchange(left, event(4002, 400000, 2), relay.left_port, right)
        assert [row[1] for row in observed] == ["1", "2"]
        assert relay.left_media.receiver.receive_state.highest == 4002
        decoder = relay.left_media.dtmf_decoder
        assert decoder.decode_report(event(4002, 400000, 2)) is None
        ended = decoder.decode_report(event(4003, 400000, 2, flags=138, duration=160))
        assert ended is not None and ended.end and not ended.first
        assert decoder.decode_report(event(4004, 400000, 2, flags=10, duration=80)) is None


async def test_retired_pcm_debt_drains_then_udp_payload_relay_is_bit_exact():
    fmt = sdp.RtpPcmFormat(96, "L16", 48000, 1, 10, max_frame_ms=20)
    old = list(range(240))
    fresh = list(range(240, 480))
    async with audio_path(fmt) as (relay, left, right, _observed):
        # Prime the actual peer source, then retain a half quantum on this
        # same leg. No route changes and no codec or socket ownership move.
        await exchange(right, rtp.build_packet(rtp.RtpPacket(96, 9, 9520, 0xAABB,
            struct.pack("!480h", *([500] * 480)))), relay.right_port, left)
        target = relay.left_media
        target.sender.sequence, target.sender.timestamp, target.sender.ssrc = 501, 123456, 0xBEEF
        assert target.send_pcm(struct.pack("<240h", *old), fmt.audio_format) == 0
        assert target.has_pending_pcm and target.pending_native_pcm_bytes == 480
        first = rtp.build_packet(rtp.RtpPacket(96, 10, 10000, 0xAABB,
            struct.pack("!240h", *fresh)))
        forwarded = await exchange(right, first, relay.right_port, left)
        assert forwarded.payload == struct.pack("!480h", *(old + fresh))
        assert (forwarded.sequence, forwarded.timestamp, forwarded.ssrc) == (501, 123456, 0xBEEF)
        assert not relay.left_media.has_pending_pcm
        raw = struct.pack("!480h", *([4321] * 480))
        packet = rtp.build_packet(rtp.RtpPacket(96, 11, 10240, 0xAABB, raw))
        with patch.object(relay.right_decoder, "decode_rtp", wraps=relay.right_decoder.decode_rtp) as decode:
            second = await exchange(right, packet, relay.right_port, left)
            assert decode.call_count == 0
        assert second.payload == raw and relay.right_to_left_passthrough
        assert (second.sequence, second.timestamp, second.ssrc) == (502, 123936, 0xBEEF)


@pytest.mark.parametrize("encoding,pt,rate,channels", [("L16", 96, 16000, 1), ("OPUS", 111, 48000, 2)])
async def test_adopted_compatible_encoded_payload_is_not_decoded_again(encoding, pt, rate, channels):
    fmt = sdp.RtpPcmFormat(pt, encoding, rate, channels, 20, max_frame_ms=20)
    async with audio_path(fmt) as (relay, left, right, _observed):
        owner = relay.left_media
        sender = owner.sender
        sender.sequence, sender.timestamp, sender.ssrc = 31, 48000, 0xABCD
        retained_encoder, retained_receiver = owner.encoder, owner.receiver
        # Switching the consumer preserves both native codec objects.
        browser = owner.connect_pcm("browser", lambda *_: None)
        resumed = SipRtpRelay(left_media=owner, right_media=relay.right_media)
        remote = RtpPayloadEncoder(fmt)
        try:
            await resumed.start()
            await relay.stop()
            assert not browser.current
            assert owner.receiver is retained_receiver and owner.encoder is retained_encoder
            relay = resumed
            pcm = struct.pack(f"<{fmt.audio_format.nominal_frame_bytes // 2}h",
                              *([2400] * (fmt.audio_format.nominal_frame_bytes // 2)))
            payload = remote.encode(pcm)
            packet = rtp.build_packet(rtp.RtpPacket(pt, 5, 80000, 0x7788, payload))
            with patch.object(relay.right_decoder, "decode_rtp", wraps=relay.right_decoder.decode_rtp) as decode:
                received = await exchange(right, packet, relay.right_port, left)
                assert decode.call_count == 0
            assert received.payload == payload and relay.right_to_left_passthrough
            assert received.ssrc == 0xABCD and received.sequence == 31
        finally:
            await resumed.stop()
            remote.close()


async def test_pure_video_udp_has_no_startup_feedback_and_forwards_receiver_pli():
    peers = [udp_socket() for _ in range(4)]
    bound = [udp_socket() for _ in range(4)]
    formats = [sdp.RtpVideoFormat(pt, encoding="H264", packetization_mode=1,
        rtcp_feedback=("nack pli", "ccm fir")) for pt in (96, 97)]
    relay = SipVideoRtpRelay(left=VideoRtpPeer("127.0.0.1", peers[0].getsockname()[1],
        peers[1].getsockname()[1], formats[0]), right=VideoRtpPeer("127.0.0.1",
        peers[2].getsockname()[1], peers[3].getsockname()[1], formats[1]),
        left_stream=MediaStream(bound[0].getsockname()[1], rtp_socket=bound[0], rtcp_socket=bound[1]), right_stream=MediaStream(bound[2].getsockname()[1], rtp_socket=bound[2], rtcp_socket=bound[3]),
           )
    right_rtcp_port = bound[3].getsockname()[1]
    try:
        await relay.start()
        for sequence in range(1, 4):
            packet = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 9000,
                0x102030, b"\x65\x88\x84", True))
            forwarded = await exchange(peers[0], packet, relay.left_port, peers[2])
            assert forwarded.sequence == sequence and forwarded.ssrc == 0x102030
        for sock in (peers[1], peers[3]):
            while True:
                try:
                    data = sock.recv(4096)
                except BlockingIOError:
                    break
                assert is_stun_message(data)
        loop = asyncio.get_running_loop()
        pli = video_rtcp.build_pli(0x9988, 0x102030)
        await loop.sock_sendto(peers[3], pli, ("127.0.0.1", right_rtcp_port))
        assert await receive_datagram(peers[1]) == pli
        assert not relay._keyframe_requests
        assert relay.rtcp_forwarded == 1
    finally:
        await relay.stop()
        await asyncio.gather(relay.left_stream.close(), relay.right_stream.close())
        for sock in peers:
            sock.close()
