"""Authenticated document hold keeps the same conversation and both participants."""

import asyncio
import audioop
import struct

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.core import rtp
from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port
from custom_components.voip_stack.drivers.ws.participants import find_document_participant
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
from tests.test_automation_originate_ha import lab as lab
from .native_document_test_inputs import connect_pair, drain_tasks, exchange_pcm, register_documents

pytestmark = pytest.mark.ha

_REMOTE_TIMER = (("Supported", "timer"), ("Session-Expires", "90;refresher=uac"))


async def hear_waiting_cue(waiting_socket):
    async with asyncio.timeout(1):
        while True:
            frame = audio_ws.decode_audio_frame(await waiting_socket.frames.get())
            samples = struct.unpack(f"<{len(frame) // 2}h", frame)
            if max(samples) > 1600:
                break
    assert min(samples) < -1600 and max(samples) < 2200


@pytest.mark.parametrize("with_video", [False, True])
async def test_two_documents_hold_and_resume_keep_audio_leases(lab, hass_admin_user, with_video):
    from custom_components.voip_stack.drivers.ws.frame_ports import document_video_port
    from custom_components.voip_stack.ha.configuration.const import (
        CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND, ACCOUNT_STATE_EVENT)
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: with_video, CONF_VIDEO_CAMERA_SEND: with_video})
    events = []
    disconnect = lab.hass.bus.async_listen(ACCOUNT_STATE_EVENT, events.append)
    phones = tuple(PhoneEndpoint(endpoint_id=name, name=name, username=name,
        device_id="device-" + name, kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "video"})) for name in ("caller", "callee"))
    documents = ("caller-doc", "callee-doc")
    context = await register_documents(lab, phones, hass_admin_user, documents)
    tasks, session = [], None
    try:
        session, audio = await connect_pair(lab, phones, documents, context, tasks,
            caller_send=with_video, callee_send=with_video)
        leg = find_document_participant(session, "caller")
        port = document_audio_port(leg)
        lease = port.document
        video = document_video_port(leg)
        if with_video:
            assert video.direction == "sendrecv"
        await exchange_pcm(audio["caller"].socket, audio["callee"].socket, 1234)
        data = {"device_id": phones[0].device_id, "call_id": session.call_id,
                "expected_generation": session.generation, "media_client_id": documents[0]}

        async def change(action, **overrides):
            await lab.hass.services.async_call("voip_stack", action, {**data, **overrides},
                blocking=True, context=context)

        assert _account_state(lab.hass, "caller")["can_hold"]
        with pytest.raises(ServiceValidationError):
            await change("hold", expected_generation=session.generation + 1)
        with pytest.raises(ServiceValidationError):
            await change("hold", media_client_id="other-doc")
        await change("hold")
        await lab.hass.async_block_till_done()
        assert any(e.data.get("local_held") and e.data.get("can_resume") for e in events)
        if with_video:
            assert video.direction == "inactive"
        assert not port.can_send and not port.can_receive and lease.current
        assert not lease.send(bytes(port.input_format.nominal_frame_bytes))
        state = _account_state(lab.hass, "caller")
        assert state["can_resume"] and state["local_held"] and not state["can_hold"]
        waiting = _account_state(lab.hass, "callee")
        assert waiting["remote_held"] and not waiting["can_hold"] and not waiting["can_resume"]
        assert any(e.data.get("remote_held") and e.data.get("endpoint_id") == "callee" for e in events)
        # Only the waiting document should hear the 660 Hz cue.
        await hear_waiting_cue(audio["callee"].socket)
        assert audio["caller"].socket.frames.empty()
        await change("resume")
        assert not _account_state(lab.hass, "callee")["remote_held"]
        if with_video:
            assert video.direction == "sendrecv"
        assert port.can_send and port.can_receive and lease.current
        assert _account_state(lab.hass, "caller")["can_hold"]
        await exchange_pcm(audio["caller"].socket, audio["callee"].socket, 1234)
        await exchange_pcm(audio["callee"].socket, audio["caller"].socket, 2234)
    finally:
        disconnect()
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phones[0].device_id, "call_id": session.call_id}, blocking=True, context=context)
        await drain_tasks(tasks)


@pytest.mark.parametrize("hold_answer", ["inactive", "recvonly", "sendrecv"])
async def test_outgoing_sip_hold_uses_same_dialog_and_rejected_offer_is_inert(lab, hass_admin_user, hold_answer):
    from .native_document_test_inputs import begin_call, until, exchange_sip_pcm
    phone = PhoneEndpoint("browser", "browser", kind=EndpointKind.BROWSER,
        device_id="device-browser", availability="available", capabilities=frozenset({"audio"}))
    context = await register_documents(lab, (phone,), hass_admin_user, ("browser-doc",))
    tasks, session = [], None
    peer = lab.phones[0]
    try:
        session, document, command = await begin_call(lab, phone, "bedroom0",
            "browser-doc", context, tasks, receive_video=False)
        await command
        await until(lambda: session.state == "in_call")
        original = peer.invites[0]
        client = next(item.driver.client for item in session.legs.values() if item.endpoint_id == "bedroom0")
        await exchange_sip_pcm(lab, document.socket, client, peer)
        data = {"device_id": phone.device_id, "call_id": session.call_id,
                "expected_generation": session.generation, "media_client_id": "browser-doc"}

        async def change(action):
            await lab.hass.services.async_call("voip_stack", action, data, blocking=True, context=context)

        assert _account_state(lab.hass, "browser")["can_hold"]
        peer.final_status = 488
        with pytest.raises(ServiceValidationError, match="488"):
            await change("hold")
        assert not _account_state(lab.hass, "browser")["local_held"]
        peer.final_status = 200
        for action, direction in (("hold", "sendonly"), ("resume", "sendrecv")):
            peer.direction = hold_answer if action == "hold" else direction
            await change(action)
            offer = peer.invites[-1]
            assert offer.header("Call-ID") == original.header("Call-ID")
            assert f"a={direction}\r\n".encode() in offer.body
            assert _account_state(lab.hass, "browser")["local_held"] == (action == "hold")
            inactive = action == "hold" and hold_answer == "inactive"
            assert client.dialog.local_audio_direction == ("inactive" if inactive else direction)
            assert client.dialog.remote_audio_direction == (
                "inactive" if inactive else "recvonly" if action == "hold" else "sendrecv")
            if action == "hold" and not inactive:
                async with asyncio.timeout(2):
                    while True:
                        raw, _ = await peer.audio.get()
                        packet = rtp.parse_packet(raw)
                        samples = struct.unpack(f">{len(packet.payload) // 2}h", packet.payload)
                        if 1850 <= max(samples) <= 2100 and min(samples) <= -1850:
                            break
            if action == "hold":
                port = document_audio_port(find_document_participant(session, "browser"))
                assert not port.can_send and not port.can_receive
                assert not port.document.send(bytes(port.input_format.nominal_frame_bytes))
                refreshed = await client._send_session_refresh("INVITE")
                assert refreshed.status_code == 200 and session.live
                assert not port.can_send and not port.can_receive
        await exchange_sip_pcm(lab, document.socket, client, peer, level=8000, peer_level=4000)
    finally:
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phone.device_id, "call_id": session.call_id}, blocking=True, context=context)
        await drain_tasks(tasks)


async def refresh_held_call(lab, peer, listener, session, port):
    """Let the caller refresh its timer and move RTP while the card stays on hold."""
    from custom_components.voip_stack.core import sdp
    from .native_document_test_inputs import until
    from .test_sip_hold_monitor_ha import media_socket

    manager = lab.runtime.services.get("udp_listener")
    dialog = manager.dialog_owner(session.call_id).active_dialogs[session.call_id]
    audio = session.legs[session.call_id].media.audio
    assert dialog.session_timer.interval == 90 and not dialog.session_timer.local_refresher
    before = dialog.session_timer.expiration_notice_at
    if peer.encoding == "PCMA":
        _, answer = await peer.offer(listener, 10, "sendrecv", reject=True, extra_headers=_REMOTE_TIMER)
        assert answer.status_code == 488
        assert dialog.session_timer.expiration_notice_at == before
    with media_socket() as moved:
        target = moved.getsockname()[1]
        for sequence, method, offered, expected in (
            (12, "INVITE", "sendrecv", "sendonly"),
            (13, "UPDATE", "sendonly", "inactive"),
            (14, "UPDATE", "sendrecv", "sendonly"),
        ):
            _, answer = await peer.offer(listener, sequence, offered, method=method,
                extra_headers=_REMOTE_TIMER, audio_port=target)
            assert answer.status_code == 200
            assert answer.header("Session-Expires") == "90;refresher=uac"
            assert sdp.parse_sdp(answer.body)["direction"] == expected
            assert sdp.parse_sdp(answer.body)["media_port"] == audio.local_port
            await until(lambda: dialog.session_timer.expiration_notice_at > before)
            before = dialog.session_timer.expiration_notice_at
            assert dialog.invite.local_audio_direction == expected
            assert dialog.invite.remote_rtp_port == audio.contract.remote_rtp_port == target
            assert not audio.can_receive
            assert _account_state(lab.hass, "desk")["local_held"]
            assert not port.can_send and not port.can_receive
            assert not port.document.send(bytes(port.input_format.nominal_frame_bytes))
        decode = audioop.alaw2lin if peer.payload_type == 8 else audioop.ulaw2lin
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet(await lab.hass.loop.sock_recv(moved, 4096))
                samples = struct.unpack(f"<{len(packet.payload)}h", decode(packet.payload, 2))
                if 1800 <= max(samples) <= 2100 and min(samples) < -1800:
                    break


@pytest.mark.parametrize("audio_after_answer", [False, True])
@pytest.mark.parametrize("hold_answer,profile", [
    ("inactive", "RTP/AVP"), ("recvonly", "RTP/AVP"), ("sendrecv", "RTP/AVP"), ("sendrecv", "RTP/AVPF"),
])
async def test_incoming_sip_hold_keeps_the_caller_and_local_rtp_port(
        lab, hass_admin_user, hold_answer, profile, audio_after_answer):
    from homeassistant.config_entries import ConfigSubentry
    from custom_components.voip_stack.core import sip, sdp
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.presentation.browser_phone_data import _browser_phone_store
    from custom_components.voip_stack.ha.web.websocket_api import websocket_subscribe_account_state
    from .native_document_test_inputs import answer_call, ready_audio, until
    from .test_browser_media_projection_authority_ha import Connection
    from .test_sip_hold_monitor_ha import HoldPeer, media_socket

    class Caller(HoldPeer):
        def audio_sdp(self, port, frame_ms):
            body = super().audio_sdp(port, frame_ms)
            if profile == "RTP/AVPF":
                return body.replace("RTP/AVP", profile) + "a=rtcp-fb:0 nack\r\n"
            return body

        def datagram_received(self, raw, address):
            request = sip.parse_message(raw)
            if request.method != "INVITE":
                return super().datagram_received(raw, address)
            self.requests.append(request)
            direction = sdp.parse_sdp(request.body)["direction"]
            if direction == "sendonly":
                direction = hold_answer
            elif direction == "recvonly":
                # The caller holds us. Some phones still answer sendrecv.
                direction = "sendrecv" if hold_answer == "sendrecv" else "sendonly"
            # Our own offer may request feedback, but the PBX's re-INVITE
            # never offered NACK. Its answer cannot introduce that capability.
            answer = self.audio_sdp(self.old_port, 20).replace("a=sendrecv", f"a={direction}")
            answer = answer.replace("a=rtcp-fb:0 nack\r\n", "")
            headers = [(key, request.header(key)) for key in ("Via", "From", "To", "Call-ID", "CSeq")]
            headers.append(("Content-Type", "application/sdp"))
            self.transport.sendto(sip.build_response(200, "OK", headers, answer.encode()), address)

    document_id = "desk-document-hold"
    phone = PhoneEndpoint("desk", "Desk", username="desk", kind=EndpointKind.BROWSER,
        device_id="device-desk", availability="available", capabilities=frozenset({"audio"}))
    lab.runtime.endpoints.register(phone)
    lab.hass.config_entries.async_add_subentry(config_entry(lab.hass), ConfigSubentry(subentry_type="phone",
        title=phone.name, unique_id="phone:desk", data={"kind": "browser", "name": phone.name, "username": "desk"}))
    context = await register_documents(lab, (phone,), hass_admin_user, (document_id,))
    stream = Connection(hass_admin_user)
    tasks, session = [], None
    websocket_subscribe_account_state(lab.hass, stream, dict(id=1, endpoint_id="desk", media_client_id=document_id))
    sock = media_socket()
    port = sock.getsockname()[1]
    transport, peer = await lab.hass.loop.create_datagram_endpoint(
        lambda: Caller(port, port, 0, "PCMU" if profile == "RTP/AVPF" else "PCMA"), local_addr=("127.0.0.1", 0))
    listener = lab.runtime.transport_config["sip_port"]
    try:
        await peer.register(listener)
        invite = asyncio.create_task(peer.invite("desk", listener))
        tasks.append(invite)
        await until(lambda: _browser_phone_store(lab.hass, "desk").get("state") in {"ringing", "incoming"}, command=invite)
        session = lab.calls.get_session(_browser_phone_store(lab.hass, "desk")["call_id"])
        assert not stream.events[-1][1]["can_hold"]
        if not audio_after_answer:
            document = await answer_call(lab, session, phone, document_id, context, tasks, accept_video=False)
            assert await invite == session.call_id
            await lab.hass.async_block_till_done()
            assert stream.events[-1][1]["can_hold"]
        else:
            # SIP may complete the answer before the browser opens its audio socket.
            await lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": phone.device_id, "call_id": session.call_id, "media_client_id": document_id,
                "send_video": False, "accept_video": False}, blocking=True, context=context)
            assert await invite == session.call_id
            await lab.hass.async_block_till_done()
            assert stream.events[-1][1]["state"] == "in_call"
            assert not stream.events[-1][1]["owns_media"]
            assert not stream.events[-1][1]["can_hold"]
            # No state query, presence heartbeat or subsequent SIP event should
            # be required for the document to learn it can now hold the call.
            async with asyncio.timeout(1):
                document = await ready_audio(lab, "desk", document_id, tasks, call_id=session.call_id)
                await until(lambda: stream.events[-1][1]["can_hold"])
                assert stream.events[-1][1]["owns_media"]
                await lab.hass.services.async_call("voip_stack", "hold", {
                    "device_id": phone.device_id, "call_id": session.call_id, "media_client_id": document_id,
                    "expected_generation": session.generation}, blocking=True, context=context)
                await until(lambda: stream.events[-1][1]["can_resume"])
            await lab.hass.services.async_call("voip_stack", "resume", {"device_id": phone.device_id},
                blocking=True, context=context)
        initial = sdp.parse_sdp(peer.initial_answer.body)
        assert f"m=audio {initial['media_port']} {profile} {peer.payload_type}\r\n".encode() in peer.initial_answer.body
        assert b"a=rtcp-fb:" not in peer.initial_answer.body
        _, answer = await peer.offer(listener, 3, "sendonly")
        assert answer.status_code == 200
        state = _account_state(lab.hass, "desk")
        assert not state["can_resume"] and not state["can_hold"] and not state["local_held"]
        await hear_waiting_cue(document.socket)
        _, answer = await peer.offer(listener, 4, "sendrecv", extra_headers=_REMOTE_TIMER)
        assert answer.status_code == 200
        for action, direction in (("hold", "sendonly"), ("resume", "sendrecv")):
            await lab.hass.services.async_call("voip_stack", action, {"device_id": phone.device_id},
                blocking=True, context=context)
            offer = next(req for req in reversed(peer.requests) if req.method == "INVITE")
            assert offer.header("Call-ID") == session.call_id
            assert sdp.parse_sdp(offer.body)["media_port"] == initial["media_port"]
            assert sdp.parse_sdp(offer.body)["direction"] == direction
            assert _account_state(lab.hass, "desk")["local_held"] == (action == "hold")
            assert f"m=audio {initial['media_port']} {profile} ".encode() in offer.body
            contract = lab.runtime.services.get("udp_listener").invite_for_call(session.call_id)
            inactive = action == "hold" and hold_answer == "inactive"
            assert contract.local_audio_direction == ("inactive" if inactive else direction)
            assert contract.remote_audio_direction == (
                "inactive" if inactive else "recvonly" if action == "hold" else "sendrecv")
            if action == "hold":
                port = document_audio_port(find_document_participant(session, "desk"))
                assert not port.can_send and not port.can_receive
                assert not port.document.send(bytes(port.input_format.nominal_frame_bytes))
                owner = lab.runtime.services.get("udp_listener").dialog_owner(session.call_id)
                refreshed = await owner._send_session_refresh(
                    session.call_id, owner.active_dialogs[session.call_id], "INVITE")
                assert refreshed.status_code == 200 and session.live
                assert not port.can_send and not port.can_receive
                await refresh_held_call(lab, peer, listener, session, port)
            else:
                assert port.can_send and port.can_receive
        # The caller holds and resumes. Our refresh must follow both changes.
        for sequence, offered, local in ((20, "sendonly", "recvonly"), (21, "sendrecv", "sendrecv")):
            _, answer = await peer.offer(listener, sequence, offered)
            assert answer.status_code == 200
            refreshed = await owner._send_session_refresh(
                session.call_id, owner.active_dialogs[session.call_id], "INVITE")
            assert refreshed.status_code == 200 and session.live
            assert owner.active_dialogs[session.call_id].invite.local_audio_direction == local
    finally:
        for unsubscribe in stream.subscriptions.values():
            unsubscribe()
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phone.device_id, "call_id": session.call_id}, blocking=True, context=context)
        transport.close()
        sock.close()
        await drain_tasks(tasks)


@pytest.mark.parametrize("role", ["UAC", "UAS"])
async def test_remote_video_refresh_keeps_the_document_private_until_resume(lab, monkeypatch, hass_admin_user, role):
    from custom_components.voip_stack.core import sdp
    from .retained_video_peer import retained_document_call, remote_video_offer
    from .test_bridge_video_framerate_wire_ha import _jpeg_frame
    from .test_retained_browser_video_handoff_ha import verify_browser_picture, verify_remote_picture

    async with retained_document_call(lab, monkeypatch, hass_admin_user, role=role) as state:
        data = {"device_id": state.endpoint.device_id, "call_id": state.call_id,
                "media_client_id": state.document_id}
        session = lab.calls.get_session(state.call_id)
        leg = find_document_participant(session, state.endpoint.endpoint_id)
        await verify_browser_picture(state)
        await verify_remote_picture(state)
        await lab.hass.services.async_call("voip_stack", "hold", data, blocking=True, context=state.context)
        response = await remote_video_offer(state, monkeypatch, enabled=True, sequence=57)
        assert response.status_code == 200
        assert sdp.parse_sdp(response.body)["direction"] == "sendonly"
        video = sdp.parse_video_sdp(response.body)
        assert video["media_port"] == state.source_leg.media.video.local_port > 0
        assert video["direction"] == state.video.port.direction == "inactive"
        frame = struct.pack("!BBI", 1, 1, 90000) + await _jpeg_frame((8, 8))
        assert state.video.port.document.current
        assert not state.video.port.document.send(frame)
        assert not state.video.port.emit(frame)
        assert leg.accepted_media.local_hold_requested
        assert not document_audio_port(leg).can_send and not document_audio_port(leg).can_receive
        await lab.hass.services.async_call("voip_stack", "resume", data, blocking=True, context=state.context)
        await verify_browser_picture(state)
        await verify_remote_picture(state)


@pytest.mark.parametrize("echo_sendrecv", [False, True])
async def test_sip_video_hold_resumes_receive_only_without_enabling_camera(lab, hass_admin_user, monkeypatch, echo_sendrecv):
    from custom_components.voip_stack.core import sdp
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from .native_document_test_inputs import begin_call, until

    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: False})
    phone = PhoneEndpoint("desk", "Desk", username="desk", kind=EndpointKind.BROWSER,
        device_id="device-desk", availability="available", capabilities=frozenset({"audio", "video"}))
    context = await register_documents(lab, (phone,), hass_admin_user, ("desk-doc",))
    peer = lab.phones[0]

    def answer():
        request = peer.last_request
        audio = next(fmt for fmt in sdp.offered_pcm_formats(request.body)
            if fmt.encoding == "L16" and fmt.sample_rate == 16000)
        video = sdp.offered_video_formats(request.body)[0]
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1", peer.rtp_socket.getsockname()[1],
            audio, audio, remote_sdp=request.body, video_port=35002, video_format=video,
            video_direction=sdp.local_direction_for_remote(sdp.parse_video_sdp(request.body)["direction"]))
        if echo_sendrecv and sdp.parse_sdp(request.body)["direction"] == "sendonly":
            body = body.replace("a=inactive", "a=sendrecv").replace("a=recvonly", "a=sendrecv")
        peer.respond(request, peer.remote, 200, body.encode())
        peer.answered.set()

    monkeypatch.setattr(peer, "answer", answer)
    tasks, session = [], None
    try:
        session, _, command = await begin_call(lab, phone, "bedroom0", "desk-doc", context, tasks, receive_video=True)
        await command
        await until(lambda: session.state == "in_call")
        connection = lab.calls.resource_for(session.call_id, "relay")
        await connection.video_upgrade.wait()
        client = next(item.driver.client for item in session.legs.values() if item.endpoint_id == "bedroom0")
        assert client.dialog.local_video_direction == "recvonly"
        original_port = client.dialog.local_video_rtp_port
        for action, direction in (("hold", "inactive"), ("resume", "recvonly")):
            await lab.hass.services.async_call("voip_stack", action, {"device_id": phone.device_id},
                blocking=True, context=context)
            assert client.dialog.local_video_direction == direction
            assert client.dialog.local_video_rtp_port == original_port
            assert sdp.parse_video_sdp(peer.invites[-1].body)["direction"] == direction
    finally:
        if session is not None and session.live:
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": phone.device_id, "call_id": session.call_id}, blocking=True, context=context)
        await drain_tasks(tasks)
