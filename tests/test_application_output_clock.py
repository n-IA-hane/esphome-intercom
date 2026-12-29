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
    (48000, [10] * 90), (16000, [20] * 45), (16000, [30] * 30),
    (16000, [10, 30, 20] * 15),
])
@pytest.mark.parametrize("stall", [0, .059, .088, .129, .143, .235, .700, "late"])
async def test_prompt_paces_one_rtp_packet_per_live_output_tick(media_owners, monkeypatch, rate, periods, stall):
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media
    wire = sdp.RtpPcmFormat(96, "L16", rate, 1, periods[0])
    contract = LocalAudioContract("prompt", "127.0.0.2", 40000, wire, wire)
    leg = media_owners.own(make_memory_audio_leg(contract))
    media = bind_local_call_media(media_owners.hass, invite=contract, port=leg, reservation=None,
        session_id=contract.call_id, leg_id=contract.call_id, on_complete=None)
    source = AudioFormat(16000, frame_ms=20)
    media._attachment = leg.connect_pcm(media, media._receive_pcm, pcm_format=source)
    content = struct.pack("<14400h", *range(1, 14401))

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
        # Recover a short scheduling delay only within a continuous media revision.
        recover = stall and stall != .700 and len(set(periods)) == 1
        for i, (before, after) in enumerate(zip(packets, packets[1:])):
            assert after.sequence == rtp.next_sequence(before.sequence)
            assert after.timestamp == rtp.next_timestamp(before.timestamp, len(before.payload) // 2)
            gap = times[i + 1] - times[i]
            if stall and i == 5:
                assert gap == pytest.approx(periods[i] / 1000 + stall)
            elif recover and i > 5:
                assert periods[i] / 2000 <= gap <= periods[i] / 1000 + .00101
            else:
                assert abs(gap - periods[i] / 1000) <= .00101
        elapsed = (sum(periods) - periods[-1]) / 1000
        assert times[-1] - times[0] == pytest.approx(elapsed + (0 if recover else stall), abs=.0021)
        converted = PcmFrameConverter(source, AudioFormat(rate, frame_ms=20))
        output = b"".join(converted.convert(content, variable_input=True))
        expected = struct.pack(f"!{len(output)//2}h", *struct.unpack(f"<{len(output)//2}h", output))
        assert b"".join(p.payload for p in packets) == expected
        await asyncio.wait_for(media.tx_queue.join(), 1)
    finally:
        await media.stop()


@pytest.mark.parametrize("change", ["discard", "finish", "pause", "redirect", "format", "detach"])
async def test_late_prompt_does_not_accelerate_a_successor(media_owners, monkeypatch, change):
    from custom_components.voip_stack.ha.media.media_connections import bind_local_call_media

    wire = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    contract = LocalAudioContract("prompt", "127.0.0.2", 40000, wire, wire)
    leg = media_owners.own(make_memory_audio_leg(contract))
    media = bind_local_call_media(media_owners.hass, invite=contract, port=leg, reservation=None,
        session_id=contract.call_id, leg_id=contract.call_id, on_complete=None)
    media._attachment = leg.connect_pcm(media, media._receive_pcm, pcm_format=wire.audio_format)
    times, packets, addresses = [], [], []

    async def prompt(value, frames):
        yield struct.pack("<h", value) * 320 * frames

    class Clock:
        now = 1.0
        changed = False

        def time(self):
            return self.now

        async def sleep(self, delay):
            self.now += delay
            if len(packets) == 4:
                self.now += .143
            if len(packets) == 5 and not self.changed:
                self.changed = True
                if change in {"discard", "pause"}:
                    media.discard_output()
                if change in {"discard", "finish"}:
                    await media.play_pcm_stream(prompt(2, 8))
                elif change == "redirect":
                    leg.prepare_media_update(replace(contract, remote_rtp_port=41000)).commit()
                elif change == "format":
                    leg.prepare_media_update(replace(contract, send_format=replace(wire, frame_ms=10))).commit()
                elif change == "detach":
                    leg.connect_pcm(object(), lambda *_: None, pcm_format=wire.audio_format)
            if change == "pause" and len(packets) == 8:
                await media.play_pcm_stream(prompt(2, 8))
            await asyncio.sleep(0)

    clock = Clock()

    def send(raw, address):
        times.append(clock.now)
        packets.append(rtp.parse_packet(raw))
        addresses.append(address)
        if len(packets) == 12:
            media.closed.set()

    monkeypatch.setattr(leg.transport, "sendto", send)
    await media.play_pcm_stream(prompt(1, 5 if change == "finish" else 15))
    try:
        with monkeypatch.context() as timer:
            timer.setattr(application_pcm, "asyncio", ClockAsyncio(clock))
            await asyncio.wait_for(media._send_loop(), 2)
        assert times[4] - times[3] == pytest.approx(.163)
        if change == "detach":
            assert len(packets) == 5 and not media._attachment.current
            return
        assert times[5] - times[4] == pytest.approx(.020)
        period = .010 if change == "format" else .020
        assert [b - a for a, b in zip(times[5:], times[6:])] == pytest.approx([period] * 6)
        if change == "redirect":
            assert all(address == ("127.0.0.2", 41000) for address in addresses[5:])
        for index, packet in enumerate(packets[5:], 5):
            expected = 1 if change in {"format", "redirect"} else 2
            if change == "pause" and index < 8:
                expected = 0
            assert packet.payload == struct.pack("!h", expected) * (160 if period == .010 else 320)
            previous = packets[index - 1]
            assert packet.sequence == rtp.next_sequence(previous.sequence)
            assert packet.timestamp == rtp.next_timestamp(previous.timestamp, len(previous.payload) // 2)
    finally:
        await media.stop()
