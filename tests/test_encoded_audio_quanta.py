"""Preserve encoded RTP samples and respect the destination's frame restrictions."""

import asyncio
from dataclasses import replace
from unittest.mock import patch

import pytest

from .voip_phase1_support import codec_capabilities, rtp, sdp, sip_rtp_bridge
from .permanent_media_support import close_relay, make_memory_relay


def _relay(source, target):
    left = sip_rtp_bridge.RtpPeer("192.0.2.1", 40000, source.payload_type, source.audio_format,
                                 rtp_format=source, send_rtp_format=source)
    right = sip_rtp_bridge.RtpPeer("192.0.2.2", 41000, target.payload_type, target.audio_format,
                                  rtp_format=target, send_rtp_format=target, sequence=100, timestamp=9000)
    return make_memory_relay(left, right)


@pytest.mark.parametrize("input_ms,output_ms", [(10, 20), (20, 10)], ids=["join", "split"])
@pytest.mark.parametrize("encoding,clock,channels,octets_per_10ms", [
    # G.722 advances 80 RTP ticks per 160 decoded samples.
    ("G722", 8000, 1, 80),
    # 80 codewords of 2, 3, 4 or 5 bits end on whole octets.
    ("G726-16", 8000, 1, 20),
    ("G726-24", 8000, 1, 30),
    ("G726-32", 8000, 1, 40),
    ("G726-40", 8000, 1, 50),
    ("L24", 8000, 2, 480),
    ("PCM", 16000, 1, 320),
])
async def test_fixed_width_audio_preserves_octets_and_clock(
    encoding, clock, channels, octets_per_10ms, input_ms, output_ms,
):
    if encoding.startswith("G726-") and not codec_capabilities.codec_available(encoding):
        pytest.skip("The optional SpanDSP encoder is required to initialize the RTP legs")

    source = sdp.RtpPcmFormat(9 if encoding == "G722" else 96, encoding, clock, channels,
                              input_ms, max_frame_ms=input_ms)
    target = replace(source, payload_type=110, frame_ms=output_ms, max_frame_ms=output_ms)

    # A nonuniform ramp exposes byte swaps in little-endian PCM and stereo L24.
    audio = bytes(i % 251 for i in range(4 * octets_per_10ms))
    input_size = input_ms * octets_per_10ms // 10
    output_size = output_ms * octets_per_10ms // 10
    relay = _relay(source, target)
    try:
        with (
            patch.object(relay.left_decoder, "decode_packet", wraps=relay.left_decoder.decode_packet) as decode,
            patch.object(relay.right_encoder, "encode", wraps=relay.right_encoder.encode) as encode,
        ):
            for index, start in enumerate(range(0, len(audio), input_size)):
                packet = rtp.RtpPacket(source.payload_type, 10 + index,
                                       4000 + index * input_ms * clock // 1000, 77,
                                       audio[start:start + input_size])
                relay.left_media.stream.receive(rtp.build_packet(packet), (relay.left.host, relay.left.port))
                expected = (start + input_size) // output_size
                if input_ms > output_ms:
                    assert len(relay.right_transport.sent) == expected - 1
                    async with asyncio.timeout(1):
                        while len(relay.right_transport.sent) < expected:
                            await asyncio.sleep(.001)
                assert len(relay.right_transport.sent) == expected

        decode.assert_not_called()
        encode.assert_not_called()
        assert relay.left_media.stream.consumer_errors == 0
        assert relay.left_media.counters["decode_error"] == 0
        assert relay.right_media.counters["tx_error"] == 0
        for index, (raw, address) in enumerate(relay.right_transport.sent):
            packet = rtp.parse_packet(raw)
            assert address == (relay.right.host, relay.right.port)
            assert packet.payload_type == target.payload_type
            assert packet.sequence == 100 + index
            assert packet.timestamp == 9000 + index * output_ms * clock // 1000
            assert packet.payload == audio[index * output_size:(index + 1) * output_size]
    finally:
        await close_relay(relay)


@pytest.mark.parametrize("fmtp,frame", [
    pytest.param(" BITRATE = 6.3 ; ANNEXA = No ", b"\x02" + bytes(3), id="sid-with-spaces"),
    pytest.param("bitrate=6.3;bitrate=bad", b"\x01" + bytes(19), id="invalid-trailing-parameter"),
    pytest.param("annexa=no", b"\x02" + bytes(3), id="sid"),
    pytest.param("bitrate=6.3", b"\x01" + bytes(19), id="speech-5.3"),
])
@pytest.mark.parametrize("output_ms", [30, 60], ids=["single", "join"])
async def test_g723_incompatible_frame_is_reencoded_for_the_receiver(fmtp, frame, output_ms):
    # Matching SDP parameters cannot prove compliance with the outbound
    # restriction. The receiver accepts both speech rates and SID frames.
    source = sdp.RtpPcmFormat(4, "G723", 8000, 1, 30, max_frame_ms=30, fmtp=fmtp)
    target = replace(source, frame_ms=output_ms, max_frame_ms=output_ms)
    relay = _relay(source, target)
    try:
        with (
            patch.object(relay.left_decoder, "decode_packet", wraps=relay.left_decoder.decode_packet) as decode,
            patch.object(relay.right_encoder, "encode", wraps=relay.right_encoder.encode) as encode,
        ):
            for index in range(output_ms // 30):
                packet = rtp.RtpPacket(4, 10 + index, 4000 + index * 240, 77, frame)
                relay.left_media.stream.receive(rtp.build_packet(packet), (relay.left.host, relay.left.port))

        assert decode.call_count == output_ms // 30
        encode.assert_called_once()
        [(raw, _)] = relay.right_transport.sent
        sent = rtp.parse_packet(raw)
        assert (sent.payload_type, sent.timestamp) == (4, 9000)
        # RFC 3551 4.5.3 identifies 6.3 kbit/s speech by tag 00 and 24 octets.
        assert len(sent.payload) == 24 * (output_ms // 30)
        assert all(tag & 3 == 0 for tag in sent.payload[::24])
    finally:
        await close_relay(relay)
