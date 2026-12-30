"""Measure the waiting listener's UDP stream across hold and resume."""

import asyncio
import struct

import pytest

from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
from custom_components.voip_stack.ha.composition.integration import _audio_failed
from .test_browser_hold_ha import (
    test_incoming_sip_hold_keeps_the_caller_and_local_rtp_port as incoming_hold,
    test_outgoing_sip_hold_uses_same_dialog_and_rejected_offer_is_inert as browser_hold,
)
from .test_automation_originate_ha import lab as lab, assert_call_resources_released
from .test_sip_hold_monitor_ha import HoldPeer, media_socket, until
from .test_trunk_calls_ha import trunks as trunks
from .terminal_test_inputs import legacy_intent_for

pytestmark = pytest.mark.ha


class Operator(HoldPeer):
    """The original SIP phone may send its own hold audio or remain silent."""

    def audio_sdp(self, port, frame_ms):
        return super().audio_sdp(port, frame_ms).replace("RTP/AVP 8", "RTP/AVP 96").replace(
            "rtpmap:8 PCMA/8000", "rtpmap:96 L16/16000")


@pytest.fixture
async def worker(lab, request):
    if not request.param:
        yield None
        return
    runtime = lab.runtime
    engine = runtime.media_streams.engine = AudioEngine(lambda legs: _audio_failed(runtime, legs))
    try:
        await engine.start()
        yield engine
    finally:
        await engine.close()
        runtime.media_streams.engine = None


@pytest.mark.parametrize("worker", [True], indirect=True)
async def test_worker_clocks_hold_towards_sip_and_resumes_document(worker, lab, hass_admin_user):
    await browser_hold(lab, hass_admin_user, "recvonly")
    assert not worker.ports


@pytest.mark.parametrize("worker", [True], indirect=True)
async def test_worker_clocks_hold_towards_document_and_resumes_sip(worker, lab, hass_admin_user):
    await incoming_hold(lab, hass_admin_user, "recvonly", "RTP/AVP", False)
    assert not worker.ports


async def _change_other_phone(phone, operator, sequence, direction):
    """Send a re-INVITE as the answering phone on its original dialog."""
    initial = phone.last_request
    host, port = phone.transport.get_extra_info("sockname")
    uri = str(sip.parse_sip_uri(initial.header("Contact")))
    headers = [
        ("Via", f"SIP/2.0/UDP {host}:{port};branch=z9hG4bK-remote-hold-{sequence};rport"),
        ("From", initial.header("To") + ";tag=bedroom"),
        ("To", initial.header("From")), ("Call-ID", initial.header("Call-ID")),
        ("Contact", f"<sip:bedroom@{host}:{port}>"),
    ]
    offer = operator.audio_sdp(phone.rtp_socket.getsockname()[1], 20).replace(
        "901 1", f"901 {sequence}").replace("a=sendrecv", f"a={direction}").replace(
        "AVP 96", f"AVP {phone.payload_type}").replace("map:96 ", f"map:{phone.payload_type} ")
    phone.transport.sendto(sip.build_request("INVITE", uri, headers + [
        ("CSeq", f"{sequence} INVITE"), ("Content-Type", "application/sdp")], offer.encode()), phone.remote)
    async with asyncio.timeout(2):
        while True:
            answer = next((r for r in phone.requests if r.status_code and r.status_code >= 200
                           and r.header("CSeq") == f"{sequence} INVITE"), None)
            if answer is not None:
                break
            await asyncio.sleep(.005)
    assert answer.status_code == 200
    phone.transport.sendto(sip.build_request("ACK", uri, headers + [("CSeq", f"{sequence} ACK")]), phone.remote)
    return sdp.parse_sdp(answer.body)["direction"]


@pytest.mark.parametrize("worker", [True], indirect=True)
async def test_two_independent_holds_preserve_the_tone_then_both_voices(lab, worker):
    sock = media_socket()
    port = sock.getsockname()[1]
    transport, operator = await lab.hass.loop.create_datagram_endpoint(
        lambda: Operator(port, port, 0, "PCMA"), local_addr=("127.0.0.1", 0))
    listener = lab.runtime.transport_config["sip_port"]
    phone = lab.phones[0]
    try:
        await operator.register(listener)
        call_id = await operator.invite("bedroom0", listener)
        relay = lab.calls.resource_for(call_id, "relay")
        _, answer = await operator.offer(listener, 3, "inactive")
        assert answer.status_code == 200
        await until(lambda: not phone.audio.empty())
        assert await _change_other_phone(phone, operator, 20, "sendonly") == "recvonly"
        await until(lambda: not relay.right_media.can_send)
        while not phone.audio.empty():
            phone.audio.get_nowait()
        assert await _change_other_phone(phone, operator, 21, "sendrecv") == "sendrecv"
        async with asyncio.timeout(1):
            while True:
                raw, _ = await phone.audio.get()
                frame = struct.unpack(">320h", rtp.parse_packet(raw).payload)
                if max(frame) >= 1900:
                    break
        _, answer = await operator.offer(listener, 4, "sendrecv")
        assert sdp.parse_sdp(answer.body)["direction"] == "sendrecv"
        await until(lambda: relay.left_media.can_send and relay.right_media.can_receive)
        left = struct.pack(">h", 5678) * 320
        right = struct.pack(">h", 3571) * 320
        await lab.hass.loop.sock_sendto(sock, rtp.build_packet(rtp.RtpPacket(96, 2, 640, 42, left)),
                                       ("127.0.0.1", relay.left_port))
        await lab.hass.loop.sock_sendto(phone.rtp_socket, rtp.build_packet(
            rtp.RtpPacket(phone.payload_type, 11, 3520, 100, right)), ("127.0.0.1", relay.right_port))
        async with asyncio.timeout(2):
            while rtp.parse_packet((await phone.audio.get())[0]).payload != left:
                pass
            while rtp.parse_packet(await lab.hass.loop.sock_recv(sock, 4096)).payload != right:
                pass
        phone.remote_hangup(cseq=22)
        await until(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)
    finally:
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(
                lab.calls.terminate_call_wait, "test_done"))
        transport.close()
        sock.close()


@pytest.mark.parametrize("worker", [False, True], indirect=True)
@pytest.mark.parametrize("direction", ["inactive", "sendonly"])
async def test_connected_hold_keeps_the_microphone_private_and_one_rtp_clock(lab, direction, worker):
    socket = media_socket()
    port = socket.getsockname()[1]
    transport, operator = await lab.hass.loop.create_datagram_endpoint(
        lambda: Operator(port, port, 0, "PCMA"), local_addr=("127.0.0.1", 0))
    listener = lab.runtime.transport_config["sip_port"]
    phone = lab.phones[0]
    try:
        await operator.register(listener)
        call_id = await operator.invite("bedroom0", listener)
        relay = lab.calls.resource_for(call_id, "relay")
        remote = ("127.0.0.1", sdp.parse_sdp(operator.initial_answer.body)["media_port"])
        assert remote[1] == relay.left_port
        assert (relay.left_media.control is not None) is bool(worker)
        packets = []

        async def receive():
            raw, _ = await asyncio.wait_for(phone.audio.get(), 1)
            packet = rtp.parse_packet(raw)
            packets.append(packet)
            assert packet.payload_type == phone.payload_type
            return struct.unpack(">320h", packet.payload)

        async def transmit(index, value):
            payload = struct.pack(">h", value) * 320
            raw = rtp.build_packet(rtp.RtpPacket(96, index, 320 * index, 42, payload))
            await lab.hass.loop.sock_sendto(socket, raw, remote)

        await transmit(1, 1234)
        assert set(await receive()) == {1234}
        _, answer = await operator.offer(listener, 3, direction)
        assert answer.status_code == 200
        assert sdp.parse_sdp(answer.body)["direction"] == ("recvonly" if direction == "sendonly" else "inactive")
        # The first quiet frame separates the two sources before the full 140 ms cue.
        assert not any(await receive())
        samples = []
        for _ in range(7):
            samples.extend(await receive())
        assert 90 <= sum(a < 0 <= b for a, b in zip(samples, samples[1:])) <= 94
        assert 1900 <= max(samples) <= 2100
        assert not any(await receive())
        next_index = 2
        if direction == "sendonly":
            # A handset can continue sending microphone audio on hold.
            # Only the PBX's own cue and silence may reach the listener.
            for _ in range(5):
                await transmit(next_index, 3456)
                next_index += 1
                assert not any(await receive())

        _, answer = await operator.offer(listener, 4, "sendrecv")
        assert answer.status_code == 200
        assert lab.calls.resource_for(call_id, "relay") is relay
        await transmit(next_index, 5678)
        # Silence already on the wire during the re-INVITE precedes the first word.
        async with asyncio.timeout(.5):
            while not any(frame := await receive()):
                pass
        assert set(frame) == {5678}
        assert len({packet.ssrc for packet in packets}) == 1
        for previous, packet in zip(packets, packets[1:]):
            assert packet.sequence == (previous.sequence + 1) % (1 << 16)
            assert packet.timestamp == (previous.timestamp + 320) % (1 << 32)
        phone.remote_hangup()
        await until(lambda: not lab.calls.sessions)
        assert_call_resources_released(lab)
    finally:
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(
                lab.calls.terminate_call_wait, "test_done"))
        transport.close()
        socket.close()


@pytest.mark.fault
async def test_failed_transfer_tone_cannot_reopen_a_held_microphone(caplog):
    from custom_components.voip_stack.core.audio_format import LOCAL_PCM_FORMAT as fmt
    from custom_components.voip_stack.core.media.waiting_output import WaitingOutput

    output, caller = WaitingOutput(), object()

    def broken_send(frame, audio_format):
        raise OSError("tone unavailable")

    output.start(caller, "held_ringback", "IT", current=lambda: True, output_format=lambda: fmt, send=broken_send)
    try:
        await until(lambda: "Waiting audio stopped" in caplog.text)
        assert output.suppress(caller, b"\x00\x20" * fmt.nominal_frame_samples, fmt)
    finally:
        await output.close()


@pytest.mark.parametrize("worker", [False, True], indirect=True)
@pytest.mark.parametrize("outcome", ["answer", "browser", "busy", "resume_refused"])
async def test_browser_hold_then_transfer_restores_duplex_on_the_same_sip_port(lab, worker, hass_admin_user, outcome):
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from .native_document_test_inputs import answer_call, begin_call, drain_tasks, register_documents, exchange_sip_pcm

    desk = PhoneEndpoint("desk", "Desk", username="desk", kind=EndpointKind.BROWSER,
        device_id="device-desk", availability="available", capabilities=frozenset({"audio"}))
    second = PhoneEndpoint("second", "Second", username="second", kind=EndpointKind.BROWSER,
        device_id="device-second", availability="available", capabilities=frozenset({"audio"}))
    context = await register_documents(lab, (desk, second), hass_admin_user, ("desk-doc", "second-doc"))
    tasks = []
    waiting, target = lab.phones
    target.auto_answer = False
    try:
        session, document, command = await begin_call(lab, desk, "bedroom0",
            "desk-doc", context, tasks, receive_video=False)
        await command
        await until(lambda: session.state == "in_call")
        original = lab.calls.resource_for(session.call_id, "relay")
        port = original.right_media.local_port
        waiting.direction = "recvonly"
        control = {"device_id": desk.device_id, "call_id": session.call_id}
        await lab.hass.services.async_call("voip_stack", "hold", control, blocking=True, context=context)
        assert not original.right_media.can_receive

        async def hear_tone(minimum, maximum):
            async with asyncio.timeout(1):
                while True:
                    raw, _ = await waiting.audio.get()
                    frame = struct.unpack(">320h", rtp.parse_packet(raw).payload)
                    crossings = sum(a < 0 <= b for a, b in zip(frame, frame[1:]))
                    if minimum <= crossings <= maximum and max(frame) > 800:
                        return

        await hear_tone(12, 14)
        waiting.direction = "sendrecv"
        destination = second.username if outcome == "browser" else "bedroom1"
        transfer = asyncio.create_task(lab.hass.services.async_call("voip_stack", "transfer", {
            **control, "destination": destination}, blocking=True, return_response=True, context=context))
        tasks.append(transfer)
        if outcome == "browser":
            await until(lambda: lab.runtime.browser_phone_states.get(second.endpoint_id, {}).get("state") == "ringing")
        else:
            await asyncio.wait_for(target.invited.wait(), 2)
        await hear_tone(7, 10)
        if outcome == "busy":
            target.final_status = 486
        elif outcome == "resume_refused":
            waiting.final_status = 488
        if outcome == "browser":
            recipient = await answer_call(lab, session, second, "second-doc", context, tasks, accept_video=False)
        else:
            target.answer()
        response = await transfer
        if outcome in {"busy", "resume_refused"}:
            assert not response["success"]
            assert lab.calls.resource_for(session.call_id, "relay") is original
            assert not original.right_media.can_receive
            await hear_tone(12, 14)
            waiting.final_status = 200
            await lab.hass.services.async_call("voip_stack", "resume", control, blocking=True, context=context)
            client = next(leg.driver.client for leg in session.legs.values() if leg.endpoint_id == "bedroom0")
            await exchange_sip_pcm(lab, document.socket, client, waiting)
            await lab.hass.services.async_call("voip_stack", "hangup", control, blocking=True, context=context)
            await until(lambda: not lab.calls.sessions)
            return
        assert response["success"]
        relay = lab.calls.resource_for(session.call_id, "relay")
        assert relay.left_media is original.right_media and relay.left_media.local_port == port
        assert relay.left_media.can_send and relay.left_media.can_receive
        if outcome == "browser":
            client = next(leg.driver.client for leg in session.legs.values() if leg.endpoint_id == "bedroom0")
            await exchange_sip_pcm(lab, recipient.socket, client, waiting)
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": second.device_id, "call_id": session.call_id}, blocking=True, context=context)
            await until(lambda: not lab.calls.sessions)
            return
        for index, (source, peer, destination) in enumerate((
            (waiting, relay.left_port, target), (target, relay.right_port, waiting),
        )):
            pcm = struct.pack(">h", 4444 + index) * 320
            raw = rtp.build_packet(rtp.RtpPacket(source.payload_type, 22, 320, 50 + index, pcm))
            await lab.hass.loop.sock_sendto(source.rtp_socket, raw, ("127.0.0.1", peer))
            async with asyncio.timeout(1):
                while True:
                    raw, _ = await destination.audio.get()
                    if rtp.parse_packet(raw).payload == pcm:
                        break
        target.remote_hangup()
        await until(lambda: not lab.calls.sessions)
    finally:
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(
                lab.calls.terminate_call_wait, "test_done"))
        await drain_tasks(tasks)


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("worker", [False, True], indirect=True)
@pytest.mark.parametrize("immediate", [False, True])
async def test_retained_browser_hears_ringing_after_referrer_bye(trunks, worker, monkeypatch, immediate):
    from .native_document_test_inputs import drain_tasks
    from .test_browser_retained_refer_ha import browser_call, send_refer

    lab = trunks
    session = await browser_call(lab, monkeypatch)
    operator, target = lab.phones
    target.auto_answer = False
    receive = operator.datagram_received

    def dispatch(raw, address):
        message = sip.parse_message(raw)
        receive(raw, address)
        if message.method == "NOTIFY":
            operator.respond(message, address, 200)
        if immediate and message.status_code == 200 and message.header("CSeq") == "42 REFER":
            operator.remote_hangup(cseq=43)

    monkeypatch.setattr(operator, "datagram_received", dispatch)
    try:
        send_refer(lab, f"sip:bedroom1@127.0.0.1:{lab.runtime.transport_config['sip_port']}")
        await asyncio.wait_for(target.invited.wait(), 2)
        original = lab.calls.resource_for(session.call_id, "relay")
        audio = lab.browser_audio["retained"].socket.frames
        if not immediate:
            await asyncio.wait_for(audio.get(), 1)
            operator.remote_hangup(cseq=43)
        await until(lambda: original.right_media.stream.quiesced)
        while not audio.empty():
            audio.get_nowait()
        samples = []
        async with asyncio.timeout(1):
            for _ in range(6):
                frame = audio_ws.decode_audio_frame(await audio.get())
                samples.extend(struct.unpack(f"<{len(frame) // 2}h", frame))
        assert max(samples) > 1600 and min(samples) < -1600
        target.answer()
        await until(lambda: lab.calls.resource_for(session.call_id, "relay") is not original)
        target.remote_hangup()
        await until(lambda: not lab.calls.sessions)
    finally:
        for session in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(
                lab.calls.terminate_call_wait, "test_done"))
        await drain_tasks(lab.browser_tasks)


@pytest.mark.parametrize("worker", [False, True], indirect=True)
async def test_connected_transfer_finishes_buffered_document_speech_before_ringback(lab, worker, hass_admin_user):
    """Preserve sixteen 10 ms microphone blocks across the first 180 and the RTP clock."""
    from types import SimpleNamespace
    from aiohttp import WSMsgType
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
    from .native_document_test_inputs import begin_call, drain_tasks, register_documents
    from .support.answered_ringback import assert_italian_ringback

    lab.hass.config.country = "IT"
    desk = PhoneEndpoint("desk", "Desk", username="desk", kind=EndpointKind.BROWSER,
        device_id="device-desk", availability="available", capabilities=frozenset({"audio"}))
    context = await register_documents(lab, (desk,), hass_admin_user, ("desk-doc",))
    tasks = []
    waiting, target = lab.phones
    target.auto_answer = False
    try:
        session, document, command = await begin_call(lab, desk, "bedroom0",
            "desk-doc", context, tasks, receive_video=False)
        await command
        await until(lambda: session.state == "in_call")

        async def receive():
            raw, _ = await asyncio.wait_for(waiting.audio.get(), 1)
            samples = struct.unpack(">320h", rtp.parse_packet(raw).payload)
            # Sample each 10 ms block away from the resampler transitions.
            return samples[80], samples[240]

        for index in range(16):
            frame = struct.pack("<h", 4000 + 100 * index) * 480
            document.socket.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
                data=audio_ws.encode_audio_frame(frame)))
        async with asyncio.timeout(1):
            while (block := await receive()) == (0, 0):
                pass
        samples = list(block)
        transfer = asyncio.create_task(lab.hass.services.async_call("voip_stack", "transfer", {
            "device_id": desk.device_id, "call_id": session.call_id, "destination": "bedroom1"},
            blocking=True, return_response=True, context=context))
        tasks.append(transfer)
        await asyncio.wait_for(target.invited.wait(), 2)
        while len(samples) < 16:
            samples.extend(await receive())
        assert all(abs(n - (4000 + 100 * i)) <= 1 for i, n in enumerate(samples)), samples
        async with asyncio.timeout(1):
            while True:
                raw, _ = await waiting.audio.get()
                frame = rtp.parse_packet(raw).payload
                if any(frame):
                    assert_italian_ringback(frame, network=True)
                    break
        target.final_status = 486
        target.answer()
        assert not (await transfer)["success"]
    finally:
        for active in list(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(active.call_id, intent=legacy_intent_for(
                lab.calls.terminate_call_wait, "test_done"))
        await drain_tasks(tasks)
