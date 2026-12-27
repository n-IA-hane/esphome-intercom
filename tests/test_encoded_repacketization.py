"""Encoded audio must retain its bytes, timeline and destination across cuts."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from math import gcd
import struct
from unittest.mock import Mock, patch

import pytest

from .voip_phase1_support import rtp, sdp, sip_rtp_bridge
from .permanent_media_support import close_relay, make_memory_relay
from custom_components.voip_stack.core import g711


PCMU = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20, max_frame_ms=20)
PCMA = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20, max_frame_ms=20)
L16 = sdp.RtpPcmFormat(96, "L16", 8000, 2, 20, max_frame_ms=20)
SOURCE = ("192.0.2.1", 40000)
SINK = ("192.0.2.2", 41000)


@asynccontextmanager
async def _bridge(source=PCMU, target=PCMU, *, sequence=100, timestamp=10000, events=False, alternatives=()):
    left = sip_rtp_bridge.RtpPeer(*SOURCE, source.payload_type, source.audio_format,
        rtp_format=source, send_rtp_format=source, dtmf_payload_type=101 if events else None,
        inbound_rtp_formats=(source, *alternatives))
    right = sip_rtp_bridge.RtpPeer(*SINK, target.payload_type, target.audio_format,
        rtp_format=target, send_rtp_format=target, sequence=sequence, timestamp=timestamp,
        ssrc=900, send_dtmf_payload_type=110 if events else None)
    relay = make_memory_relay(left, right)
    try:
        yield relay
        assert relay.left_media.stream.consumer_errors == 0
        assert relay.left_media.counters["decode_error"] == 0
        assert relay.right_media.counters["tx_error"] == 0
    finally:
        await close_relay(relay)


def _receive(relay, sequence, timestamp, payload, *, marker=False, ssrc=77, pt=None):
    if pt is None:
        pt = relay.left_media.receiver.selected_format.payload_type
    packet = rtp.RtpPacket(pt, sequence, timestamp, ssrc, payload, marker=marker)
    relay.left_media.stream.receive(rtp.build_packet(packet), SOURCE)


def _sent(relay):
    return [rtp.parse_packet(raw) for raw, _address in relay.right_transport.sent]


@pytest.mark.parametrize("source,target", [
    pytest.param(PCMU, PCMU, id="pcmu"),
    pytest.param(L16, replace(L16, payload_type=110), id="stereo-l16"),
])
async def test_copy_join_and_copy_again_across_both_rtp_wraps(source, target):
    # PCMU negative zero loses its sign on a decode/encode round trip.
    # Opposite stereo ramps also expose sample or channel misalignment.
    if source == PCMU:
        audio = bytes([0xC0]) * 160 + bytes(range(160)) + bytes([0xDA]) * 160
    else:
        audio = b"".join(struct.pack("!hh", i, -i) for i in range(480))
    stride = len(audio) // 480
    async with _bridge(source, target, sequence=65535, timestamp=2**32 - 160) as relay:
        with (
            patch.object(relay.left_decoder, "decode_packet", wraps=relay.left_decoder.decode_packet) as decode,
            patch.object(relay.right_encoder, "encode", wraps=relay.right_encoder.encode) as encode,
        ):
            _receive(relay, 65534, 2**32 - 240, audio[:160 * stride])
            _receive(relay, 65535, 2**32 - 80, audio[160 * stride:240 * stride], marker=True)
            assert len(_sent(relay)) == 1
            _receive(relay, 0, 0, audio[240 * stride:320 * stride])
            _receive(relay, 1, 80, audio[320 * stride:])

        sent = _sent(relay)
        assert [p.payload for p in sent] == [
            audio[i * stride:(i + 160) * stride] for i in (0, 160, 320)]
        assert [p.sequence for p in sent] == [65535, 0, 1]
        assert [p.timestamp for p in sent] == [2**32 - 160, 0, 160]
        assert [p.marker for p in sent] == [False, True, False]
        assert {(p.payload_type, p.ssrc) for p in sent} == {(target.payload_type, 900)}
        decode.assert_not_called()
        encode.assert_not_called()


async def test_reordered_halves_join_once_in_source_order():
    async with _bridge() as relay:
        chunks = [bytes([value]) * 80 for value in (0xC1, 0xC2, 0xC3, 0xC4)]
        for index in (0, 2, 1, 2, 3):
            _receive(relay, 10 + index, 2000 + index * 80, chunks[index])
        sent = _sent(relay)
        assert [p.payload for p in sent] == [chunks[0] + chunks[1], chunks[2] + chunks[3]]
        assert [p.timestamp for p in sent] == [10000, 10160]


@pytest.mark.parametrize("target", [PCMU, PCMA], ids=["encoded", "converted"])
async def test_reordered_split_keeps_all_halves_in_order(target):
    async with _bridge(target=replace(target, frame_ms=10, max_frame_ms=10)) as relay:
        audio = [bytes([v]) * 80 for v in range(0xC1, 0xC9)]
        for i in (0, 2, 1, 3):
            _receive(relay, i + 1, 160 * i, audio[2*i] + audio[2*i+1])
        # Releasing two packets together must neither overwrite the first
        # timer's data nor drain the entire queue in the receive callback.
        assert len(_sent(relay)) == 1
        async with asyncio.timeout(1):
            while len(_sent(relay)) < 8:
                await asyncio.sleep(.001)
        sent = _sent(relay)
        assert [p.sequence for p in sent] == list(range(100, 108))
        assert [p.timestamp for p in sent] == [10000 + 80*i for i in range(8)]
        if target == PCMU:
            assert [p.payload for p in sent] == audio
        else:
            assert [p.payload for p in sent] == [
                g711.s16le_to_alaw(g711.ulaw_to_s16le(x)) for x in audio]


@pytest.mark.parametrize("source,target,decode,encode", [
    (PCMA, PCMU, g711.alaw_to_s16le, g711.s16le_to_ulaw),
    (PCMU, PCMA, g711.ulaw_to_s16le, g711.s16le_to_alaw),
])
@pytest.mark.parametrize("channels", [1, 2])
async def test_g711_law_conversion_preserves_all_codes_and_native_recording(
    source, target, decode, encode, channels,
):
    source = replace(source, channels=channels, payload_type=105)
    target = replace(target, channels=channels, payload_type=110)
    audio = bytes(range(256)) * (5 * channels)
    size = 160 * channels
    async with _bridge(source, target, sequence=65534, timestamp=2**32-160) as relay:
        with (patch.object(relay.left_decoder, "decode_packet", wraps=relay.left_decoder.decode_packet) as dec,
              patch.object(relay.right_encoder, "encode", wraps=relay.right_encoder.encode) as enc):
            for i in (0, 2, 1, 3, 4, 5, 6, 7):
                _receive(relay, i, 160*i, audio[i*size:(i+1)*size], marker=i == 0)
            dec.assert_not_called()
            enc.assert_not_called()
            observed = []
            remove = relay.observe_audio(lambda side, pcm, fmt: observed.append((side, pcm, fmt)))
            try:
                _receive(relay, 8, 1280, audio[:size])
            finally:
                remove()
            dec.assert_called_once()
            enc.assert_not_called()
            assert observed == [("left", decode(audio[:size]), source.audio_format)]
        sent = _sent(relay)
        assert b"".join(p.payload for p in sent) == encode(decode(audio + audio[:size]))
        assert [p.sequence for p in sent] == [(65534+i) & 65535 for i in range(9)]
        assert [p.timestamp for p in sent] == [(160*i-160) & 0xFFFFFFFF for i in range(9)]
        assert [p.marker for p in sent] == [True] + [False] * 8
        assert all(p.payload_type == 110 and p.ssrc == 900 for p in sent)
        assert not relay.left_to_right_passthrough
        assert relay.audio_operations[0] == "codec_converted"


async def test_law_conversion_keeps_short_packets_in_pcm_and_respects_hold():
    async with _bridge(PCMA, PCMU) as relay:
        with (patch.object(relay.left_decoder, "decode_packet", wraps=relay.left_decoder.decode_packet) as dec,
              patch.object(relay.right_encoder, "encode", wraps=relay.right_encoder.encode) as enc):
            _receive(relay, 1, 0, bytes(range(160)))
            _receive(relay, 2, 160, bytes(range(80)))
            _receive(relay, 3, 240, bytes(range(80, 160)))
            _receive(relay, 4, 320, bytes(range(160)))
            assert dec.call_count == 2 and enc.call_count == 1
            expected = g711.s16le_to_ulaw(g711.alaw_to_s16le(bytes(range(160))))
            assert [p.payload for p in _sent(relay)] == [expected] * 3
            assert [p.timestamp for p in _sent(relay)] == [10000, 10160, 10320]
            relay.reconfigure_peer("right", replace(relay.right, connection_held=True))
            _receive(relay, 5, 480, b"\x55" * 160)
            assert len(_sent(relay)) == 3
            relay.reconfigure_peer("right", replace(relay.right, connection_held=False))
            _receive(relay, 6, 640, bytes(range(160)))
            assert [p.payload for p in _sent(relay)] == [expected] * 4
            assert _sent(relay)[-1].timestamp == 10640


@pytest.mark.parametrize("source_ms,target_ms", [(30, 20), (20, 30), (16, 20), (20, 16), (32, 10), (2.5, 6)])
@pytest.mark.parametrize("target", [PCMU, PCMA], ids=["encoded", "converted"])
async def test_continuous_packet_time_across_input_boundaries(source_ms, target_ms, target):
    # Control timer deadlines independently of CI scheduling and exercise
    # actual wire sizes that differ from the preferred 10 ms in the SDP.
    async with _bridge(replace(PCMU, frame_ms=10, max_frame_ms=40),
                       replace(target, frame_ms=target_ms, max_frame_ms=target_ms)) as relay:
        loop = asyncio.get_running_loop()
        now = 0
        events = []
        times = []
        transport = relay.right_transport
        send = transport.sendto

        def schedule(deadline, callback, *args):
            handle = Mock()
            events.append((deadline, callback, args, handle))
            return handle

        def advance(until):
            nonlocal now
            while events and events[0][0] <= until:
                now, callback, args, handle = events.pop(0)
                if not handle.cancel.called:
                    callback(*args)
            now = until

        def record(*args):
            times.append(now * 1000)
            send(*args)

        size = int(source_ms * 8)
        count = 2 * target_ms * 8 // gcd(size, target_ms * 8)
        with (patch.object(loop, "time", lambda: now),
              patch.object(loop, "call_at", schedule),
              patch.object(transport, "sendto", record)):
            for i in range(count):
                advance(i * source_ms / 1000)
                _receive(relay, i, i * size, bytes([0xC0 + i % 16]) * size)
            advance((count * source_ms + target_ms) / 1000)
        # Each output must wait for all its samples. The earliest uniform
        # start is the maximum of these per-packet availability constraints.
        packets = count * size // (target_ms * 8)
        start = max(((k + 1) * target_ms * 8 - 1) // size * source_ms - k * target_ms
                    for k in range(packets))
        assert times == pytest.approx([start + k * target_ms for k in range(packets)])
        assert [p.timestamp for p in _sent(relay)] == [
            10000 + k * target_ms * 8 for k in range(packets)]


def _shared_digit(relay, timestamp):
    # 40 ms on the shared 8 kHz clock, including three identical end reports.
    reports = [b"\x05\x0a\x00\x50"] + [b"\x05\x8a\x01\x40"] * 3
    for sequence, payload in enumerate(reports, start=3):
        _receive(relay, sequence, timestamp, payload, pt=101, marker=sequence == 3)
    return reports


@pytest.mark.parametrize("before,after", [
    pytest.param(PCMU, PCMU, id="encoded"),
    pytest.param(PCMA, PCMU, id="pcm-to-encoded"),
    pytest.param(PCMU, PCMA, id="encoded-to-pcm"),
])
async def test_shared_telephone_event_advances_audio_time_only_once_between_joins(before, after):
    async with _bridge(events=True, alternatives=(PCMA,)) as relay:
        _receive(relay, 1, 0, b"\xC0" * 80, pt=before.payload_type)
        _receive(relay, 2, 80, b"\xC1" * 80, pt=before.payload_type)
        reports = _shared_digit(relay, 160)
        _receive(relay, 7, 480, b"\xC2" * 80, pt=after.payload_type)
        _receive(relay, 8, 560, b"\xC3" * 80, pt=after.payload_type)
        _receive(relay, 9, 640, b"\xC4" * 160)

        sent = _sent(relay)
        assert [p.payload_type for p in sent] == [0, 110, 110, 110, 110, 0, 0]
        assert [p.payload for p in sent[1:5]] == reports
        assert {p.ssrc for p in sent} == {900}
        assert [p.sequence for p in sent] == list(range(100, 107))
        assert [p.timestamp for p in sent] == [10000, *([10160] * 4), 10480, 10640]


async def test_shared_event_start_is_preserved_when_preceding_audio_arrives_late():
    async with _bridge(events=True) as relay:
        _receive(relay, 1, 5000, b"\xC0" * 80)
        reports = _shared_digit(relay, 5160)
        _receive(relay, 2, 5080, b"\xC1" * 80)
        _receive(relay, 7, 5480, b"\xC2" * 80)
        _receive(relay, 8, 5560, b"\xC3" * 80)
        async with asyncio.timeout(1):
            while not any(p.payload.startswith(b"\xC2") for p in _sent(relay)):
                await asyncio.sleep(0.005)

        sent = _sent(relay)
        events = [p for p in sent if p.payload_type == 110]
        assert [p.payload for p in events] == reports
        # RFC 4733: the event timestamp names its onset on the audio timeline.
        # The first missing 10 ms must not move that onset back by 80 ticks.
        assert [p.timestamp for p in events] == [10160] * 4
        assert [p.marker for p in events] == [True, False, False, False]
        audio = sorted((p for p in sent if p.payload_type == 0), key=lambda p: p.timestamp)
        assert b"".join(p.payload for p in audio[:-1]) == b"\xC0" * 80 + b"\xC1" * 80
        assert audio[0].timestamp == 10000
        assert audio[-2].timestamp + len(audio[-2].payload) == 10160
        assert (audio[-1].timestamp, audio[-1].payload) == (10480, b"\xC2" * 80 + b"\xC3" * 80)


@pytest.mark.parametrize("next_seq,offset,marked", [
    pytest.param(2, 80, True, id="talkspurt"),
    pytest.param(2, 240, False, id="timestamp-gap"),
    pytest.param(3, 160, False, id="lost-packet"),
])
async def test_new_audio_never_fills_a_fragment_across_a_boundary(next_seq, offset, marked):
    async with _bridge() as relay:
        before, first, second = (bytes([value]) * 80 for value in (0xD1, 0xD2, 0xD3))
        _receive(relay, 1, 3000, before)
        _receive(relay, next_seq, 3000 + offset, first, marker=marked)
        _receive(relay, next_seq + 1, 3080 + offset, second)
        if next_seq == 3:
            # Allow the receive owner's bounded reorder wait to expire.
            async with asyncio.timeout(1):
                while not any(first in p.payload for p in _sent(relay)):
                    await asyncio.sleep(0.005)
        sent = _sent(relay)
        # A complete, shorter packet before the cut is also legal.
        if len(sent) == 2:
            assert (sent[0].payload, sent[0].timestamp) == (before, 10000)
        assert len(sent) in (1, 2)
        assert sent[-1].payload == first + second
        assert sent[-1].timestamp == 10000 + offset
        assert sent[-1].marker == marked


async def test_g723_preserves_speech_rates_and_sid_across_a_split_and_join():
    from custom_components.voip_stack.core import g723_codec

    source = sdp.RtpPcmFormat(4, "G723", 8000, 1, 90, max_frame_ms=90)
    target = replace(source, frame_ms=60, max_frame_ms=60)
    encoder = g723_codec.G723Encoder(30)
    speech = encoder.encode(b"\x00\x04" * 240) + encoder.encode(b"\x00\x08" * 240)
    slow_speech = b"\x01" + bytes(19)
    sid = b"\x02\x00\x00\x00"
    async with _bridge(source, target) as relay:
        with patch.object(g723_codec, "g723_frames", wraps=g723_codec.g723_frames) as parse:
            _receive(relay, 1, 5000, speech + slow_speech, marker=True)
            # A 90 ms source supplies the second 60 ms packet at t=90.
            # The first is therefore due at t=30, preserving a 60 ms gap.
            assert not _sent(relay)
            async with asyncio.timeout(1):
                while not _sent(relay):
                    await asyncio.sleep(.001)
            assert [p.payload for p in _sent(relay)] == [speech]
            _receive(relay, 2, 5720, sid)
            async with asyncio.timeout(1):
                while len(_sent(relay)) < 2:
                    await asyncio.sleep(.001)
        sent = _sent(relay)
        assert [p.payload for p in sent] == [speech, slow_speech + sid]
        assert [p.timestamp for p in sent] == [10000, 10480]
        assert [p.marker for p in sent] == [True, False]
        # Both ingress packets are parsed once, independently of the reframed outputs.
        parsed = [call.args[0] for call in parse.call_args_list]
        assert parsed.count(speech + slow_speech) == parsed.count(sid) == 1


def test_g723_framing_cannot_outlive_a_payload_or_its_receive_limit():
    fmt = sdp.RtpPcmFormat(4, "G723", 8000, 1, 30, max_frame_ms=60)
    sid = b"\x02\x00\x00\x00"
    packet = rtp.validated_audio_packet(rtp.RtpPacket(4, 1, 0, 77, sid * 2), fmt)
    assert packet.audio_duration_ms(fmt) == 60
    assert replace(packet, payload=sid).audio_duration_ms(fmt) == 30
    with pytest.raises(rtp.RtpError, match="duration"):
        rtp.validated_audio_packet(packet, replace(fmt, max_frame_ms=30))
    with pytest.raises(rtp.RtpError, match="Reserved"):
        replace(packet, payload=b"\x03")


@pytest.mark.parametrize("ssrc", [77, 88], ids=["restart", "new-source"])
async def test_admitted_source_reset_discards_old_fragment_and_rebases_input_time(ssrc):
    async with _bridge() as relay:
        _receive(relay, 1, 50000, b"\xC0" * 80)
        # Both a large sequence restart and an SSRC switch require probation.
        _receive(relay, 20000, 0, b"\xC1" * 80, ssrc=ssrc)
        _receive(relay, 20001, 80, b"\xC2" * 80, ssrc=ssrc)
        _receive(relay, 20002, 160, b"\xC3" * 80, ssrc=ssrc)
        _receive(relay, 20003, 240, b"\xC4" * 160, ssrc=ssrc)
        sent = _sent(relay)
        assert [p.payload for p in sent] == [b"\xC2" * 80 + b"\xC3" * 80, b"\xC4" * 160]
        assert [p.ssrc for p in sent] == [900, 900]
        assert [p.sequence for p in sent] == [100, 101]
        assert (sent[1].timestamp - sent[0].timestamp) & 0xFFFFFFFF == 160


@pytest.mark.parametrize("hold", [False, True], ids=["new-port", "hold-resume"])
async def test_destination_revision_cannot_replay_pending_audio(hold):
    async with _bridge() as relay:
        _receive(relay, 1, 0, b"\xC0" * 80)
        sequence, stamp = 2, 80
        if hold:
            relay.reconfigure_peer("right", replace(relay.right, connection_held=True))
            _receive(relay, sequence, stamp, b"\xC1" * 80)
            assert not _sent(relay)
            sequence, stamp = 3, 160
            relay.reconfigure_peer("right", replace(relay.right, connection_held=False))
            destination = SINK
        else:
            destination = (SINK[0], SINK[1] + 100)
            relay.reconfigure_peer("right", replace(relay.right, port=destination[1]))
        _receive(relay, sequence, stamp, b"\xC2" * 80)
        _receive(relay, sequence + 1, stamp + 80, b"\xC3" * 80)
        assert [addr for _raw, addr in relay.right_transport.sent] == [destination]
        assert [p.payload for p in _sent(relay)] == [b"\xC2" * 80 + b"\xC3" * 80]


async def test_stopping_former_relay_preserves_replacement_pcm_consumer():
    async with _bridge() as relay:
        _receive(relay, 1, 0, b"\xD0" * 80)
        observed = []
        replacement = relay.left_media.connect_pcm("mixer", lambda pcm, fmt: observed.append(pcm))
        await relay.stop()
        assert replacement.current
        _receive(relay, 2, 80, b"\xFF" * 160)
        assert observed == [bytes(320)]
        assert not _sent(relay)


@pytest.mark.parametrize("change", ["consumer", "port"])
async def test_new_recording_excludes_audio_queued_before_route_change(change):
    async with _bridge() as relay:
        # Packet 3 belongs to the old route but is still waiting for packet 2.
        _receive(relay, 1, 0, b"\xCE" * 80)
        _receive(relay, 3, 160, b"\xD5" * 160)
        assert not _sent(relay)
        observed = []
        fresh = asyncio.Event()

        def record(pcm, fmt):
            observed.append(pcm)
            if pcm == bytes(320):
                fresh.set()

        if change == "consumer":
            relay.left_media.connect_pcm("mixer", lambda pcm, fmt: None)
            await relay.stop()
            remove = relay.left_media.observe_pcm(record)
        else:
            relay.reconfigure_peer("right", replace(relay.right, port=SINK[1] + 100))
            remove = relay.observe_audio(lambda side, pcm, fmt: record(pcm, fmt))
        try:
            _receive(relay, 4, 320, b"\xFF" * 160)
            async with asyncio.timeout(1):
                await fresh.wait()
            assert observed == [bytes(320)]
        finally:
            remove()


async def test_pcm_observer_gets_each_input_once_while_output_stays_encoded():
    async with _bridge() as relay:
        observed = []
        remove = relay.observe_audio(lambda side, pcm, fmt: observed.append((side, pcm)))
        try:
            _receive(relay, 1, 0, b"\x7F" * 80)
            _receive(relay, 2, 80, b"\xCE" * 80)
            assert observed == [("left", bytes(160)), ("left", struct.pack("<h", 988) * 80)]
            assert [p.payload for p in _sent(relay)] == [b"\x7F" * 80 + b"\xCE" * 80]
        finally:
            remove()


@pytest.mark.parametrize("target", [PCMU, PCMA], ids=["encoded", "converted"])
@pytest.mark.parametrize("change", ["stop", "destination", "source", "hold"])
async def test_second_half_of_split_packet_does_not_cross_a_route_change(target, change):
    short = replace(target, frame_ms=10, max_frame_ms=10)
    async with _bridge(target=short) as relay:
        _receive(relay, 1, 0, bytes([0xC0]) * 160)
        assert len(_sent(relay)) == 1
        if change == "stop":
            await relay.stop()
        elif change == "destination":
            relay.reconfigure_peer("right", replace(relay.right, port=SINK[1] + 100))
        elif change == "source":
            relay.reconfigure_peer("left", replace(relay.left, port=SOURCE[1] + 100))
        else:
            relay.reconfigure_peer("right", replace(relay.right, connection_held=True))
        await asyncio.sleep(.035)
        assert len(_sent(relay)) == 1
        if change != "stop":
            assert not relay.right_media.queued_pcm_frames
