"""Optional retained video recovery must not withhold admitted duplex audio."""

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
    from custom_components.voip_stack.parking_lot import ParkingError
    from custom_components.voip_stack.sip_rtp_bridge import SipRtpRelay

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
        from custom_components.voip_stack.endpoint_session import TerminationIntent
        assert retained_dialog(state) is None
        await state.lab.calls.request_termination(state.call_id, TerminationIntent.from_external("local_hangup"))
    await wait_until(lambda: not state.lab.calls.sessions)
    assert not state.lab.runtime.rtp_port_pool["used"]


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("declined_side", ["source", "destination"])
async def test_valid_audio_only_answer_applies_audio_even_when_video_cannot_connect(
    source_call, monkeypatch, declined_side,
):
    from custom_components.voip_stack.const import CONF_VIDEO_TRANSCODING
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
            client = state.lab.calls.sip_client_for(state.lab.calls.bridge_link_for(state.call_id))
            assert client.dialog.video_format is None and client.dialog.send_format.frame_ms == 20
        await verify_picked_up_pcm(state)
        await assert_twenty_ms_wire(state, connection, changed_side=declined_side)
        await state.lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-bedroom1",
        }, blocking=True)
        await wait_until(lambda: not state.lab.calls.sessions)
        assert not state.lab.runtime.rtp_port_pool["used"]
    finally:
        picker.video_socket.close()
        picker.video_rtcp_socket.close()


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
@pytest.mark.parametrize("successor", [False, True])
async def test_video_worker_failure_preserves_the_full_accepted_audio_revision(source_call, monkeypatch, successor):
    from custom_components.voip_stack.sip_video_relay import SipVideoRtpRelay

    state = source_call
    owner, _application = await held_video_source(state, monkeypatch)
    previous = retained_dialog(state)
    picker = HeldEndpointPeer(state.lab.phones[1])
    monkeypatch.setattr(picker.phone, "answer", picker.answer)
    native_respond = state.peer.phone.respond
    native_prepare = SipVideoRtpRelay.prepare
    accepted = []
    replacements = []
    old_connections = []

    def accept_audio_change(request, remote, status, body=b""):
        if status == 200 and body:
            body = body.replace(b"a=ptime:10\r\n", b"a=ptime:20\r\n")
            accepted.append(body)
        native_respond(request, remote, status, body)

    async def fail_optional_video(video):
        if accepted and video.left_stream is owner.video:
            if successor:
                # Inject a real successor through the common attachment
                # transaction while the previous optional worker is awaiting.
                from custom_components.voip_stack.endpoint_session import SessionHandoff
                from custom_components.voip_stack.media_leg import MediaConnection
                from custom_components.voip_stack.sip_rtp_bridge import SipRtpRelay
                from custom_components.voip_stack.video_media_leg import VideoHoldConnection
                calls = state.lab.calls
                session = calls.get_session(state.call_id)
                old = calls.resource_for(state.call_id, "relay")
                replacement = SipRtpRelay(left_media=old.left_media, right_media=old.right_media)
                replacement.prepare_signaling(state.lab.hass, state.call_id,
                    state.client.dialog.call_id, calls.bridge_link_for(state.call_id))
                await replacement.prepare()
                holds = tuple(VideoHoldConnection(hold.stream) for hold in old.video_holds)
                for hold in holds:
                    await hold.prepare()
                replacement.video_holds = holds
                transaction = MediaConnection(*replacement.prepared_attachments,
                    *(item for hold in holds for item in hold.prepared_attachments))
                with SessionHandoff(calls, session):
                    transaction.commit(flush=False)
                    replacement.activate()
                    for hold in holds:
                        hold.activate()
                    calls.release_resource(state.call_id, f"relay:{state.call_id}", value=old)
                    calls.attach_relay(state.call_id, replacement)
                    transaction.flush()
                old_connections.append(old)
                replacements.append(replacement)
            raise RuntimeError("Injected optional video worker failure")
        return await native_prepare(video)

    monkeypatch.setattr(state.peer.phone, "respond", accept_audio_change)
    monkeypatch.setattr(SipVideoRtpRelay, "prepare", fail_optional_video)
    try:
        await state.lab.hass.services.async_call("voip_stack", "pickup", {
            "device_id": "device-bedroom1", "slot": "701", "answer_timeout": 3,
        }, blocking=True)
        connection = state.lab.calls.resource_for(state.call_id, "relay")
        if successor:
            await wait_until(lambda: bool(replacements))
            connection = state.lab.calls.resource_for(state.call_id, "relay")
            assert connection is replacements[0]
            await old_connections[0].stop()
            assert all(item.current for item in connection._connection.attachments)
            assert all(hold.current for hold in connection.video_holds)
        assert accepted and retained_dialog(state) is not previous
        assert retained_dialog(state).send_format.frame_ms == 20
        assert connection.connected and connection.video_relay is None
        assert owner.audio.contract.send_format.frame_ms == 20
        await verify_picked_up_pcm(state)
        await assert_twenty_ms_wire(state, connection, changed_side="source")
        assert not any(request.method == "BYE" for request in state.peer.phone.requests)
    finally:
        picker.video_socket.close()
        picker.video_rtcp_socket.close()


@pytest.mark.parametrize("source_call", [("UAC", "JPEG"), ("UAS", "JPEG")], indirect=True)
async def test_declined_video_keeps_accepted_codec_change_on_both_audio_directions(source_call, monkeypatch):
    """An independent PCMA answer must change the wire codec, not just SDP state."""
    from .retained_video_peer import VideoPeer

    state = source_call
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
        client = state.lab.calls.sip_client_for(state.lab.calls.bridge_link_for(state.call_id))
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
