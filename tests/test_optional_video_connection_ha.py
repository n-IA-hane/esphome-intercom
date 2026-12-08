"""Optional retained video recovery must not withhold admitted duplex audio."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import struct

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from .test_retained_video_refusal_ha import (
    source_call as source_call,
    held_video_source,
    retained_dialog,
    signaling_owner,
    lab as lab,
    custom_integrations as custom_integrations,
    HeldEndpointPeer,
    verify_picked_up_pcm,
    wait_until,
)

pytestmark = pytest.mark.ha


def answer_without_video(peer, *, ptime=20, encoding="L16"):
    """Reject the actual offered video section while changing audio ptime."""
    phone = peer.phone
    request, remote = phone.last_request, phone.remote
    audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
        if fmt.encoding == encoding and fmt.sample_rate == (16000 if encoding == "L16" else 8000)
            and fmt.channels == 1)
    video = sdp.offered_video_formats(request.body, capabilities=True)[0]
    body = ("v=0\r\no=- 1 4 IN IP4 127.0.0.1\r\ns=Audio accepted\r\n"
        "c=IN IP4 127.0.0.1\r\nt=0 0\r\n"
        f"m=audio {phone.rtp_socket.getsockname()[1]} RTP/AVP {audio.payload_type}\r\n"
        f"a=rtpmap:{audio.payload_type} {audio.encoding}/{audio.sample_rate}/1\r\na=ptime:{ptime}\r\na=sendrecv\r\n"
        f"m=video 0 RTP/AVP {video.payload_type}\r\n"
        f"a=rtpmap:{video.payload_type} {video.encoding}/90000\r\na=inactive\r\n")
    phone.payload_type = audio.payload_type
    phone.respond(request, remote, 200, body.encode())
    phone.answered.set()


async def assert_twenty_ms_wire(state, connection, *, changed_side):
    changed = connection.left_media if changed_side == "source" else connection.right_media
    origin = state.lab.phones[1] if changed_side == "source" else state.peer.phone
    recipient = state.peer.phone if changed_side == "source" else state.lab.phones[1]
    receiving = connection.right_media if changed_side == "source" else connection.left_media
    sample = 6789
    frames = 160 if changed_side == "source" else state.client.dialog.recv_format.audio_format.nominal_frame_samples
    while not recipient.audio.empty():
        recipient.audio.get_nowait()
    # Continue the independent sender's sequence and clock after the duplex
    # probe. A synthetic multi-second jump would test jitter recovery instead
    # of the newly accepted packet duration.
    for sequence in range(state.media_sequence + 4, state.media_sequence + 12):
        origin.rtp_socket.sendto(rtp.build_packet(rtp.RtpPacket(origin.payload_type,
            sequence, sequence * frames, 0x2222 if changed_side == "source" else 0x1111,
            struct.pack(f"!{frames}h", *([sample] * frames)))), ("127.0.0.1", receiving.local_port))
    packets = []
    async with asyncio.timeout(2):
        while len(packets) < 2:
            raw, _time = await recipient.audio.get()
            packet = rtp.parse_packet(raw)
            if packet.payload and all(value == sample for value in struct.unpack(
                    f"!{len(packet.payload)//2}h", packet.payload)):
                packets.append(packet)
    assert changed.contract.send_format.frame_ms == 20
    assert [len(packet.payload) for packet in packets] == [640, 640]
    assert (packets[1].timestamp - packets[0].timestamp) & 0xFFFFFFFF == 320


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
async def test_slow_video_resume_does_not_delay_picked_up_duplex_audio(source_call, monkeypatch):
    state = source_call
    owner, application = await held_video_source(state, monkeypatch)
    previous = retained_dialog(state)
    picker = HeldEndpointPeer(state.lab.phones[1])
    monkeypatch.setattr(picker.phone, "answer", picker.answer)
    offered = asyncio.Event()
    pending = []

    def delay_resume():
        phone = state.peer.phone
        pending.append((phone.last_request, phone.remote))
        assert sdp.parse_video_sdp(phone.last_request.body)["direction"] == "sendrecv"
        offered.set()

    native_finish = state.peer.finish
    monkeypatch.setattr(state.peer.phone, "answer", delay_resume)
    pickup = asyncio.create_task(state.lab.hass.services.async_call("voip_stack", "pickup", {
        "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
    }, blocking=True))

    def answer_pending():
        for request, remote in pending:
            video = sdp.parse_video_sdp(request.body)
            native_finish(request, remote, int(video["media_port"]), str(video["direction"]), 200)
        pending.clear()

    try:
        await asyncio.wait_for(offered.wait(), 3)
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        assert connection is not application.media, "optional video still owns the audio handoff barrier"
        assert connection.connected
        assert retained_dialog(state) is previous
        assert owner.audio is connection.left_media
        await verify_picked_up_pcm(state)
        answer_pending()
        await asyncio.wait_for(pickup, 3)
        await wait_until(lambda: connection.video_relay is not None)
        state.media_sequence += 100
        await verify_picked_up_pcm(state)
    finally:
        answer_pending()
        if not pickup.done():
            await asyncio.wait_for(pickup, 3)
        picker.video_socket.close()
        picker.video_rtcp_socket.close()


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
async def test_bye_started_before_audio_commit_preserves_the_previous_owner(source_call, monkeypatch):
    from custom_components.voip_stack.pbx.park import ParkingError
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import SipRtpRelay

    state = source_call
    owner, application = await held_video_source(state, monkeypatch)
    previous = retained_dialog(state)
    signaling = signaling_owner(state)
    picker = HeldEndpointPeer(state.lab.phones[1])
    monkeypatch.setattr(picker.phone, "answer", picker.answer)
    native_prepare = SipRtpRelay.prepare
    native_receive = state.peer.phone.datagram_received
    bye_received = asyncio.Event()
    pending = []
    termination = None

    def delay_bye(raw, address):
        request = sip.parse_message(raw)
        if not request.is_response and request.method == "BYE":
            pending.append((raw, address))
            bye_received.set()
        else:
            native_receive(raw, address)

    async def close_before_commit(connection, **kwargs):
        nonlocal termination
        result = await native_prepare(connection, **kwargs)
        if connection.left_media is owner.audio:
            termination = asyncio.create_task(signaling.terminate(timeout=3)
                if state.role == "UAC" else signaling.async_send_bye(state.call_id, timeout=3))
            await asyncio.wait_for(bye_received.wait(), 2)
            assert retained_dialog(state) is previous and not owner.audio.closed
        return result

    monkeypatch.setattr(state.peer.phone, "datagram_received", delay_bye)
    monkeypatch.setattr(SipRtpRelay, "prepare", close_before_commit)
    try:
        with pytest.raises(ParkingError):
            await state.lab.hass.services.async_call("voip_stack", "pickup", {
                "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
            }, blocking=True)
        assert bye_received.is_set()
        assert state.lab.calls.resource_for(state.call_id, "relay") is application.media
        assert application.media.video_hold.current
        assert not state.lab.calls.bridge_link_for(state.call_id)
    finally:
        for raw, address in pending:
            native_receive(raw, address)
        if termination is not None:
            await termination
        picker.video_socket.close()
        picker.video_rtcp_socket.close()
    if state.role == "UAS":
        # This fault starts the low-level local BYE directly. Its caller owns
        # the terminal session intent; the listener never invents one.
        from custom_components.voip_stack.pbx.call.termination import TerminationIntent
        assert retained_dialog(state) is None
        await state.lab.calls.request_termination(state.call_id, legacy_intent_from(TerminationIntent, "local_hangup"))
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("declined_side", ["source", "destination"])
async def test_valid_audio_only_answer_applies_audio_even_when_video_cannot_connect(
    source_call, monkeypatch, declined_side,
):
    from custom_components.voip_stack.ha.configuration.const import CONF_VIDEO_TRANSCODING
    from .retained_video_peer import VideoPeer

    state = source_call
    owner, _application = await held_video_source(state, monkeypatch)
    picker = VideoPeer(state.lab.phones[1], "H264" if declined_side == "source" else "JPEG")
    picker.initial_audio_only = declined_side == "destination"
    offers = []
    if declined_side == "source":
        # Both endpoints accept only formats actually present in their offers.
        # Disabling conversion after the target accepted H264 leaves two valid,
        # incompatible retained contracts when the connection is prepared.
        state.lab.runtime.transport_config[CONF_VIDEO_TRANSCODING] = True

        def decline_source():
            request = state.peer.phone.last_request
            assert sdp.offered_video_formats(request.body)[0].encoding == "H264"
            offers.append(request)
            answer_without_video(state.peer)

        monkeypatch.setattr(state.peer.phone, "answer", decline_source)

    def answer_destination():
        request = picker.phone.last_request
        if picker.events:
            offers.append(request)
            answer_without_video(picker)
        else:
            picker.answer()
            state.lab.runtime.transport_config[CONF_VIDEO_TRANSCODING] = False

    monkeypatch.setattr(picker.phone, "answer", answer_destination)
    try:
        await state.lab.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
        }, blocking=True)
        assert offers
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        assert connection.connected and connection.video_relay is None
        changed = owner.audio if declined_side == "source" else connection.right_media
        assert changed.contract.send_format.frame_ms == 20
        if declined_side == "source":
            assert retained_dialog(state).video_format is None
            assert retained_dialog(state).send_format.frame_ms == 20
        else:
            client = sip_calls.sip_client_for(state.lab.calls, state.lab.calls.bridge_link_for(state.call_id))
            assert client.dialog.video_format is None and client.dialog.send_format.frame_ms == 20
        await verify_picked_up_pcm(state)
        await assert_twenty_ms_wire(state, connection, changed_side=declined_side)
        await state.lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-bedroom1",
        }, blocking=True)
        await wait_until(lambda: not state.lab.calls.sessions)
        assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        picker.video_socket.close()
        picker.video_rtcp_socket.close()


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("successor", [False, True])
async def test_video_worker_failure_preserves_the_full_accepted_audio_revision(source_call, monkeypatch, successor):
    from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
    from custom_components.voip_stack.pbx.call.activity import CallActivityKind
    from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission
    from custom_components.voip_stack.pbx.dial.pickup_recovery import (
        RetainedPickupApplication,
        restore_failed_pickup,
    )
    from custom_components.voip_stack.drivers.sip.sip_video_relay import SipVideoRtpRelay

    state = source_call
    owner, application = await held_video_source(state, monkeypatch)
    calls = state.lab.calls
    session = calls.get_session(state.call_id)
    generation = session.generation
    previous_participants = tuple(session.legs.values())
    previous_membership = session.participants
    retained = RetainedPickupApplication(application.commit_receipt,
        application.contact.display_name, lambda: not application.media.closed.is_set(),
        application.resume)
    parked = application.parked
    assert application.lot.calls.get("701") is parked
    source_leg, source_driver = state.source_leg, state.driver
    identity = (
        owner.audio,
        owner.audio.stream,
        owner.audio.stream.rtp_socket,
        owner.audio.stream.rtcp_socket,
        owner.audio.stream.lease,
        owner.video,
        owner.video.rtp_socket,
        owner.video.rtcp_socket,
        owner.video.lease,
    )
    previous = retained_dialog(state)
    picker = HeldEndpointPeer(state.lab.phones[1])
    monkeypatch.setattr(picker.phone, "answer", picker.answer)
    native_respond = state.peer.phone.respond
    native_prepare = SipVideoRtpRelay.prepare
    native_complete = PickupAdmission.complete
    accepted = []
    adoptions = []
    failures = []
    entered, release = asyncio.Event(), asyncio.Event()
    optional_task = None
    replacement = None

    def observe_adoption(claim, registry, current, *, receipt=None):
        native_complete(claim, registry, current, receipt=receipt)
        if registry is calls and current is session and receipt is not None:
            assert claim.claimed and receipt.current
            assert claim.reservation.claim.parked is parked
            assert not claim.reservation.current
            assert "701" not in application.lot.calls
            adoptions.append((claim, session.control, dict(session.legs),
                dict(session.endpoint_claims)))

    def accept_audio_change(request, remote, status, body=b""):
        if status == 200 and body:
            body = body.replace(b"a=ptime:10\r\n", b"a=ptime:20\r\n")
            accepted.append(body)
        native_respond(request, remote, status, body)

    async def fail_optional_video(video):
        nonlocal optional_task
        if accepted and video.left_stream is owner.video:
            if optional_task is None:
                optional_task = asyncio.current_task()
                entered.set()
                await release.wait()
            failures.append(asyncio.current_task())
            raise RuntimeError("Injected optional video worker failure")
        return await native_prepare(video)

    monkeypatch.setattr(state.peer.phone, "respond", accept_audio_change)
    monkeypatch.setattr(SipVideoRtpRelay, "prepare", fail_optional_video)
    monkeypatch.setattr(PickupAdmission, "complete", observe_adoption)
    try:
        await state.lab.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
        }, blocking=True)
        assert len(adoptions) == 1
        claim, adopted_control, adopted_legs, adopted_claims = adoptions[0]
        original_connection = claim.receipt.connection
        # The accepted audio command finishes while its exact optional worker
        # is still pending. Observe that worker before injecting a successor.
        await asyncio.wait_for(entered.wait(), 3)
        assert optional_task is original_connection.video_upgrade.task
        assert not optional_task.done() and claim.receipt.current
        assert len([item for item in session.call_activities
            if item.kind is CallActivityKind.PICKED_UP]) == 1
        expected_control = adopted_control
        if successor:
            replacement = await prepare_participant_connection(session,
                claim.receipt.source_driver, claim.receipt.destination_driver)
            replacement.commit(route_kind=session.route_kind, connected_party=session.callee)
            assert replacement.receipt.current and not claim.receipt.current
            expected_control = replacement.receipt.control
            assert expected_control is not adopted_control
        release.set()
        await asyncio.wait_for(asyncio.shield(optional_task), 3)
        assert failures and failures[0] is optional_task
        if replacement is not None:
            await replacement.complete()
            await replacement.relay.video_upgrade.wait()
        assert claim.claimed and claim.receipt.current is (not successor)
        assert calls.resource_for(state.call_id, "pickup") is None
        assert "701" not in application.lot.calls
        assert not claim.reservation.current
        assert calls.resource_for(state.call_id, "parking") is None
        assert application.media.closed.is_set()
        assert not application.commit_receipt.current
        assert calls.get_session(state.call_id) is session
        assert session.live and session.generation == generation
        assert session.control is expected_control
        assert session.legs == adopted_legs
        assert session.endpoint_claims == adopted_claims
        assert session.legs[source_leg.leg_id] is source_leg
        assert source_leg.driver is source_driver and source_driver.current()
        assert source_leg.media is owner
        connection = calls.resource_for(state.call_id, "relay")
        if successor:
            assert connection is replacement.relay and replacement.receipt.current
            # The common successor owns this control and these exact ports.
            # Repeated obsolete rollback/drain cannot revive the old parking.
            claim.reservation.rollback()
            claim.reservation.rollback()
            await restore_failed_pickup(session, claim, retained,
                previous_participants, previous_membership)
            await original_connection.stop()
            assert calls.resource_for(state.call_id, "relay") is connection
            assert calls.resource_for(state.call_id, "parking") is None
            assert "701" not in application.lot.calls
            assert session.control is expected_control and replacement.receipt.current
            assert all(item.current for item in connection._connection.attachments)
            assert all(hold.current for hold in connection.video_holds)
        activities = [item for item in session.call_activities
            if item.kind is CallActivityKind.PICKED_UP]
        assert len(activities) == 1
        assert (
            owner.audio,
            owner.audio.stream,
            owner.audio.stream.rtp_socket,
            owner.audio.stream.rtcp_socket,
            owner.audio.stream.lease,
            owner.video,
            owner.video.rtp_socket,
            owner.video.rtcp_socket,
            owner.video.lease,
        ) == identity
        assert not identity[4].released and not identity[-1].released
        assert accepted and retained_dialog(state) is not previous
        assert retained_dialog(state).send_format.frame_ms == 20
        assert connection.connected and connection.video_relay is None
        assert owner.audio.contract.send_format.frame_ms == 20
        await verify_picked_up_pcm(state)
        await assert_twenty_ms_wire(state, connection, changed_side="source")
        assert not any(request.method == "BYE" for request in state.peer.phone.requests)
        await state.lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-bedroom1",
        }, blocking=True)
        await wait_until(lambda: not calls.sessions)
        assert not state.lab.runtime.rtp_port_pool.snapshot().used_ports
        assert identity[4].released and identity[-1].released
    finally:
        release.set()
        picker.video_socket.close()
        picker.video_rtcp_socket.close()


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
async def test_declined_video_keeps_accepted_codec_change_on_both_audio_directions(source_call, monkeypatch):
    """An independent PCMA answer must change the wire codec, not just SDP state."""
    from .retained_video_peer import VideoPeer

    from custom_components.voip_stack.ha.runtime.entry import sip_registrar
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from .test_automation_originate_ha import register_shared_phone

    state = source_call
    # The independent picker declares both codecs before publishing a fresh Contact.
    await register_shared_phone(state.lab, 1, network=True, expires=0)
    phone = state.lab.phones[1]
    phone.capabilities = phone.capabilities.replace(b"m=audio 0 RTP/AVP 96\r\n",
        b"m=audio 0 RTP/AVP 96 8\r\na=rtpmap:8 PCMA/8000/1\r\n")
    await register_shared_phone(state.lab, 1, network=True)
    automation = [row for row in state.lab.roster if row.metadata.get("virtual_endpoint") == "automation"]
    state.lab.roster[:] = [*compose_directory_entries(state.lab.hass, [],
        sip_registrar(state.lab.hass).registered_roster_entries()), *automation]
    state.lab.runtime.directory.replace(state.lab.roster)
    await held_video_source(state, monkeypatch)
    picker = VideoPeer(state.lab.phones[1], "JPEG")
    picker.initial_audio_only = True
    replies = []

    def answer_destination():
        if picker.events:
            replies.append(picker.phone.last_request)
            answer_without_video(picker, encoding="PCMA")
        else:
            picker.answer()

    monkeypatch.setattr(picker.phone, "answer", answer_destination)
    try:
        await state.lab.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
        }, blocking=True)
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        await wait_until(lambda: connection.right_media.contract.send_format.encoding == "PCMA")
        assert replies and connection.connected and connection.video_relay is None
        assert connection.right_media.contract.recv_format.encoding == "PCMA"
        client = sip_calls.sip_client_for(state.lab.calls, state.lab.calls.bridge_link_for(state.call_id))
        assert client.dialog.send_format.encoding == client.dialog.recv_format.encoding == "PCMA"
        for phone in (state.peer.phone, picker.phone):
            while not phone.audio.empty():
                phone.audio.get_nowait()
        audio = connection.left_media.contract.recv_format
        frames = audio.audio_format.nominal_frame_samples
        for sequence in range(100, 112):
            state.peer.phone.rtp_socket.sendto(rtp.build_packet(rtp.RtpPacket(
                audio.payload_type, sequence, sequence * frames, 0x1111,
                struct.pack(f"!{frames}h", *([10000] * frames)))),
                ("127.0.0.1", connection.left_media.local_port))
        packets = []
        async with asyncio.timeout(2):
            while len(packets) < 2:
                raw, _time = await picker.phone.audio.get()
                packet = rtp.parse_packet(raw)
                if packet.payload_type != 8 or len(packet.payload) != 160:
                    continue
                # Independent G.711 A-law decoder for the packet witness.
                decoded = []
                for octet in packet.payload:
                    value = octet ^ 0x55
                    segment = (value >> 4) & 7
                    magnitude = (value & 15) * 16 + (8 if segment == 0 else 264)
                    magnitude <<= max(0, segment - 1)
                    decoded.append(magnitude if value & 128 else -magnitude)
                if all(9000 < value < 11000 for value in decoded):
                    packets.append(packet)
        assert (packets[1].timestamp - packets[0].timestamp) & 0xFFFFFFFF == 160
        # 0x2a is the independent A-law codeword for -32256. It must be
        # decoded and resampled onto the retained L16/16000 leg in reverse.
        for sequence in range(100, 112):
            picker.phone.rtp_socket.sendto(rtp.build_packet(rtp.RtpPacket(8,
                sequence, sequence * 160, 0x2222, b"\x2a" * 160)),
                ("127.0.0.1", connection.right_media.local_port))
        async with asyncio.timeout(2):
            while True:
                raw, _time = await state.peer.phone.audio.get()
                packet = rtp.parse_packet(raw)
                if packet.payload and all(value < -30000 for value in struct.unpack(
                        f"!{len(packet.payload)//2}h", packet.payload)):
                    break
        assert not any(request.method == "BYE" for request in state.peer.phone.requests)
    finally:
        picker.video_socket.close()
        picker.video_rtcp_socket.close()
