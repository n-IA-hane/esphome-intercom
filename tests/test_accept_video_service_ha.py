"""The public answer action commits receive-video choice with the answer owner."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_video_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import struct

import pytest
from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint, EndpointKind
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
from custom_components.voip_stack.ha.presentation.browser_phone_data import _ha_softphone_store
from tests.test_automation_originate_ha import lab as lab
from tests.test_trunk_calls_ha import sip_test_account
from .native_document_test_inputs import (register_documents, connect_pair, answer_call, ready_audio,
    drain_tasks, exchange_pcm, until)

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("accept,send", [(False, True), (True, False), (True, True)])
async def test_public_browser_answer_commits_receive_video_independently_of_camera(lab, hass_admin_user, accept, send):
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    caller = PhoneEndpoint(endpoint_id="browser:video-caller", device_id="browser-video-caller",
        name="Video caller", kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "video", "dtmf"}))
    callee = PhoneEndpoint(endpoint_id="browser:video-callee", device_id="browser-video-callee",
        name="Video callee", kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "video", "dtmf"}))
    context = await register_documents(lab, (caller, callee), hass_admin_user,
        ("browser-caller-owner", "browser-answer-owner"))
    tasks, session = [], None
    try:
        session, _audio = await connect_pair(lab, (caller, callee),
            ("browser-caller-owner", "browser-answer-owner"), context, tasks,
            caller_send=True, callee_send=send, callee_accept=accept)
        await until(lambda: all(document_video_port(find_document_participant(session, phone.endpoint_id)) is not None
            for phone in (caller, callee)))
        caller_leg, callee_leg = (find_document_participant(session, phone.endpoint_id) for phone in (caller, callee))
        assert document_video_port(caller_leg).document_can_send is accept
        assert document_video_port(callee_leg).document_can_send is (accept and send)
        assert callee_leg.media_client_id == "browser-answer-owner"
        assert _ha_softphone_store(lab.hass, callee.endpoint_id)["video_direction"] == (
            "inactive" if not accept else "sendrecv" if send else "recvonly")
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if session is not None and session.live:
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await drain_tasks(tasks)


@pytest.mark.parametrize("accept,send", [(False, True), (True, False), (True, True)])
@pytest.mark.parametrize("camera_allowed", [True, False])
async def test_public_sip_browser_answer_declares_atomic_video_choice_on_udp(lab, monkeypatch, hass_admin_user, accept, send, camera_allowed):
    import asyncio
    import socket
    import re
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.ha.sip import invite_router
    from custom_components.voip_stack.ha.directory import peer_snapshot
    from custom_components.voip_stack.core import rtp, sdp
    from custom_components.voip_stack.core.audio_format import AudioFormat
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
    from tests.test_udp_outbound_flow_ha import reserve_udp_tcp_sockets

    await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    udp, tcp = reserve_udp_tcp_sockets()
    with udp, tcp:
        listener_port = udp.getsockname()[1]
    lab.runtime.transport_config.update(sip_port=listener_port,
        **{CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: camera_allowed})
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(peer_snapshot, "async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr("custom_components.voip_stack.ha.composition.conference_ringing.roster_from_peers", lambda *_args: lab.roster)
    monkeypatch.setattr(invite_router, "_roster_from_peers", lambda *_args: lab.roster)
    browser = PhoneEndpoint(endpoint_id="browser:udp-answer", device_id="browser-udp-answer",
        name="UDP browser", kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "video", "dtmf"}))
    context = await register_documents(lab, (browser,), hass_admin_user, ("udp-answer-owner",))
    lab.roster[:] = await async_refresh_directory(lab.hass)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(lab.roster)})
    assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
    lab.calls = lab.runtime.sip
    source = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    source.bind(("127.0.0.2", 0))
    source.setblocking(False)
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Independent SIP camera",
        username=account.username, password=account.password,
        local_sip_port=0, local_rtp_port=35000, supported_formats=[AudioFormat(16000, frame_ms=20)],
        local_video_rtp_port=source.getsockname()[1],
        video_formats=(sdp.RtpVideoFormat(payload_type=26, encoding="JPEG", max_framerate=15),))
    answers, tasks = [], []
    read_response = caller._read_response

    async def observe_response(*args, **kwargs):
        response = await read_response(*args, **kwargs)
        if response is not None:
            message, _address = response
            if message.status_code == 200 and message.header("CSeq").endswith(" INVITE"):
                answers.append(message.body)
        return response

    monkeypatch.setattr(caller, "_read_response", observe_response)
    try:
        result = await caller.invite(target=browser.sip_uri_user, remote_host="127.0.0.1",
            remote_sip_port=listener_port, timeout=3)
        assert result == "ringing"
        call_id = caller.dialog_ids.call_id
        assert not _ha_softphone_store(lab.hass, browser.endpoint_id).get("send_video", False)
        command = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": browser.device_id, "call_id": call_id,
            "media_client_id": "udp-answer-owner", "accept_video": accept, "send_video": send,
        }, blocking=True, context=context))
        tasks.append(command)
        await ready_audio(lab, browser.endpoint_id, "udp-answer-owner", tasks,
            call_id=call_id, command=command)
        await command
        assert await caller.wait_for_final(timeout=3) == "in_call"
        answer = answers[-1]
        assert answer.count(b"m=") == 2
        assert caller.dialog.send_format.sample_rate == caller.dialog.recv_format.sample_rate == 16000
        media = browser_media_descriptor(lab.calls, call_id, browser.endpoint_id, document_id="udp-answer-owner")
        from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
        from custom_components.voip_stack.ha.web.video_ws_view import _active_video_session
        snapshot = _ha_softphone_state(lab.hass, browser.endpoint_id)
        assert snapshot["send_video"] is False, "A per-call answer never persists the camera preference"
        camera_sends = bool(accept and send and camera_allowed)
        assert media["camera_send_authorized"] is camera_sends
        if accept:
            await until(lambda: _active_video_session(lab.hass, browser.endpoint_id, document_id="udp-answer-owner", call_id=call_id) is not None)
        video_session = _active_video_session(lab.hass, browser.endpoint_id, document_id="udp-answer-owner", call_id=call_id)
        if accept:
            assert video_session is not None
            assert media["native_video"].send_camera is camera_sends
            assert video_session.port.document_can_send is camera_sends
        else:
            assert video_session is None
        video_port = int(re.search(rb"m=video (\d+) ", answer)[1])
        assert video_port > 0 if accept else video_port == 0
        if accept:
            assert sdp.parse_video_sdp(answer)["direction"] == ("sendrecv" if camera_sends else "recvonly")
        assert media["video_direction"] == ("inactive" if not accept else "sendrecv" if camera_sends else "recvonly")
        assert media["media_client_id"] == "udp-answer-owner"
        if accept:
            # The first media packet reaches the socket reserved by the answer
            # transaction before a browser WebSocket claims that same owner.
            packet = rtp.RtpPacket(payload_type=26, sequence=41, timestamp=90000,
                ssrc=0x12345678, marker=True, payload=b"first-video-datagram")
            raw = rtp.build_packet(packet)
            await lab.hass.loop.sock_sendto(source, raw, ("127.0.0.1", video_port))
            component = media["native_video"].component
            await until(lambda: component.counters["video_rtp_rx_packets"] == 1)
            assert component.stream.rtp_socket.getsockname()[1] == video_port
            assert component.counters["video_rtp_rx_bytes"] == len(raw)
    finally:
        await caller.close()
        if caller.dialog_ids.call_id in lab.calls.sessions:
            await lab.calls.request_termination(caller.dialog_ids.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
        await drain_tasks(tasks)
        source.close()
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize(
    "caller_send,callee_send,caller_video,callee_video,allow_camera,directions,negotiated",
    [
        (False, True, True, True, True, ("recvonly", "sendonly"), True),
        (True, False, True, True, True, ("sendonly", "recvonly"), True),
        (False, False, True, True, True, ("inactive", "inactive"), True),
        (False, True, False, True, True, ("inactive", "inactive"), False),
        (True, True, True, False, True, ("inactive", "inactive"), False),
        (True, True, True, True, False, ("inactive", "inactive"), True),
    ],
)
async def test_dashboard_camera_off_receives_casa_camera_on_after_public_answer(
    lab, hass_admin_user, caller_send, callee_send, caller_video, callee_video, allow_camera, directions, negotiated,
):
    """The public call/answer commits independent camera and receive permissions."""
    from custom_components.voip_stack.drivers.ws.runtime import MediaWebSocketOwner
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: allow_camera})
    phones = tuple(PhoneEndpoint(endpoint_id="browser:" + name, device_id=name, name=name,
        kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf"} | ({"video"} if video else set())))
        for name, video in (("dashboard-rx", caller_video), ("casa-tx", callee_video)))
    document_ids = ("dashboard-media-owner", "casa-media-owner")
    context = await register_documents(lab, phones, hass_admin_user, document_ids)
    tasks, leases, session = [], [], None
    try:
        session, audio = await connect_pair(lab, phones, document_ids, context, tasks,
            caller_send=caller_send, callee_send=callee_send)
        await until(lambda: all(document_video_port(find_document_participant(session, phone.endpoint_id)) is not None
            for phone in phones))
        await exchange_pcm(audio[phones[0].endpoint_id].socket, audio[phones[1].endpoint_id].socket, 2345)
        ports = tuple(document_video_port(find_document_participant(session, phone.endpoint_id)) for phone in phones)
        for phone, document_id, port, direction in zip(phones, document_ids, ports, directions, strict=True):
            descriptor = browser_media_descriptor(lab.calls, session.call_id, phone.endpoint_id, document_id=document_id)
            assert descriptor["video_negotiated"] is negotiated
            assert port.direction == direction
            assert _ha_softphone_store(lab.hass, phone.endpoint_id)["video_direction"] == direction
            owner = MediaWebSocketOwner(websocket=object(), client_id=document_id, user_id=context.user_id)
            leases.append(port.acquire_document(owner, is_current=find_document_participant(session, phone.endpoint_id).driver.current))
        for index, direction in enumerate(directions):
            packet = struct.pack("!BBI", 1, 1, 1000000) + (b"dashboard-camera-frame" if index == 0 else b"casa-camera-frame")
            if direction in ("sendonly", "sendrecv"):
                assert leases[index].send(packet)
                assert await asyncio.wait_for(leases[1-index].receive(), 1) == packet
            else:
                suppressed = ports[index].suppressed_frames
                assert not leases[index].send(packet)
                assert ports[index].suppressed_frames == suppressed + 1
                assert leases[1-index].frames.empty()
        if negotiated and allow_camera and not caller_send and not callee_send:
            from custom_components.voip_stack.ha.services.softphone_video_intent import async_apply_send_video_intent
            assert await async_apply_send_video_intent(lab.hass, phones[1].endpoint_id, True)
            assert tuple(port.direction for port in ports) == ("recvonly", "sendonly")
            assert await async_apply_send_video_intent(lab.hass, phones[1].endpoint_id, False)
            assert all(port.direction == "inactive" for port in ports)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        for lease in leases:
            lease.release()
        if session is not None and session.live:
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await drain_tasks(tasks)


async def test_stale_card_park_identity_cannot_select_the_phones_replacement_call(lab, hass_admin_user):
    """The actual HA service rejects an old card payload before parking current B."""
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from custom_components.voip_stack.ha.configuration.store import config_entry

    entry = config_entry(lab.hass)
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data,
        "parking": {**entry.data["parking"], "enabled": True}})
    caller = PhoneEndpoint(endpoint_id="browser:park-owner", device_id="park-owner-device",
        name="Park owner", kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf"}))
    peer = PhoneEndpoint(endpoint_id="browser:park-peer", device_id="park-peer-device",
        name="Park peer", kind=EndpointKind.BROWSER, availability="available", capabilities=frozenset({"audio", "dtmf"}))
    for phone in (caller, peer):
        lab.runtime.endpoints.register(phone)
    directory = await async_refresh_directory(lab.hass)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(directory)})
    context = await register_documents(lab, (caller, peer), hass_admin_user, ("park-owner", "park-peer"))
    tasks = []

    async def originate():
        session, _audio = await connect_pair(lab, (caller, peer), ("park-owner", "park-peer"), context, tasks)
        return session

    try:
        first = await originate()
        old_payload = {"device_id": caller.device_id, "call_id": first.call_id,
                       "expected_generation": first.generation}
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": caller.device_id, "call_id": first.call_id}, blocking=True, context=context)
        import asyncio
        async with asyncio.timeout(2):
            while lab.calls.get_session(first.call_id) is not None or _ha_softphone_store(lab.hass, caller.endpoint_id)["state"] != "idle":
                await asyncio.sleep(.01)
        second = await originate()
        before = (second.control, second.participants, tuple(second.legs.values()),
            lab.calls.resource_for(second.call_id, "relay"))
        with pytest.raises(ServiceValidationError, match="generation"):
            await lab.hass.services.async_call("voip_stack", "hangup", {
                "device_id": caller.device_id, "call_id": second.call_id,
                "expected_generation": second.generation + 1}, blocking=True, context=context)
        with pytest.raises(ServiceValidationError, match="does not own"):
            await lab.hass.services.async_call("voip_stack", "park", old_payload, blocking=True, context=context)
        with pytest.raises(ServiceValidationError, match="generation"):
            await lab.hass.services.async_call("voip_stack", "park", {
                "device_id": caller.device_id, "call_id": second.call_id,
                "expected_generation": second.generation + 1}, blocking=True, context=context)
        assert lab.calls.get_session(second.call_id) is second and second.live
        assert (second.control, second.participants, tuple(second.legs.values()),
            lab.calls.resource_for(second.call_id, "relay")) == before
        assert lab.runtime.endpoints.require(caller.endpoint_id).active_call_id == second.call_id
        assert second.control.application is None and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await drain_tasks(tasks)
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


async def test_camera_intent_native_dto_keeps_in_call_sequence_on_rejection(lab, hass_admin_user):
    """Call occurrence sequence does not acknowledge same-state camera transactions."""
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _ha_softphone_state
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
    from custom_components.voip_stack.pbx.plan.roster import dump_roster_json
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import record_browser_media_observation

    phones = [PhoneEndpoint(endpoint_id=f"browser:camera-seq-{side}", device_id=f"camera-seq-{side}",
        name=f"Camera sequence {side}", kind=EndpointKind.BROWSER, availability="available",
        capabilities=frozenset({"audio", "dtmf"})) for side in ("a", "b")]
    for phone in phones:
        lab.runtime.endpoints.register(phone)
    directory = await async_refresh_directory(lab.hass)
    lab.hass.states.async_set("sensor.voip_phonebook", "ready", {"roster_json": dump_roster_json(directory)})
    context = await register_documents(lab, phones, hass_admin_user, ("sequence-a", "sequence-b"))
    tasks = []
    call_id = ""
    try:
        session, _audio = await connect_pair(lab, phones, ("sequence-a", "sequence-b"), context, tasks)
        call_id = session.call_id
        before = _ha_softphone_state(lab.hass, phones[0].endpoint_id)
        assert before["state"] == "in_call" and before["sequence"] > 0
        session = lab.calls.get_session(call_id)
        participant = find_document_participant(session, phones[0].endpoint_id)
        control = session.control
        for accepted, reason in ((True, "sip_488"), (False, "video_rejected")):
            assert record_browser_media_observation(lab.calls, session, phones[0].endpoint_id,
                method="LOCAL_VIDEO_INTENT", video_requested=True,
                accepted=accepted, failure_detail=reason)
            after = _ha_softphone_state(lab.hass, phones[0].endpoint_id)
            assert after["state"] == before["state"]
            assert after["sequence"] == before["sequence"]
            assert after["revision"] == before["revision"]
            assert after["video_requested"] and after["video_failure_reason"] == reason
            assert participant.media_observation.failure_detail == reason
            assert participant.media_observation.revision == 1
            assert session.control is control and session.termination_intent is None
    finally:
        if call_id:
            await lab.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await drain_tasks(tasks)
