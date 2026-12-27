"""Verify packet timing on the encoded datagrams leaving a permanent RTP relay."""

import asyncio
from dataclasses import replace

import pytest

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.g723_codec import G723Encoder, g723_frames
from custom_components.voip_stack.core.sdp_types import RtpPcmFormat
from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer

from .permanent_media_support import close_relay, make_memory_relay


async def _forward(source, target, packets, output_ticks):
    left = RtpPeer("127.0.0.2", 40000, source.payload_type, source.audio_format,
                   rtp_format=source, send_rtp_format=source)
    right = RtpPeer("127.0.0.3", 41000, target.payload_type, target.audio_format,
                    rtp_format=target, send_rtp_format=target, sequence=100, timestamp=10000)
    relay = make_memory_relay(left, right)
    try:
        elapsed = 0
        for sequence, (payload, ticks) in enumerate(packets, start=1):
            packet = rtp.RtpPacket(source.payload_type, sequence, 4000 + elapsed, 55, payload)
            relay.left_media.stream.receive(rtp.build_packet(packet), (left.host, left.port))
            elapsed += ticks
            expected = elapsed // output_ticks
            if ticks > output_ticks and ticks % output_ticks:
                # A 90 ms source feeding 60 ms packets needs a 30 ms phase
                # offset. Sending at time zero would force a 90 ms gap.
                assert not relay.right_transport.sent
            if packets[0][1] > output_ticks:
                async with asyncio.timeout(1):
                    while len(relay.right_transport.sent) < expected:
                        await asyncio.sleep(.001)
            assert len(relay.right_transport.sent) == expected
            if ticks != output_ticks:
                assert relay.audio_operations[0] == "repacketized"
            elif elapsed % output_ticks == 0:
                assert relay.audio_operations[0] == "forwarded"
            assert relay.left_media.receiver.selected_format == source
            assert relay.right_media.encoder.fmt == target

        assert relay.left_media.stream.consumer_errors == 0
        assert relay.left_media.counters["decode_error"] == 0
        assert relay.dropped == 0
        sent = [rtp.parse_packet(raw) for raw, _ in relay.right_transport.sent]
        for index, packet in enumerate(sent):
            assert packet.payload_type == target.payload_type
            assert packet.sequence == 100 + index
            assert packet.timestamp == 10000 + index * output_ticks
        return [packet.payload for packet in sent]
    finally:
        await close_relay(relay)


G723_RX = RtpPcmFormat(4, "G723", 8000, 1, 60)
G723_TX = replace(G723_RX, max_frame_ms=60)


@pytest.mark.parametrize("durations", [(30, 30, 30, 30), (90, 30), (30, 60, 30, 60)],
                         ids=["single-frames", "over-destination-limit", "variable"])
async def test_g723_speech_frames_are_paired_for_a_60_ms_destination(durations):
    encoder = G723Encoder(30)
    packets = []
    for index, ms in enumerate(durations):
        pcm = bytes([index, 4]) * 240
        payload = b"".join(encoder.encode(pcm) for _ in range(ms // 30))
        assert len(payload) == 24 * (ms // 30)
        packets.append((payload, ms * 8))
    sent = await _forward(G723_RX, G723_TX, packets, 480)
    assert b"".join(sent) == b"".join(payload for payload, _ in packets)
    for payload in sent:
        assert [len(frame) for frame in g723_frames(payload)] == [24, 24]


async def test_g723_two_frames_pass_through_byte_exact_even_with_a_short_sid_frame():
    encoder = G723Encoder(30)
    speech = encoder.encode(b"\x00\x04" * 240)
    sid = b"\x02\x00\x00\x00"
    payloads = [speech + speech, speech + sid]
    sent = await _forward(G723_RX, G723_TX, [(payload, 480) for payload in payloads], 480)
    assert sent == payloads


@pytest.mark.parametrize("pt,codec", [(8, "PCMA"), (0, "PCMU")])
@pytest.mark.parametrize("sizes", [(80, 80, 80, 80), (160, 80, 160, 80, 160)],
                         ids=["short", "variable"])
async def test_g711_short_packets_preserve_sample_order_across_20_ms_boundaries(pt, codec, sizes):
    fmt = RtpPcmFormat(pt, codec, 8000, 1, 20, max_frame_ms=20)
    # At 8 kHz each G.711 octet is one RTP tick. A full-size packet can
    # arrive while an earlier half-packet is still waiting for its second half.
    packets = [(bytes([0xC0 + index]) * size, size) for index, size in enumerate(sizes)]
    sent = await _forward(fmt, fmt, packets, 160)
    samples = b"".join(payload for payload, _ in packets)
    assert sent == [samples[start:start + 160] for start in range(0, len(samples), 160)]
