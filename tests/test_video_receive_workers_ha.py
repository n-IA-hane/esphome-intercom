"""Run the extracted receive processors through their production interfaces."""

import asyncio
from dataclasses import fields, replace
import struct
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.core import rtp, sdp, video_rtcp
from custom_components.voip_stack.core.video_rtp import JpegDepacketizer, RtpSenderState, VideoAccessUnit
from custom_components.voip_stack.drivers.ws.video_receive import VideoReceiveHooks, VideoReceiveWorkers
from custom_components.voip_stack.ha.diagnostics.video_receive_diagnostics import VideoDiagnosticHooks, VideoReceiveDiagnostics
from custom_components.voip_stack.drivers.ws.video_receive_generation import VideoGenerationHooks, VideoGenerationUpdates
from custom_components.voip_stack.drivers.ws.video_receive_state import VideoReceiveRoute, VideoReceiveState, video_receive_counters
from custom_components.voip_stack.drivers.ws.video_rtcp_worker import VideoRtcpHooks, VideoRtcpWorkers
from custom_components.voip_stack.drivers.ws.video_ws_io import _ByteBudgetQueue, _RtpVideoProtocol
from custom_components.voip_stack.ha.web import video_ws_view as view

pytestmark = pytest.mark.ha


class WebSocketBoundary:
    def __init__(self):
        self.messages = []

    async def send_json(self, payload):
        self.messages.append(payload)


class DatagramBoundary:
    def __init__(self):
        self.packets = []
        self.failures = 0

    def sendto(self, packet, address):
        if self.failures:
            self.failures -= 1
            raise OSError("independent datagram send failure")
        self.packets.append((packet, address))


def queue():
    return _ByteBudgetQueue(maxsize=10, max_bytes=4096,
        item_size=lambda item: len(item.data) if isinstance(item, VideoAccessUnit) else len(item[0]))


@pytest.fixture
async def processing():
    session = view._VideoMediaSession(call_id="worker-call", local_rtp_port=41000,
        remote_rtp_host="192.0.2.1", remote_rtp_port=40000,
        remote_rtcp_host="198.51.100.2", remote_rtcp_port=45000, remote_rtcp_mux=False,
        signaling_host="192.0.2.1", video_format=sdp.RtpVideoFormat(payload_type=103, encoding="VP8"), local_direction="sendrecv")
    from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
    session.media_stream = MediaStream(session.local_rtp_port)
    session.media_attachment = session.media_stream.prepare_consumer(session, lambda *_args: None).commit()
    source = RtpSenderState.create(clock_rate=90000, now=asyncio.get_running_loop().time())
    state = VideoReceiveState(VideoReceiveRoute.from_session(session), session.browser_receive_format,
        view._make_video_depacketizer(session.call_id, session.browser_receive_format, None, ()),
        0, view._video_pipeline_signature(session), video_receive_counters(0))
    return SimpleNamespace(session=session, source=source, state=state, queue=queue(),
        media_queue=queue(), access_units=queue(), closed=asyncio.Event(), ws=WebSocketBoundary(),
        send_lock=asyncio.Lock(), rtp_lock=asyncio.Lock(), updated=asyncio.Event(), stored=Mock())


def generation(lab):
    return VideoGenerationUpdates(lab.session, lab.state, None, (), lab.queue, lab.media_queue,
        lab.access_units, lab.ws, lab.send_lock, lab.rtp_lock, lab.source.clock, lab.closed,
        lab.updated, lab.stored, VideoGenerationHooks(view._video_pipeline_signature,
            view._video_negotiation_payload, view._make_video_depacketizer))


def accepted_video(session, **changes):
    values = dict(video_format=session.send_video_format, send_video_format=session.send_video_format,
        recv_video_format=session.recv_video_format, remote_video_rtp_host=session.remote_rtp_host,
        remote_video_rtp_port=session.remote_rtp_port, remote_video_rtcp_host=session.remote_rtcp_host,
        remote_video_rtcp_port=session.remote_rtcp_port, remote_video_rtcp_mux=session.remote_rtcp_mux,
        remote_video_payload_types=session.remote_video_payload_types,
        remote_video_connection_held=session.remote_connection_held, source_host=session.signaling_host)
    values.update(changes)
    return SimpleNamespace(**values)


async def test_refresh_rechecks_generation_after_waiting_for_rtp_writer(processing):
    lab = processing
    updates = generation(lab)
    await lab.rtp_lock.acquire()
    lab.session.media_generation = 1
    lab.session.remote_rtp_port = 42000
    applying = asyncio.create_task(updates.refresh(1))
    try:
        await until(updates.media_reset_lock.locked)
        lab.session.media_generation = 2
        lab.session.remote_rtp_port = 43000
        lab.rtp_lock.release()
        assert await applying
        assert lab.state.applied_media_generation == lab.session.media_generation == 2
        assert lab.state.route.rtp_destination() == ("192.0.2.1", 43000)
    finally:
        if lab.rtp_lock.locked():
            lab.rtp_lock.release()
        if not applying.done():
            applying.cancel()
        await asyncio.gather(applying, return_exceptions=True)


async def test_prepared_decoder_and_route_commit_in_the_same_worker_generation(processing):
    lab = processing
    updates = lab.session.generation_updates = generation(lab)
    jpeg = sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", max_framerate=7)
    candidate = accepted_video(lab.session, video_format=jpeg, send_video_format=jpeg,
        recv_video_format=jpeg, remote_video_rtp_port=43000, remote_video_rtcp_port=44000)
    before = lab.session.video_format, lab.state.depacketizer, lab.state.applied_media_generation
    await lab.rtp_lock.acquire()
    preparing = asyncio.create_task(updates.prepare(candidate, local_direction="recvonly"))
    try:
        await until(updates.media_reset_lock.locked)
        assert (lab.session.video_format, lab.state.depacketizer, lab.state.applied_media_generation) == before
        lab.rtp_lock.release()
        prepared = await preparing
        assert (lab.session.video_format, lab.state.depacketizer, lab.state.applied_media_generation) == before
        prepared.validate()
        prepared.commit()
        assert lab.session.video_format is jpeg and lab.session.local_direction == "recvonly"
        assert lab.state.applied_media_generation == lab.session.media_generation == 1
        assert lab.state.route.rtp_destination() == ("192.0.2.1", 43000)
        assert lab.state.route.remote_rtcp_port == 44000
        assert isinstance(lab.state.depacketizer, JpegDepacketizer)
        assert not lab.rtp_lock.locked() and not updates.media_reset_lock.locked()
        await prepared.finalize()
    finally:
        if lab.rtp_lock.locked():
            lab.rtp_lock.release()
        if not preparing.done():
            preparing.cancel()
        await asyncio.gather(preparing, return_exceptions=True)


async def test_prepared_worker_rejects_replaced_consumer_without_closing_its_leg(processing):
    lab = processing
    updates = lab.session.generation_updates = generation(lab)
    prepared = await updates.prepare(accepted_video(lab.session), local_direction="recvonly")
    replacement = lab.session.media_stream.prepare_consumer(object(), lambda *_args: None).commit()
    try:
        with pytest.raises(RuntimeError, match="generation changed"):
            prepared.commit()
        assert replacement.current and not lab.session.media_stream.closed
        assert lab.session.media_generation == lab.state.applied_media_generation == 0
    finally:
        await prepared.rollback()
    assert not lab.rtp_lock.locked() and not updates.media_reset_lock.locked()


async def test_failed_candidate_decoder_keeps_previous_worker_usable(processing):
    lab = processing
    updates = lab.session.generation_updates = generation(lab)
    lab.session.transcoding_enabled = True
    started = asyncio.Event()
    async def unavailable(_candidate):
        started.set()
        await asyncio.sleep(0)
        raise RuntimeError("injected decoder preparation failure")
    updates.hooks = replace(updates.hooks, prepare_pipeline=unavailable)
    incompatible = sdp.RtpVideoFormat(payload_type=96, encoding="H263")
    previous = lab.session.video_format, lab.state.depacketizer
    with pytest.raises(RuntimeError, match="decoder preparation"):
        await updates.prepare(accepted_video(lab.session, recv_video_format=incompatible),
            local_direction="sendrecv")
    assert started.is_set()
    assert (lab.session.video_format, lab.state.depacketizer) == previous
    assert lab.session.media_generation == lab.state.applied_media_generation == 0
    assert lab.session.media_attachment.current
    assert not lab.rtp_lock.locked() and not updates.media_reset_lock.locked()


def feedback(lab):
    worker = VideoRtcpWorkers(lab.session, lab.state, lab.source.ssrc, lab.source.clock,
        lab.ws, lab.send_lock, lab.closed, queue(), lab.stored,
        VideoRtcpHooks(video_rtcp.build_pli, video_rtcp.build_fir,
            video_rtcp.build_receiver_compound, video_rtcp.build_sender_compound, video_rtcp.parse_compound),
        asyncio.get_running_loop(), .001, 1.0, 2)
    worker.transport = DatagramBoundary()
    return worker


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(.001)


async def test_generation_resets_processing_and_announces_pipeline_restart_once(processing):
    lab = processing
    updates = generation(lab)
    lab.state.route.latched_source = ("192.0.2.1", 49999)
    lab.state.route.latched_ssrc = 55
    lab.state.route.latched_rtcp_source = ("198.51.100.2", 49998)
    lab.state.extended_sequence.observe(65535)
    lab.state.highest_sequence = 65535
    lab.state.needs_key_frame = False
    lab.state.last_keyframe_feedback = 123.0
    old_depacketizer = lab.state.depacketizer
    for reorder in (lab.state.reorder, lab.state.input_reorder):
        reorder.push(1, b"old", 0)
        reorder.push(3, b"old", 0)
        assert reorder.next_deadline is not None
    for target in (lab.queue, lab.media_queue):
        target.put_nowait((b"old", ("192.0.2.1", 40000)))
    lab.access_units.put_nowait(VideoAccessUnit(b"old", 0, True, "VP8"))
    lab.session.remote_rtp_port = 42000
    lab.session.media_generation = 1
    clock = lab.source.clock
    clock.map_browser(100, clock.origin_time)
    clock_identity = (clock.origin_time, clock.origin_timestamp, clock.clock_rate)
    sequence, ssrc = lab.source.sequence, lab.source.ssrc
    assert await updates.refresh(1)
    assert lab.state.applied_media_generation == 1
    assert lab.state.route.rtp_destination() == ("192.0.2.1", 42000)
    assert lab.state.route.latched_source is lab.state.route.latched_ssrc is None
    assert lab.state.route.latched_rtcp_source is None
    assert lab.state.route.remote_rtcp_host == "198.51.100.2"
    assert lab.state.route.remote_rtcp_port == 45000
    assert lab.state.depacketizer is not old_depacketizer
    assert lab.state.reorder.next_deadline is lab.state.input_reorder.next_deadline is None
    assert lab.state.highest_sequence == 0 and lab.state.needs_key_frame
    assert lab.state.extended_sequence.observe(1) == 1
    assert lab.state.last_keyframe_feedback == 0.0
    assert all(target.empty() for target in (lab.queue, lab.media_queue, lab.access_units))
    assert (lab.source.sequence, lab.source.ssrc) == (sequence, ssrc)
    assert (clock.origin_time, clock.origin_timestamp, clock.clock_rate) == clock_identity
    assert clock.map_browser(10, clock.origin_time + 1) == clock.current(clock.origin_time + 1)
    # Reobserving the same generation must retain newly accepted media and the
    # browser timestamp epoch, rather than resetting processing twice.
    current_frame = VideoAccessUnit(b"current", 1, True, "VP8")
    lab.access_units.put_nowait(current_frame)
    current_depacketizer = lab.state.depacketizer
    assert await updates.refresh(1)
    assert lab.access_units.get_nowait() is current_frame
    assert lab.state.depacketizer is current_depacketizer
    assert clock.map_browser(20, clock.origin_time + 2) == (
        clock.current(clock.origin_time + 1) + 10
    ) & 0xFFFFFFFF
    lab.session.local_video_format = sdp.RtpVideoFormat(payload_type=96, encoding="H263")
    lab.session.media_generation = 2
    assert not await updates.refresh(2)
    assert not await updates.refresh(2)
    assert len(lab.ws.messages) == 1
    assert lab.ws.messages[0]["restart_required"] is True
    assert lab.ws.messages[0]["restart_reason"] == "video_pipeline_changed"
    assert lab.state.counters["video_pipeline_restarts"] == 1


@pytest.mark.parametrize("limit", ["items", "bytes"])
@pytest.mark.parametrize("incoming_key_frame", [False, True], ids=["delta", "key-frame"])
async def test_h264_backpressure_discards_stale_frames_and_recovers_on_key_frame(
    processing, limit, incoming_key_frame,
):
    lab = processing
    lab.session.video_format = sdp.RtpVideoFormat(payload_type=103, encoding="H264")
    lab.state.browser_format = lab.session.browser_receive_format
    lab.state.depacketizer = view._make_video_depacketizer(
        lab.session.call_id, lab.state.browser_format, None, (),
    )
    lab.state.needs_key_frame = False
    access_units = _ByteBudgetQueue(maxsize=2 if limit == "items" else 10,
        max_bytes=4096 if limit == "items" else 12, item_size=lambda item: len(item.data))
    for timestamp in (1, 2):
        access_units.put_nowait(VideoAccessUnit(b"stale!", timestamp, False, "H264"))
    requests = []
    receiver = VideoReceiveWorkers(lab.session, lab.state, lab.queue, lab.media_queue,
        access_units, lab.closed, None, None, generation(lab).refresh, requests.append,
        lab.stored, VideoReceiveHooks(view.decode_browser_video_packet,
            view._video_loss_requires_key_frame, view._sync_video_reorder_counters), 1024, 2)

    def receive(sequence, key_frame):
        receiver.consume_ordered(rtp.RtpPacket(payload_type=103, sequence=sequence,
            timestamp=sequence * 3000, ssrc=55, marker=True,
            payload=b"\x65\xaa" if key_frame else b"\x41\xbb"), float(sequence))

    receive(1, incoming_key_frame)
    assert lab.state.counters["video_access_unit_queue_drops"] == (2 if incoming_key_frame else 3)
    assert lab.state.needs_key_frame is not incoming_key_frame
    assert access_units.qsize() == int(incoming_key_frame)
    assert requests == ([] if incoming_key_frame else [1.0])
    receive(2, False)
    assert lab.state.counters["video_drop_wait_keyframe"] == int(not incoming_key_frame)
    assert access_units.qsize() == (2 if incoming_key_frame else 0)
    receive(3, True)
    recovered = access_units.get_nowait()
    assert recovered.key_frame and recovered.timestamp == 9000
    assert recovered.data == b"\x00\x00\x00\x01\x65\xaa"
    assert access_units.empty() and not lab.state.needs_key_frame


async def test_browser_key_frame_control_uses_the_existing_feedback_callback(processing):
    from aiohttp import WSMsgType

    lab = processing
    request_key_frame = Mock()

    class BrowserControls:
        def __aiter__(self):
            return self.messages()

        async def messages(self):
            for message in ('{"type":"unrelated"}', '{"type":"request_key_frame"}'):
                yield SimpleNamespace(type=WSMsgType.TEXT, data=message)

    sender = view.BrowserVideoSender(lab.source, DatagramBoundary(), lab.rtp_lock,
        lab.state.route.rtp_destination, SimpleNamespace(time=lambda: 123.0))
    await sender.run(BrowserControls(), lab.session, closed=lab.closed,
        call_ended=asyncio.Event(), counters=lab.state.counters,
        refresh_media_state=generation(lab).refresh, request_key_frame=request_key_frame,
        store_counters=lab.stored, jpeg_normalizer=None)
    request_key_frame.assert_called_once_with(123.0)
    assert lab.state.counters["video_browser_keyframe_requests"] == 1


@pytest.mark.parametrize("transcoding", [False, True])
async def test_receive_timeout_publishes_loss_without_requiring_a_later_packet(processing, transcoding):
    lab = processing
    if transcoding:
        lab.session.local_video_format = sdp.RtpVideoFormat(payload_type=96, encoding="H263")
        lab.session.transcoding_enabled = True
    decoded, forwarded, requests = [], [], []
    def decode(_decoder, packet, *_args):
        decoded.append(packet.sequence)
        return VideoAccessUnit(bytes([packet.sequence]), packet.timestamp, True, "VP8")
    receiver = VideoReceiveWorkers(lab.session, lab.state, lab.queue, lab.media_queue,
        lab.access_units, lab.closed, None, SimpleNamespace(send_rtp=forwarded.append),
        generation(lab).refresh, requests.append, lab.stored,
        VideoReceiveHooks(decode, view._video_loss_requires_key_frame, view._sync_video_reorder_counters),
        1024, 2)
    # This test isolates reorder timing; the existing socket-gap test supplies
    # independent FFmpeg decoding for the complete codec path.
    target = lab.queue if transcoding else lab.media_queue
    payload_type = lab.session.recv_video_format.payload_type
    for sequence in (1, 3):
        packet = rtp.build_packet(rtp.RtpPacket(payload_type=payload_type, sequence=sequence,
            timestamp=sequence * 3000, ssrc=55, payload=b"negotiated payload"))
        target.put_nowait((packet, ("192.0.2.1", 49999)))
    task = asyncio.create_task(receiver.rtp_to_transcoder() if transcoding else receiver.rtp_to_access_units())
    try:
        await until(lambda: lab.state.counters["video_lost_packets"] == 1)
        assert lab.state.highest_sequence == 3
        assert lab.state.route.rtp_destination() == ("192.0.2.1", 49999)
        assert lab.state.route.remote_rtcp_host == "198.51.100.2"
        assert lab.state.route.remote_rtcp_port == 45000
        assert requests
        if transcoding:
            assert len(forwarded) == 2
        else:
            assert decoded == [1, 3]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_rtcp_send_only_report_survives_send_failure_and_uses_current_clock(processing):
    lab = processing
    worker = feedback(lab)
    worker.outbound_clock = SimpleNamespace(current=lambda _now: 0x12345678)
    worker.transport.failures = 1
    lab.state.counters.update(video_rtp_tx_packets=2, video_rtp_tx_payload_bytes=100)
    task = asyncio.create_task(worker.rtcp_reports())
    try:
        await until(lambda: bool(worker.transport.packets))
        raw, address = worker.transport.packets[0]
        report = video_rtcp.parse_compound(raw)[0]
        assert report.packet_type == 200 and report.fmt == 0
        assert struct.unpack_from("!I", report.payload, 0)[0] == worker.ssrc
        assert struct.unpack_from("!I", report.payload, 12)[0] == 0x12345678
        assert address == ("198.51.100.2", 45000)
        assert lab.state.route.latched_ssrc is None
        assert lab.state.counters["video_rtcp_send_errors"] == 1
        assert lab.state.counters["video_rtcp_tx_packets"] >= 1
        assert not task.done() and not lab.closed.is_set()
        lab.stored.assert_called()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_rtcp_feedback_latches_separate_host_only_after_valid_target(processing):
    lab = processing
    worker = feedback(lab)
    worker.rtcp_queue.put_nowait((video_rtcp.build_pli(12, worker.ssrc ^ 1), ("198.51.100.2", 46000)))
    worker.rtcp_queue.put_nowait((video_rtcp.build_pli(12, worker.ssrc), ("198.51.100.2", 47000)))
    task = asyncio.create_task(worker.rtcp_to_browser_feedback())
    try:
        await until(lambda: bool(lab.ws.messages))
        assert lab.ws.messages == [{"type": "force_key_frame", "feedback": "pli"}]
        assert lab.state.route.latched_rtcp_source == ("198.51.100.2", 47000)
        assert lab.state.route.rtp_destination() == ("192.0.2.1", 40000)
        assert lab.state.counters["video_rtcp_drop_error"] == 1
        assert lab.state.counters["video_rtcp_rx_packets"] == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_final_counter_projection_drains_rtcp_drops_without_call_events(processing):
    lab = processing
    store = {"call_id": lab.session.call_id}
    publish = Mock()
    protocols = [_RtpVideoProtocol(queue(), source_allowed=lambda _host: True, min_datagram_bytes=4) for _ in range(2)]
    protocols[1]._record_drop("queue")
    diagnostics = VideoReceiveDiagnostics(object(), "desk", lab.session, lab.state,
        *protocols, None, asyncio.get_running_loop(),
        VideoDiagnosticHooks(lambda *_args: store, lambda *_args: False, Mock(), publish,
            view._sync_video_protocol_drop_counters))
    diagnostics.store_counters(force=True)
    assert store["video_rtcp_drop_queue"] == 1
    assert store["video_rtp_dropped_packets"] == 0
    publish.assert_called_once_with(endpoint_id="desk")
    assert "event_type" not in store and "state" not in store
    assert not any(field.name in {"tasks", "transport", "session", "generation", "token"} for field in fields(lab.state))


async def test_nonfatal_keepalive_failure_is_counted_and_keeps_the_shared_source(processing):
    from custom_components.voip_stack.drivers.ws.video_rtp_keepalive import run_symmetric_video_keepalive

    lab = processing
    transport = DatagramBoundary()
    transport.failures = 2
    sender = SimpleNamespace(sequence=lab.source.sequence, last_regular_rtp_tx_at=0, source=lab.source, transport=transport)
    observations = []
    def store():
        observations.append(lab.state.counters["video_keepalive_task_errors"])
        if len(observations) == 2:
            lab.closed.set()
    await run_symmetric_video_keepalive(lab.session, closed=lab.closed,
        keepalive_updated=lab.updated, counters=lab.state.counters, sender=sender,
        rtp_send_lock=lab.rtp_lock, rtp_source=lab.source, transport=transport,
        destination=lab.state.route.rtp_destination, store_counters=store,
        probe_interval=.001, probe_attempts=2, refresh_interval=.01)
    assert observations == [1, 2]
    assert sender.sequence == lab.source.sequence
    assert lab.source.keepalives == 2
    assert lab.state.counters["video_symmetric_rtp_keepalives"] == 0


async def test_same_generation_source_change_uses_probation_and_rearms_recovery(processing):
    lab = processing
    decoded, requests = [], []

    def decode(_decoder, packet, *_args):
        decoded.append((packet.ssrc, packet.sequence))
        return VideoAccessUnit(b"frame", packet.timestamp, True, "VP8")

    receiver = VideoReceiveWorkers(lab.session, lab.state, lab.queue, lab.media_queue,
        lab.access_units, lab.closed, None, None, generation(lab).refresh,
        lambda _now: requests.append(lab.state.route.latched_ssrc), lab.stored,
        VideoReceiveHooks(decode, view._video_loss_requires_key_frame, view._sync_video_reorder_counters),
        1024, 2)
    payload_type = lab.state.browser_format.payload_type
    for ssrc, sequence, host, pt in ((99, 0, "192.0.2.99", payload_type),
        (99, 0, "192.0.2.1", 120), (55, 1, "192.0.2.1", payload_type),
        (55, 1, "192.0.2.1", payload_type), (77, 10, "192.0.2.1", payload_type),
        (77, 11, "192.0.2.1", payload_type), (55, 2, "192.0.2.1", payload_type)):
        raw = rtp.build_packet(rtp.RtpPacket(pt, sequence, sequence * 3000, ssrc, b"payload"))
        lab.media_queue.put_nowait((raw, (host, 49999)))
    task = asyncio.create_task(receiver.rtp_to_access_units())
    try:
        await until(lambda: lab.media_queue.empty() and len(decoded) == 2)
        assert decoded == [(55, 1), (77, 11)]
        assert lab.state.route.latched_ssrc == 77
        assert requests[-1] == 77
        assert lab.state.counters["video_drop_payload_type"] == 1
        assert lab.state.counters["video_duplicate_packets"] == 1
        receiver.sync_reorder_counters()
        receiver.sync_reorder_counters()
        assert lab.state.counters["video_duplicate_packets"] == 1
        lab.session.media_generation = 1
        assert await generation(lab).refresh(1)
        receiver.sync_reorder_counters()
        assert lab.state.counters["video_duplicate_packets"] == 0
    finally:
        lab.closed.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_direction_only_update_keeps_h264_delta_frame_chain(processing):
    """The F1 camera-OFF witness has continuous same-source P frames until IDR."""
    lab = processing
    original = sdp.RtpVideoFormat(payload_type=97, encoding="H264", profile_level_id="42e01f",
        level_asymmetry_allowed=False, fmtp="profile-level-id=42e01f;packetization-mode=1")
    lab.session.video_format = lab.session.local_video_format = original
    lab.state.browser_format = original
    lab.state.depacketizer = view._make_video_depacketizer(lab.session.call_id, original, None, ())
    updates = lab.session.generation_updates = generation(lab)
    receiver = VideoReceiveWorkers(lab.session, lab.state, lab.queue, lab.media_queue,
        lab.access_units, lab.closed, None, None, updates.refresh, lambda _now: None,
        lab.stored, VideoReceiveHooks(view.decode_browser_video_packet,
            view._video_loss_requires_key_frame, view._sync_video_reorder_counters), 4096, 2)
    lab.session.media_stream.state["video_browser_receiver"] = receiver
    # Complete H264 slice payloads use the same path as the preserved wire witness.
    def packet(sequence, key=False):
        return rtp.RtpPacket(97, sequence, sequence * 9000, 0xbc908b97,
            b"\x65\xaa" if key else bytes.fromhex("419a2010a00258c0"), marker=True)
    assert receiver.admit_source(packet(253, True), 1.0)
    receiver.consume_ordered(packet(253, True), 1.0)
    assert lab.access_units.get_nowait().key_frame
    decoder, reorder, tracker = lab.state.depacketizer, lab.state.reorder, lab.state.extended_sequence
    updated = replace(original, direction="sendonly",
        fmtp="packetization-mode=1;profile-level-id=42e01f")
    prepared = await updates.prepare(accepted_video(lab.session,
        video_format=updated, send_video_format=updated, recv_video_format=updated), local_direction="recvonly")
    prepared.commit()
    await prepared.finalize()
    assert receiver.admit_source(packet(254), 1.1)
    receiver.consume_ordered(packet(254), 1.1)
    assert lab.access_units.qsize() == 1, "A camera-only choice must not wait for the next peer IDR"
    assert not lab.access_units.get_nowait().key_frame
    assert (lab.state.depacketizer, lab.state.reorder, lab.state.extended_sequence) == (decoder, reorder, tracker)
    assert lab.state.route.latched_ssrc == 0xbc908b97
    assert lab.state.counters["video_drop_wait_keyframe"] == 0


@pytest.mark.parametrize("change", ["codec", "payload", "profile", "sps", "limit", "source", "target", "held", "disable", "reenable"])
async def test_receive_contract_changes_still_reset_reference_chain(processing, change):
    lab = processing
    original = sdp.RtpVideoFormat(payload_type=97, encoding="H264", profile_level_id="42e01f",
        sprop_parameter_sets="AbCd", fmtp="max-fs=3600")
    lab.session.video_format = lab.session.local_video_format = original
    lab.state.browser_format = original
    lab.state.depacketizer = view._make_video_depacketizer(lab.session.call_id, original, None, ())
    lab.state.needs_key_frame = False
    old = lab.state.depacketizer
    updates = lab.session.generation_updates = generation(lab)
    changes = {}
    updated = original
    if change == "codec":
        updated = replace(original, encoding="VP8")
    if change == "payload":
        updated = replace(original, payload_type=98)
    if change == "profile":
        updated = replace(original, profile_level_id="42e01e")
    if change == "sps":
        updated = replace(original, sprop_parameter_sets="abcd")
    if change == "limit":
        updated = replace(original, fmtp="max-fs=1200")
    if change == "source":
        changes["remote_video_rtp_host"] = "192.0.2.2"
    if change == "target":
        changes["remote_video_rtp_port"] = 42000
    if change == "held":
        changes["remote_video_connection_held"] = True
    if change == "reenable":
        lab.session.local_direction = "sendonly"
    prepared = await updates.prepare(accepted_video(lab.session,
        video_format=updated, send_video_format=updated, recv_video_format=updated, **changes),
        local_direction="sendonly" if change == "disable" else "recvonly")
    prepared.commit()
    await prepared.finalize()
    assert lab.state.depacketizer is not old
    assert lab.state.needs_key_frame


async def test_new_consumer_commit_never_preserves_previous_receive_chain(processing):
    lab = processing
    lab.state.needs_key_frame = False
    old = lab.state.depacketizer
    updates = lab.session.generation_updates = generation(lab)
    prepared = await updates.prepare(accepted_video(lab.session), local_direction="recvonly")
    attachment = lab.session.media_stream.prepare_consumer(lab.session, lambda *_args: None).commit()
    lab.session.media_attachment = attachment
    prepared.commit(connection_attachment=attachment)
    await prepared.finalize()
    assert lab.state.depacketizer is not old and lab.state.needs_key_frame


@pytest.mark.parametrize("change", ["order", "sps", "unknown", "limit"])
async def test_video_leg_retains_only_identical_semantic_receiver_contract(processing, change):
    from custom_components.voip_stack.drivers.sip.sip_video_relay import VideoRtpPeer
    from custom_components.voip_stack.drivers.sip.video_media_leg import video_leg
    original = sdp.RtpVideoFormat(payload_type=97, profile_level_id="42e01f",
        sprop_parameter_sets="AbCd", fmtp="max-fs=3600;x-private=AbCd")
    peer = VideoRtpPeer("192.0.2.1", 40000, 40001, original, rx_ssrc=55)
    leg = video_leg(processing.session.media_stream, peer)
    updated = replace(original, direction="sendonly", fmtp="x-private=AbCd;max-fs=3600")
    if change == "sps":
        updated = replace(updated, sprop_parameter_sets="abcd")
    if change == "unknown":
        updated = replace(updated, fmtp="max-fs=3600;x-private=abcd")
    if change == "limit":
        updated = replace(updated, fmtp="max-fs=1200;x-private=AbCd")
    candidate = leg.retained_peer(VideoRtpPeer("192.0.2.1", 40000, 40001, updated))
    assert candidate.rx_ssrc == (55 if change == "order" else None)


@pytest.mark.parametrize("transcoding", [False, True])
async def test_backlogged_video_receiver_allows_shutdown_before_draining_every_packet(processing, transcoding):
    lab = processing
    if transcoding:
        lab.session.local_video_format = sdp.RtpVideoFormat(payload_type=96, encoding="H263")
        lab.session.transcoding_enabled = True
    consumed = []

    def observe(packet):
        consumed.append(packet)
        if len(consumed) == 1:
            asyncio.get_running_loop().call_soon(lab.closed.set)

    def decode(_decoder, packet, *_args):
        observe(packet)
        return VideoAccessUnit(b"frame", packet.timestamp, True, "VP8")

    receiver = VideoReceiveWorkers(lab.session, lab.state, lab.queue, lab.media_queue,
        lab.access_units, lab.closed, None, SimpleNamespace(send_rtp=observe),
        generation(lab).refresh, lambda *_: None, lab.stored,
        VideoReceiveHooks(decode, view._video_loss_requires_key_frame, view._sync_video_reorder_counters),
        1024, 2)
    incoming = lab.queue if transcoding else lab.media_queue
    for sequence in range(1, 10):
        packet = rtp.RtpPacket(lab.session.recv_video_format.payload_type, sequence,
                               sequence * 3000, 55, b"negotiated payload")
        incoming.put_nowait((rtp.build_packet(packet), ("192.0.2.1", 49999)))
    task = receiver.rtp_to_transcoder() if transcoding else receiver.rtp_to_access_units()
    await asyncio.wait_for(task, 1)
    assert 0 < len(consumed) < 9 and not incoming.empty()


async def test_switch_uses_only_negotiated_keyframes_and_preserves_sender(processing, caplog):
    lab = processing
    vp8 = lab.session.video_format
    h264 = sdp.RtpVideoFormat(payload_type=105, encoding="H264", profile_level_id="42e01f")
    lab.session.recv_video_formats = (vp8, h264)
    lab.session.remote_video_payload_types = (105, 116)
    lab.session.camera_send_enabled = True
    changes = []
    worker = VideoReceiveWorkers(lab.session, lab.state, lab.queue, lab.media_queue,
        lab.access_units, lab.closed, None, None, generation(lab).refresh, lambda _: None,
        lab.stored, VideoReceiveHooks(view.decode_browser_video_packet,
            view._video_loss_requires_key_frame, view._sync_video_reorder_counters), 4096, 8,
        on_format_changed=changes.append)

    def send(pt, seq, ts, data, *, ssrc=11, marker=True):
        raw = rtp.build_packet(rtp.RtpPacket(pt, seq, ts, ssrc, data, marker=marker))
        lab.media_queue.put_nowait((raw, (lab.session.remote_rtp_host, 42000)))

    task = asyncio.create_task(worker.rtp_to_access_units())
    try:
        for pt, data in ((95, b"\x00"), (126, b""), (127, b"\x00\x00")):
            send(pt, 1, 0, data)
        await until(lambda: lab.state.counters["video_drop_payload_type"] == 3)
        assert not caplog.messages
        send(116, 1, 0, b"\x10\x00unknown")
        send(116, 2, 0, b"\x10\x00unknown")
        send(103, 65533, 90000, b"\x10\x00key")
        send(105, 65534, 93000, b"\x41delta")
        send(105, 65535, 96000, b"\x7c\x85part", marker=False)
        await until(lambda: lab.state.counters["video_rtp_rx_packets"] == 3)
        assert len(caplog.messages) == 1
        assert all(text in caplog.messages[0] for text in ("PT=116", "PT=103 VP8", "PT=105 H264"))
        assert lab.state.browser_format == vp8 and not changes
        assert lab.access_units.qsize() == 1
        send(105, 0, 96000, b"\x7c\x45end")
        await until(lambda: changes == [h264])
        assert lab.access_units.qsize() == 1
        assert lab.access_units.get_nowait().data.endswith(b"\x65partend")
        send(103, 65532, 87000, b"\x10\x00late")
        send(103, 1, 90000, b"\x10\x00stale")
        send(105, 2, 99000, b"\x41delta")
        await until(lambda: not lab.access_units.empty())
        assert not lab.access_units.get_nowait().key_frame and changes == [h264]
        # The new SSRC needs two sequential packets to pass probation. Its
        # first fragmented keyframe must still be independently decodable.
        send(103, 300, 100, b"\x10\x00part", ssrc=22, marker=False)
        send(103, 301, 100, b"\x00end", ssrc=22)
        await until(lambda: changes == [h264, vp8])
        assert lab.access_units.get_nowait().data == b"\x00partend"
        assert lab.session.send_video_format == vp8 and lab.session.can_send
        assert lab.state.highest_sequence == 301
        send(105, 1, 96000, b"\x65old", ssrc=11)
        send(105, 2, 99000, b"\x65old", ssrc=11)
        send(103, 302, 3100, b"\x10\x01delta", ssrc=22)
        await until(lambda: not lab.access_units.empty())
        assert changes == [h264, vp8]
        assert not lab.access_units.get_nowait().key_frame
        lab.session.media_generation += 1
        assert await generation(lab).refresh(1)
        send(127, 400, 4900, b"\x10\x00actual media")
        await until(lambda: len(caplog.messages) >= 2)
        assert "PT=127" in caplog.messages[-1]
    finally:
        lab.closed.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_direct_websocket_serializes_receive_update_and_reuses_only_same_pt_sps(processing):
    lab = processing
    vp8 = lab.session.video_format
    h264 = sdp.RtpVideoFormat(payload_type=105, encoding="H264", profile_level_id="42e01f")
    lab.session.recv_video_formats = (vp8, h264)
    worker = VideoReceiveWorkers(lab.session, lab.state, lab.queue, lab.media_queue,
        lab.access_units, lab.closed, None, None, generation(lab).refresh, lambda _: None,
        lab.stored, VideoReceiveHooks(view.decode_browser_video_packet,
            view._video_loss_requires_key_frame, view._sync_video_reorder_counters), 4096, 8)
    lab.ws.send_bytes = lab.ws.send_json
    task = asyncio.create_task(view._video_access_units_to_ws(
        lab.ws, lab.closed, lab.access_units, lab.send_lock, state=lab.state,
        negotiation=lambda: view._video_negotiation_payload(lab.session, message_type="media_update")))
    try:
        for i, data in enumerate((b"\x67sps", b"\x68pps", b"\x65first", b"\x10\x00vp8", b"\x65last")):
            packet = rtp.RtpPacket(103 if i == 3 else 105, i, 90000 + i * 3000, 7, data, marker=True)
            assert worker.admit_source(packet, 1.0)
            worker.consume_ordered(packet, 1.0)
            if i >= 2:
                await until(lambda: len(lab.ws.messages) == 2 * (i - 1))
        assert [msg["receive"]["encoding"] for msg in lab.ws.messages[::2]] == ["H264", "VP8", "H264"]
        assert all(msg["receive_switch"] and msg["send"]["encoding"] == "VP8"
                   for msg in lab.ws.messages[::2])
        assert all(frame[:2] == b"\x01\x01" for frame in lab.ws.messages[1::2])
        assert b"\x67sps" in lab.ws.messages[-1] and b"\x68pps" in lab.ws.messages[-1]
    finally:
        lab.closed.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_keepalive_excludes_new_send_and_receive_alternatives_while_waiting_for_writer(processing):
    from custom_components.voip_stack.drivers.ws.video_rtp_keepalive import run_symmetric_video_keepalive

    lab = processing
    transport = DatagramBoundary()
    sender = SimpleNamespace(sequence=lab.source.sequence, last_regular_rtp_tx_at=0,
        source=lab.source, transport=transport)
    await lab.rtp_lock.acquire()
    task = asyncio.create_task(run_symmetric_video_keepalive(lab.session, closed=lab.closed,
        keepalive_updated=lab.updated, counters=lab.state.counters, sender=sender,
        rtp_send_lock=lab.rtp_lock, rtp_source=lab.source, transport=transport,
        destination=lab.state.route.rtp_destination, store_counters=lab.stored,
        probe_interval=.01, probe_attempts=1, refresh_interval=1))
    try:
        await until(lambda: lab.state.counters["video_symmetric_rtp_keepalive_payload_type"] == 127)
        lab.session.send_video_formats = (lab.session.send_video_format, sdp.RtpVideoFormat(127))
        lab.session.recv_video_formats = (lab.session.recv_video_format, sdp.RtpVideoFormat(126))
        lab.session.remote_video_payload_types = (125,)
        lab.session.media_generation += 1
        lab.rtp_lock.release()
        await until(lambda: transport.packets)
        assert rtp.parse_packet(transport.packets[0][0]).payload_type == 124
    finally:
        if lab.rtp_lock.locked():
            lab.rtp_lock.release()
        lab.closed.set()
        lab.updated.set()
        await asyncio.wait_for(task, 1)
