"""The existing connection clock forwards real frames and respects handoff."""
import asyncio
import struct
from types import SimpleNamespace

import pytest

from .permanent_media_support import make_memory_audio_leg
from .support.module_loader import load_voip_stack_module
from .test_frame_audio_port import document
from .voip_phase1_support import rtp, sdp

connection = load_voip_stack_module('pbx.bridge.pcm_connection')
formats = load_voip_stack_module('core.audio_format')
frames = load_voip_stack_module('drivers.ws.frame_audio_port')
runtime = load_voip_stack_module('pbx.runtime.registry')
relay = load_voip_stack_module('drivers.sip.sip_rtp_bridge')


async def test_unpaced_documents_forward_real_complete_quanta_without_padding():
    ten = formats.AudioFormat(16000, 's16le', 1, 10)
    twenty = formats.AudioFormat(16000, 's16le', 1, 20)
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert('unpaced-frame-pair', state='in_call')
    left = frames.FrameAudioPort(input_format=ten, output_format=ten)
    right = frames.FrameAudioPort(input_format=twenty, output_format=twenty)
    left_document, right_document = document(left), document(right)
    pair = connection.PcmDuplexConnection(session, left, right)
    try:
        await pair.prepare()
        pair.commit()
        await asyncio.sleep(.035)
        assert pair.connected and not pair._clock_task.done()
        assert left_document.frames.empty() and right_document.frames.empty()
        first = struct.pack('<h', 1234) * ten.nominal_frame_samples
        second = struct.pack('<h', -2345) * ten.nominal_frame_samples
        assert left_document.send(first)
        assert right_document.frames.empty()
        assert left_document.send(second)
        assert await asyncio.wait_for(right_document.receive(), .1) == first + second
        reverse = struct.pack('<h', 3456) * twenty.nominal_frame_samples
        assert right_document.send(reverse)
        assert await asyncio.wait_for(left_document.receive(), .1) == reverse[:len(first)]
        assert await asyncio.wait_for(left_document.receive(), .1) == reverse[len(first):]
        await asyncio.sleep(.035)
        assert left_document.frames.empty() and right_document.frames.empty()
        assert left.dropped_frames == right.dropped_frames == 0
        assert pair.snapshot()['left']['tx_packets'] == 2
        assert pair.snapshot()['right']['tx_packets'] == 1
    finally:
        await pair.stop()
        await asyncio.gather(left.close(), right.close())
        await registry.shutdown()
        assert pair._clock_task.done()
        assert not pair.connected and not session.tasks and not session.cleanup_tasks
        assert left.attachment is right.attachment is None
        assert left_document.released.is_set() and right_document.released.is_set()


async def test_nonprogressing_unpaced_transport_breaks_the_finite_batch():
    attempted = asyncio.Event()

    class BlockedFrame(frames.FrameAudioPort):
        attempts = 0

        def send_queued_pcm(self):
            self.attempts += 1
            attempted.set()
            return 0

    fmt = formats.AudioFormat(16000, 's16le', 1, 20)
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert('blocked-frame-boundary', state='in_call')
    left = frames.FrameAudioPort(input_format=fmt, output_format=fmt)
    right = BlockedFrame(input_format=fmt, output_format=fmt)
    lease = document(left)
    pair = connection.PcmDuplexConnection(session, left, right)
    try:
        await pair.prepare()
        pair.commit()
        assert lease.send(struct.pack('<h', 777) * fmt.nominal_frame_samples)
        await asyncio.wait_for(attempted.wait(), .1)
        assert right.queued_pcm_frames == 1 and right.attempts == 1
    finally:
        await pair.stop()
        await asyncio.gather(left.close(), right.close())
        await registry.shutdown()
        assert not session.tasks and not session.cleanup_tasks


async def test_handoff_during_unpaced_yield_stops_old_output_and_next_paced_port():
    fmt = sdp.RtpPcmFormat(8, 'PCMA', 8000, 1, 20, max_frame_ms=1000)
    output_format = formats.AudioFormat(48000, 's16le', 1, 20)
    contract = relay.peer_audio_contract(relay.RtpPeer('127.0.0.1', 42004, 8,
        fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt), call_id='handoff-peer')
    source = make_memory_audio_leg(contract)
    target = frames.FrameAudioPort(input_format=output_format, output_format=output_format)
    lease = document(target)
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert('handoff-at-drain-yield', state='in_call')
    pair = connection.PcmDuplexConnection(session, target, source)
    moved = asyncio.Event()
    successor = None
    worker = None
    try:
        await pair.prepare()

        async def change_owner_after_first_frame():
            nonlocal successor
            await lease.receive()
            successor = target.prepare_consumer('successor', on_pcm=lambda *_args: None).commit()
            moved.set()

        worker = asyncio.create_task(change_owner_after_first_frame())
        await asyncio.sleep(0)
        pair.commit()
        # Ten valid complete frames are already available to the first tick.
        source._deferred_pcm([SimpleNamespace(pcm=struct.pack('<h', 1200) * 1600,
            format=fmt.audio_format)])
        await asyncio.wait_for(moved.wait(), .1)
        await asyncio.sleep(.025)
        assert not pair.connected
        assert successor is target.attachment and successor.current
        assert target.tx_packets == 1 and target.queued_pcm_frames == 9
        assert lease.frames.empty()
        # The second port must not send its paced RTP silence after the yield
        # transferred either attachment to a different connection owner.
        assert source.transport.sent == []
        await pair.stop()
        assert successor.current and target.document is lease and lease.current
    finally:
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await pair.stop()
        await asyncio.gather(source.close(), target.close())
        await registry.shutdown()
        assert pair._clock_task.done()
        assert not session.tasks and not session.cleanup_tasks


pcm_module = load_voip_stack_module('core.audio_pcm')
payload = load_voip_stack_module('core.rtp_payload')


@pytest.mark.parametrize('packet_ms', [1000, 300, 160, 40, 32])
async def test_admitted_variable_rtp_packet_keeps_all_complete_document_frames(packet_ms):
    fmt = sdp.RtpPcmFormat(8, 'PCMA', 8000, 1, 20, max_frame_ms=1000)
    output_format = formats.AudioFormat(48000, 's16le', 1, 20)
    contract = relay.peer_audio_contract(relay.RtpPeer('127.0.0.1', 42004, 8,
        fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt), call_id='g711-maxptime1000')
    source = make_memory_audio_leg(contract)
    target = frames.FrameAudioPort(input_format=output_format, output_format=output_format)
    lease = document(target)
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert('complete-rtp-burst', state='in_call')
    pair = connection.PcmDuplexConnection(session, target, source)
    encoded = b'\x9c' * (8 * packet_ms)
    decoded = payload.RtpPayloadDecoder(fmt).decode(encoded)
    expected = pcm_module.PcmFrameConverter(fmt.audio_format, output_format).convert(
        decoded, variable_input=True)
    assert len(expected) == packet_ms // 20
    output, complete = [], asyncio.Event()
    collector = None
    try:
        await pair.prepare()

        async def receive():
            while len(output) < len(expected):
                output.append(await lease.receive())
            complete.set()

        collector = asyncio.create_task(receive())
        # A normal WS writer is already waiting before the RTP packet arrives.
        await asyncio.sleep(0)
        pair.commit()
        # The independent sender can legally exceed our outbound 1400-byte
        # packetizer preference. RX advertises and validates maxptime1000 and
        # the 12KiB audio envelope, so retain the real received payload here.
        raw = rtp.build_packet(rtp.RtpPacket(8, 1, 123456, 0x12345678, b'')) + encoded
        source.receive_rtp(raw, ('127.0.0.1', 42004))
        synchronous = {'document_queue': lease.frames.qsize(),
            'port_queue': target.queued_pcm_frames, 'dropped': target.dropped_frames,
            'consumer_has_run': bool(output)}
        timed_out = False
        try:
            await asyncio.wait_for(complete.wait(), packet_ms / 1000 + .2)
        except TimeoutError:
            timed_out = True
        report = {'packet_ms': packet_ms,
            'encoding': 'PCMA', 'advertised_maxptime': fmt.max_frame_ms,
            'payload_bytes': len(encoded), 'accepted_rtp': source.counters['rtp_rx'],
            'decoder_errors': source.counters.get('decode_error', 0),
            'expected_complete_frames': len(expected), 'received_frames': len(output),
            'document_maxsize': lease.frames.maxsize, 'after_sync_callback': synchronous,
            'dropped': target.dropped_frames, 'timed_out': timed_out,
            'all_frames_equal': output == expected}
        assert report['accepted_rtp'] == 1 and report['decoder_errors'] == 0
        assert report['dropped'] == 0, report
        assert not timed_out and output == expected, report
    finally:
        if collector is not None:
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
        await pair.stop()
        await asyncio.gather(source.close(), target.close())
        await registry.shutdown()
        assert pair._clock_task.done()
        assert not pair.connected and not registry.sessions
        assert not session.tasks and not session.cleanup_tasks
        assert source.closed and target.closed
        assert source.attachment is None and target.attachment is None
        assert lease.released.is_set()


@pytest.mark.parametrize("rate", [8000, 16000, 44100, 48000])
async def test_sip_queue_counts_exact_samples_through_fragmented_and_mixed_rates(rate):
    from fractions import Fraction

    fmt = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    contract = relay.peer_audio_contract(relay.RtpPeer("127.0.0.1", 42004, 8,
        fmt.audio_format, rtp_format=fmt, send_rtp_format=fmt), call_id="pcm-clock")
    leg = make_memory_audio_leg(contract)
    source = formats.AudioFormat(rate, frame_ms=10)
    try:
        # Keep a sample short of a full quantum at the native clock, then
        # complete it and add a second quantum on the destination clock.
        samples = rate // 50
        assert leg.queue_pcm(bytes((samples - 1) * 2), source) == 0
        assert leg.tx_native_duration == Fraction(samples - 1, rate)
        assert leg.send_queued_pcm() == 0
        assert leg.queue_pcm(bytes(2), source) == 1
        assert leg.queue_pcm(bytes(320), fmt.audio_format) == 2
        assert leg.tx_native_duration == Fraction(1, 25)
        assert leg.send_queued_pcm() == 1
        assert leg.queued_pcm_frames == 1
        # The downsampler can emit a complete packet before consuming the
        # last source sample. That sample stays on its original clock.
        tail = Fraction(1, rate) if rate > 8000 else 0
        assert leg.tx_native_duration == Fraction(1, 50) + tail
        assert leg.send_queued_pcm() == 1
        assert leg.queued_pcm_frames == 0 and not leg.has_pending_pcm
        assert leg.tx_native_duration == 0
        assert len(leg.stream.rtp_transport.sent) == 2
    finally:
        await leg.close()
