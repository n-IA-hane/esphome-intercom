"""Independent UDP packets prove that one digit keeps its negotiated identity."""

import asyncio
import struct
from dataclasses import replace

import pytest

from .voip_phase1_support import sdp, sip_rtp_bridge
from .permanent_media_support import close_relay, make_relay


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["left", "right"])
@pytest.mark.parametrize("initial_clock,next_clock", [(8000, 48000), (48000, 8000)])
async def test_relay_freezes_mapping_and_source_until_terminal_repeats(side, initial_clock, next_clock):
    queue = asyncio.Queue()

    class Inbox(asyncio.DatagramProtocol):
        def datagram_received(self, raw, _address):
            version, payload, sequence, timestamp, ssrc = struct.unpack("!BBHII", raw[:12])
            digit, flags, duration = struct.unpack("!BBH", raw[12:])
            assert version == 0x80
            queue.put_nowait((payload & 127, sequence, timestamp, ssrc, digit, flags & 128, duration))

    loop = asyncio.get_running_loop()
    inbox, _ = await loop.create_datagram_endpoint(Inbox, local_addr=("127.0.0.1", 0))
    target = inbox.get_extra_info("sockname")
    pcm = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    peers = {name: sip_rtp_bridge.RtpPeer(*target, 96, pcm.audio_format,
        rtp_format=pcm, send_rtp_format=pcm, clock_rate=16000, ssrc=111, dtmf_ssrc=222,
        dtmf_payload_type=101, dtmf_clock_rate=initial_clock,
        send_dtmf_payload_type=101, send_dtmf_clock_rate=initial_clock,
        send_dtmf_events=frozenset({5})) for name in ("left", "right")}
    relay = make_relay(peers["left"], peers["right"])
    task = update_task = None
    try:
        await relay.start()
        peer = peers[side]
        leg = getattr(relay, f"{side}_media")
        event_source = leg._dtmf_source
        task = relay.schedule_dtmf(side, "5", duration_ms=40)
        packets = [await asyncio.wait_for(queue.get(), 1)]
        peer.send_dtmf_payload_type = 110
        peer.send_dtmf_clock_rate = next_clock
        peer.send_dtmf_events = frozenset({6})
        peer.dtmf_ssrc = 444
        async def accept_revision():
            async with sip_rtp_bridge.audio_reconfiguration_guard(leg):
                revision = leg.prepare_media_update(
                    sip_rtp_bridge.peer_audio_contract(peer, leg.contract))
                revision()
        update_task = asyncio.create_task(accept_revision())
        await asyncio.sleep(0)
        assert not update_task.done(), "An accepted revision must wait for the in-flight digit"
        await asyncio.wait_for(task, 1)
        await asyncio.wait_for(update_task, 1)
        async with asyncio.timeout(1):
            while sum(bool(packet[5]) for packet in packets) < 3:
                packets.append(await queue.get())
        assert {packet[0] for packet in packets} == {101}
        assert {packet[2] for packet in packets} == {packets[0][2]}
        assert {packet[3] for packet in packets} == {222}
        assert {packet[4] for packet in packets} == {5}
        assert [packet[6] for packet in packets if packet[5]] == [initial_clock * 40 // 1000] * 3
        assert all((after[1]-before[1]) % 65536 == 1 for before, after in zip(packets, packets[1:]))
        task = relay.schedule_dtmf(side, "6", duration_ms=40)
        next_packets = [await asyncio.wait_for(queue.get(), 1)]
        await asyncio.wait_for(task, 1)
        async with asyncio.timeout(1):
            while sum(bool(packet[5]) for packet in next_packets) < 3:
                next_packets.append(await queue.get())
        assert {packet[0] for packet in next_packets} == {110}
        # The same leg owns the event sender across the revision. A different
        # RTP clock starts a new SSRC only after the previous press has ended.
        assert leg._dtmf_source is event_source
        assert {packet[3] for packet in next_packets} == {event_source.ssrc}
        assert event_source.ssrc != 222
        assert [packet[6] for packet in next_packets if packet[5]] == [next_clock * 40 // 1000] * 3
    finally:
        for pending in (task, update_task):
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        await close_relay(relay)
        inbox.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("retirement", ["stop", "replacement"])
async def test_relay_retirement_interrupts_an_active_digit_without_late_packets(retirement):
    queue = asyncio.Queue()

    class Inbox(asyncio.DatagramProtocol):
        def datagram_received(self, raw, _address):
            queue.put_nowait(raw)

    loop = asyncio.get_running_loop()
    inbox, _ = await loop.create_datagram_endpoint(Inbox, local_addr=("127.0.0.1", 0))
    pcm = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    peer = sip_rtp_bridge.RtpPeer(*inbox.get_extra_info("sockname"), 96, pcm.audio_format,
        rtp_format=pcm, send_rtp_format=pcm, dtmf_payload_type=101, dtmf_clock_rate=8000)
    relay = make_relay(peer, replace(peer))
    await relay.start()
    task = relay.schedule_dtmf("left", "5", duration_ms=160)
    try:
        assert (await asyncio.wait_for(queue.get(), 1))[1] & 127 == 101
        if retirement == "stop":
            await relay.stop()
        else:
            replacement = relay.left_media.prepare_consumer(object(), on_packet=lambda *_: True)
            replacement.commit()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(queue.get(), .04)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await close_relay(relay)
        inbox.close()
