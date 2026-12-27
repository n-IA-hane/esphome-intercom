"""Application PCM keeps its native samples until the live encoder's next tick."""

import asyncio
from dataclasses import replace
import struct

import pytest

from custom_components.voip_stack.core import rtp, sdp
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.audio_pcm import PcmFrameConverter
from custom_components.voip_stack.core.media.audio_contract import LocalAudioContract
from custom_components.voip_stack.pbx.bridge import application_pcm
from .permanent_media_support import make_memory_audio_leg
from .test_negotiated_audio_consumers import media_owners as media_owners
from .test_pcm_connection_clock import ClockAsyncio


@pytest.mark.parametrize("rate,periods", [
    (48000, [10] * 60), (16000, [20] * 30), (16000, [30] * 20),
    (16000, [10, 30, 20] * 10),
])
@pytest.mark.parametrize("stall", [0, .129, "late"])
async def test_prompt_paces_one_rtp_packet_per_live_output_tick(media_owners, monkeypatch, rate, periods, stall):
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    wire = sdp.RtpPcmFormat(96, "L16", rate, 1, periods[0])
    contract = LocalAudioContract("prompt", "127.0.0.2", 40000, wire, wire)
    leg = media_owners.own(make_memory_audio_leg(contract))
    media = bind_local_call_media(media_owners.hass, invite=contract, port=leg, reservation=None,
        session_id=contract.call_id, leg_id=contract.call_id, on_complete=None)
    source = AudioFormat(16000, frame_ms=20)
    media._attachment = leg.connect_pcm(media, media._receive_pcm, pcm_format=source)
    content = struct.pack("<9600h", *range(1, 9601))

    async def prompt():
        yield content[:719]
        yield content[719:]

    times, packets = [], []

    if stall == "late":
        stall = periods[5] / 1000 - .0015

    class Clock:
        now = 0.0

        def time(self):
            return self.now

        async def sleep(self, delay):
            self.now += delay + .001 + (stall if len(packets) == 6 else 0)
            if len(packets) >= len(periods):
                pytest.fail("The last packet did not finish the prompt")
            period = periods[len(packets)]
            if period != leg.output_format.frame_ms:
                leg.prepare_media_update(replace(contract, send_format=replace(wire, frame_ms=period))).commit()
            await asyncio.sleep(0)

    clock = Clock()

    def send(raw, _address):
        times.append(clock.now)
        packets.append(rtp.parse_packet(raw))
        if len(packets) >= len(periods):
            media.closed.set()

    monkeypatch.setattr(leg.transport, "sendto", send)
    await media.play_pcm_stream(prompt())
    try:
        with monkeypatch.context() as timer:
            timer.setattr(application_pcm, "asyncio", ClockAsyncio(clock))
            await asyncio.wait_for(media._send_loop(), 2)
        assert [len(p.payload) for p in packets] == [rate * ms // 500 for ms in periods]
        for i, (before, after) in enumerate(zip(packets, packets[1:])):
            assert after.sequence == rtp.next_sequence(before.sequence)
            assert after.timestamp == rtp.next_timestamp(before.timestamp, len(before.payload) // 2)
            gap = times[i + 1] - times[i]
            if stall and i == 5:
                assert gap == pytest.approx(periods[i] / 1000 + stall)
            else:
                assert abs(gap - periods[i] / 1000) <= .00101
        assert times[-1] - times[0] == pytest.approx((sum(periods) - periods[-1]) / 1000 + stall, abs=.0021)
        converted = PcmFrameConverter(source, AudioFormat(rate, frame_ms=20))
        output = b"".join(converted.convert(content, variable_input=True))
        expected = struct.pack(f"!{len(output)//2}h", *struct.unpack(f"<{len(output)//2}h", output))
        assert b"".join(p.payload for p in packets) == expected
        await asyncio.wait_for(media.tx_queue.join(), 1)
    finally:
        await media.stop()
