"""Outgoing browser calls keep their session while a SIP destination is replaced."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import logging
import re
import socket as socket
import struct
from functools import partial
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import Context, ServiceCall

from custom_components.voip_stack import call_forwarder, softphone_originate
from custom_components.voip_stack.endpoint_dialing import EndpointDialer
from custom_components.voip_stack.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.local_softphone_runtime import (
    async_setup_local_softphone_bridge, async_shutdown_local_softphone_bridge,
)
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry, dump_roster_json
from custom_components.voip_stack.sip_runtime import enable_reused_tcp_connection, uri_transport
from custom_components.voip_stack.core import rtp

from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


@pytest.fixture
async def browser_lab(lab, monkeypatch):
    for name in ("bedroom0", "bedroom1"):
        lab.runtime.endpoints.update(name, availability="available")
    for name in ("browser", "kitchen"):
        lab.runtime.endpoints.register(PhoneEndpoint(
            endpoint_id=name, name=name, device_id=f"device-{name}", kind=EndpointKind.BROWSER,
            availability="available", capabilities=frozenset({"audio", "dtmf"}),
        ))
        lab.roster.append(RosterEntry(name, metadata={"local_ha": True, "endpoint_id": name}))
    lab.hass.states.async_set("sensor.voip_phonebook", "4", {"roster_json": dump_roster_json(lab.roster)})
    lab.runtime.directory.replace(lab.roster)
    monkeypatch.setattr(softphone_originate, "_ha_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(softphone_originate, "_resolve_target_device", AsyncMock(return_value=None))
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: lab.roster)
    resolver = EndpointRouteResolver(hass=lab.hass, local_ip="127.0.0.1", sip_port=5099)
    dialer = EndpointDialer(lab.hass, "127.0.0.1", lab.runtime.transport_config,
                           resolver, uri_transport, enable_reused_tcp_connection)
    lab.forward = call_forwarder.ForwardRuntime(
        hass=lab.hass, config=lab.runtime.transport_config, local_ip="127.0.0.1",
        route_resolver=resolver, browser_leg_for_member=dialer.browser_leg_for_member,
        defer_invite_to_softphone=Mock(side_effect=AssertionError("No inbound SIP response for a browser source")),
        prepare_outbound_leg=dialer.prepare_outbound_leg,
        publish_pending_ringing=Mock(), start_local_assist_bridge=AsyncMock(),
    )
    lab.calls.forward_call = partial(call_forwarder.async_forward_existing_call, lab.forward)
    lab.bridge = async_setup_local_softphone_bridge(lab.hass)
    yield lab
    async_shutdown_local_softphone_bridge(lab.hass)


async def originate(lab, *, send_video=False):
    endpoint = lab.runtime.endpoints.get("browser")
    await softphone_originate.async_originate_browser_call(
        ServiceCall(lab.hass, "voip_stack", "call", {
            "destination": "bedroom0", "device_id": endpoint.device_id, "media_client_id": "browser-owner",
            "send_video": send_video,
        }, context=Context()), endpoint_id=endpoint.endpoint_id, browser_endpoint=endpoint,
    )
    return lab.calls.get_session(lab.phones[0].invites[0].header("Call-ID"))


@pytest.mark.parametrize("destination", ["kitchen", "bedroom0"])
async def test_originate_response_keeps_operation_identity_when_card_cache_is_stale(
    browser_lab, monkeypatch, destination,
):
    from custom_components.voip_stack import phone_control

    lab = browser_lab
    native = phone_control.async_originate_browser_call
    completed = []

    async def delayed_render(*args, **kwargs):
        result = await native(*args, **kwargs)
        endpoint = lab.runtime.endpoints.require("browser")
        session = lab.calls.control_session(endpoint.active_call_id)
        participant = session.browser_participant(endpoint.endpoint_id)
        completed.append((session, participant.state))
        # A stale card render is permitted; it must not replace the identity
        # and outcome returned by the completed PBX operation.
        lab.runtime.softphones[endpoint.endpoint_id].update(
            call_id="unrelated-old-call", state="held")
        return result

    monkeypatch.setattr(phone_control, "async_originate_browser_call", delayed_render)
    try:
        response = await lab.hass.services.async_call("voip_stack", "call", {
            "device_id": "device-browser", "destination": destination,
            "media_client_id": "browser-owner",
        }, blocking=True, return_response=True)
        session, state = completed[0]
        assert response["call"]["call_id"] == session.call_id
        assert response["call"]["state"] == state
        assert lab.calls.control_session(session.call_id) is session
        assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
    finally:
        for session, _state in completed:
            await lab.calls.terminate_call_wait(session.call_id,
                intent=TerminationIntent.from_external("test_done"))


@pytest.mark.parametrize("destination", ["Wakeup-Caller", "kitchen", "bedroom1"])
@pytest.mark.parametrize("late_answer", [False, True])
async def test_outgoing_browser_forward_preserves_caller_and_closes_old_sip_leg(browser_lab, destination, late_answer):
    from custom_components.voip_stack.automation_call import automation_call
    from custom_components.voip_stack.phone_control import CallControlRequest, PhoneOperation

    lab = browser_lab
    first = lab.phones[0]
    first.auto_answer = False
    first.answer_on_cancel = late_answer
    session = await originate(lab)
    token = session.token
    assert session.state == "remote_ringing"
    assert session.owner == "ha_softphone"
    assert session.metadata.get("source_endpoint_id") == "browser"
    assert lab.calls.event_context(session.call_id).state == "remote_ringing"
    await lab.calls.forward_call(call_id=session.call_id, destination=destination, on_failure="terminate")
    task = lab.calls.task_for(session.call_id, "forward")
    if task is not None:
        async with asyncio.timeout(4):
            await task
    assert session.live
    assert session.token == token
    if destination == "Wakeup-Caller":
        app = automation_call(lab.hass, session.call_id)
        assert app is not None and app.local_source.outgoing
        # Selecting application policy keeps the old ringing UAC until the
        # actual prepared application and its first-packet flush commit.
        assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
        await app.answer()
        assert app.answered
    async with asyncio.timeout(3):
        while not any(request.method == "CANCEL" for request in first.requests):
            await asyncio.sleep(.005)
        if late_answer:
            await first.bye.wait()
    assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
    assert lab.runtime.endpoints.require("bedroom0").active_call_id == ""
    assert lab.calls.sip_client_for(first.invites[0].header("Call-ID")) is None
    if destination == "kitchen":
        assert lab.bridge.get_call(session.call_id).callee_endpoint_id == "kitchen"
    elif destination == "bedroom1":
        assert len(lab.phones[1].invites) == 1
        assert session.state == "in_call"
        descriptor = lab.calls.resource_for(session.call_id, "softphone_media")
        from aiohttp import WSMsgType
        from types import SimpleNamespace
        from custom_components.voip_stack import audio_ws
        from custom_components.voip_stack.core.audio_format import parse_audio_format_token
        from .test_retained_browser_video_handoff_ha import attach_recipient_audio
        state = SimpleNamespace(lab=lab, call_id=session.call_id, tasks=[])
        audio, browser = await attach_recipient_audio(state,
            lab.runtime.endpoints.require("browser"), client_id="browser-owner")
        connection = lab.calls.resource_for(session.call_id, "relay")
        assert connection.audio_leg is audio.audio_leg
        assert descriptor["audio_leg"] is audio.audio_leg
        destination_client = lab.calls.sip_client_for(lab.calls.bridge_link_for(session.call_id))
        owner = lab.calls.get_leg_media(session.call_id, destination_client.dialog_ids.call_id)
        assert owner.audio is audio.audio_leg
        try:
            # Browser microphone PCM crosses the real AudioWS consumer and
            # reaches the independent phone's UDP receiver.
            capture = parse_audio_format_token(browser.json[0]["tx_format"])
            frame = audio_ws.encode_audio_frame(struct.pack("<h", 1000) * (capture.nominal_frame_bytes // 2))
            peer = lab.phones[1]
            while not peer.audio.empty():
                peer.audio.get_nowait()
            for _ in range(round(120 / capture.frame_ms)):
                browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=frame))
                await asyncio.sleep(capture.frame_ms / 1000)
            async with asyncio.timeout(2):
                while True:
                    packet = rtp.parse_packet((await peer.audio.get())[0])
                    assert packet.payload_type == peer.payload_type
                    samples = struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)
                    if samples and min(samples[-64:]) >= 950:
                        break
            destination_port = int(re.search(rb"m=audio (\d+)", peer.invites[0].body)[1])
            assert destination_port == audio.audio_leg.local_port
            for index in range(8):
                reverse = rtp.build_packet(rtp.RtpPacket(peer.payload_type, index, index * 320, 2002,
                    struct.pack("!h", 5000) * 320))
                await lab.hass.loop.sock_sendto(peer.rtp_socket, reverse, ("127.0.0.1", destination_port))
                await asyncio.sleep(.02)
            async with asyncio.timeout(2):
                while True:
                    returned = audio_ws.decode_audio_frame(await browser.audio.get())
                    samples = struct.unpack(f"<{len(returned) // 2}h", returned)
                    if samples and min(samples[-64:]) >= 4900:
                        break
            assert not owner.closed and not audio.audio_leg.stream.lease.released
        finally:
            browser.force_close()
            await asyncio.wait_for(asyncio.gather(*state.tasks), 2)
    await lab.runtime.phones.control(
        ServiceCall(lab.hass, "voip_stack", "hangup", {"device_id": "device-browser", "call_id": session.call_id}),
        PhoneOperation.HANGUP, CallControlRequest(call_id=session.call_id),
    )
    barrier = lab.calls.request_termination(session.call_id, TerminationIntent.from_external("test_done"))
    if barrier is not None:
        await barrier
    assert not session.live
    assert not lab.calls.sessions
    assert all(not phone.active_call_id for phone in lab.runtime.endpoints.endpoints)


async def test_two_no_answer_destinations_then_automation_keep_the_browser_caller(browser_lab):
    from homeassistant.core import callback
    from custom_components.voip_stack.automation_call import automation_call
    from custom_components.voip_stack.phone_policy import PhonePolicy
    from custom_components.voip_stack.websocket_api import CALL_EVENT

    lab = browser_lab
    for index, target in ((0, "bedroom1"), (1, "Wakeup-Caller")):
        lab.phones[index].auto_answer = False
        lab.runtime.endpoints.update(f"bedroom{index}", policy=PhonePolicy.from_data({
            "ringing_timeout": 1, "no_answer": {"kind": "contact", "target": target},
        }))
    ready = asyncio.Event()

    @callback
    def observe(event):
        if event.data.get("event_type") == "automation_requested":
            ready.set()

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        session = await originate(lab)
        token = session.token
        async with asyncio.timeout(5):
            await ready.wait()
        app = automation_call(lab.hass, session.call_id)
        assert app is not None
        assert app.session.token == token
        assert app.session.live
        for phone in lab.phones:
            assert len(phone.invites) == 1
        await app.answer()
        async with asyncio.timeout(3):
            while not all(any(request.method == "CANCEL" for request in phone.requests)
                          for phone in lab.phones):
                await asyncio.sleep(.005)
        assert app.media is not None
        assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
        await lab.calls.request_termination(session.call_id, TerminationIntent.from_external("test_done"))
        assert not lab.calls.sessions
    finally:
        unsubscribe()


async def test_answer_during_forward_resolution_keeps_original_browser_call(browser_lab, monkeypatch):
    from homeassistant.core import callback
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.websocket_api import CALL_EVENT

    lab = browser_lab
    first = lab.phones[0]
    first.auto_answer = False
    session = await originate(lab)
    original = lab.calls.sip_client_for(session.call_id)
    answered = asyncio.Event()

    @callback
    def observe(event):
        if event.data.get("call_id") == session.call_id and event.data.get("state") == "in_call":
            answered.set()

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, observe)

    async def peers(_hass):
        first.answer()
        async with asyncio.timeout(2):
            await answered.wait()
        return []

    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", peers)
    try:
        with pytest.raises(ServiceValidationError, match="already answered"):
            await lab.calls.forward_call(call_id=session.call_id, destination="bedroom1", on_failure="terminate")
        assert session.live and session.owner == "ha_softphone"
        assert lab.calls.sip_client_for(session.call_id) is original
        assert lab.calls.artifact_for(session.call_id, "pending_invite") is None
        assert lab.calls.resource_for(session.call_id, "browser_source") is None
        assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
    finally:
        unsubscribe()


async def test_cancel_prepared_browser_forward_preserves_original_uac_and_allows_retry(browser_lab, monkeypatch):
    from custom_components.voip_stack.media_connections import PreparedBrowserConnection

    lab = browser_lab
    lab.phones[0].auto_answer = False
    session = await originate(lab)
    original = lab.calls.sip_client_for(session.call_id)
    entered, finish = asyncio.Event(), asyncio.Event()
    prepare = PreparedBrowserConnection.prepare_outbound.__func__

    async def paused_prepare(cls, *args, **kwargs):
        prepared = await prepare(cls, *args, **kwargs)
        entered.set()
        try:
            await finish.wait()
            return prepared
        except BaseException:
            await prepared.rollback()
            raise

    with monkeypatch.context() as scoped:
        scoped.setattr(PreparedBrowserConnection, "prepare_outbound", classmethod(paused_prepare))
        task = await lab.calls.forward_call(call_id=session.call_id,
            destination="bedroom1", on_failure="resume")
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        assert (await asyncio.wait_for(task, 3)).status == "failed_resumed"
    assert session.live and session.owner == "ha_softphone" and session.state == "remote_ringing"
    assert lab.calls.sip_client_for(session.call_id) is original
    assert not any(request.method in {"CANCEL", "BYE"} for request in lab.phones[0].requests)
    retry = await lab.calls.forward_call(call_id=session.call_id,
        destination="bedroom1", on_failure="resume")
    assert (await retry).status == "connected"
    assert session.live and session.state == "in_call"


@pytest.mark.parametrize("destination", ["kitchen", "bedroom1"])
async def test_forward_preserves_explicit_browser_camera_intent(browser_lab, destination):
    from custom_components.voip_stack.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND

    lab = browser_lab
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    for name in ("browser", "kitchen", "bedroom0", "bedroom1"):
        lab.runtime.endpoints.update(name, capabilities=frozenset({"audio", "video", "dtmf"}))
    for entry in lab.roster:
        if entry.id.startswith("bedroom"):
            entry.metadata["sip_video_codec"] = "VP8"
    lab.hass.states.async_set("sensor.voip_phonebook", "4", {"roster_json": dump_roster_json(lab.roster)})
    lab.phones[0].auto_answer = False
    session = await originate(lab, send_video=True)
    assert b"m=video " in lab.phones[0].invites[0].body
    await lab.calls.forward_call(call_id=session.call_id, destination=destination, on_failure="terminate")
    task = lab.calls.task_for(session.call_id, "forward")
    if task is not None:
        async with asyncio.timeout(3):
            await task
    assert session.live
    if destination == "kitchen":
        local_call = lab.bridge.get_call(session.call_id)
        assert local_call.video_requested
        assert local_call.caller_video_send
    else:
        assert b"m=video " in lab.phones[1].invites[0].body
        # The simulated peer declines video but accepts audio.
        assert session.state == "in_call"


async def test_native_unanswered_action_can_speak_to_outgoing_browser_caller(browser_lab, monkeypatch):
    from custom_components import voip_stack
    from custom_components.voip_stack import automation_call, automation_context, peer_snapshot, local_application

    lab = browser_lab
    lab.phones[0].auto_answer = False
    session = await originate(lab)
    context = lab.calls.event_context(session.call_id)
    execution = automation_context.CallExecution(session.token, {"automation_control": "ha_anchored"},
        ringing_guard=(context.sequence, session.callee))
    binding = automation_context.current_execution.set(execution)
    monkeypatch.setattr(peer_snapshot, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    monkeypatch.setattr(local_application, "send_final_response",
                        Mock(side_effect=AssertionError("The browser caller has no SIP INVITE to answer")))
    try:
        call = automation_context.bind_call_action(ServiceCall(lab.hass, "voip_stack", "tts_say", {}))
        app, _ = await automation_call.resolve_application_action(call)
        app.claim(call)
        assert lab.calls.resource_for(session.call_id, "browser_source") is app.local_source
        await app.answer()
        assert app.answered and session.live
        assert execution.ringing_guard is None
        async with asyncio.timeout(3):
            while not any(request.method == "CANCEL" for request in lab.phones[0].requests):
                await asyncio.sleep(.005)
        assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
        assert not lab.runtime.endpoints.require("bedroom0").active_call_id
        await voip_stack._handle_sip_hangup_service(automation_context.bind_call_action(
            ServiceCall(lab.hass, "voip_stack", "hangup", {}),
        ))
        assert not lab.calls.sessions
    finally:
        automation_context.current_execution.reset(binding)


@pytest.mark.parametrize("route", ["application", "native_action", "assist", "sip", "group"])
@pytest.mark.parametrize("failure", ["before_flush", "after_flush"])
async def test_outgoing_uac_retirement_waits_for_route_flush_and_retry(browser_lab, monkeypatch, route, failure):
    from custom_components.voip_stack import automation_call, automation_context, peer_snapshot
    from custom_components.voip_stack.assist_endpoint import AssistEndpoint
    from custom_components.voip_stack.assist_runtime import AssistConversation
    from custom_components.voip_stack.local_call_media import LocalCallMedia
    from custom_components.voip_stack.media_connections import DirectBrowserConnection
    from custom_components.voip_stack.media_leg import MediaConnection
    from custom_components.voip_stack.softphone_termination import async_terminate_sip_bridge_session
    from .test_forwarded_local_redirect_ha import _add_group

    lab = browser_lab
    first = lab.phones[0]
    first.auto_answer = False
    session = await originate(lab)
    original = lab.calls.sip_client_for(session.call_id)
    original_leg = session.legs[original.dialog_ids.call_id]
    original_watcher = lab.calls.task_for(session.call_id, f"client_watcher:{original.dialog_ids.call_id}")
    sockets = original.audio_rtp_socket, original.audio_rtcp_socket
    assert all(sock is not None and sock.fileno() >= 0 for sock in sockets)
    used = set(lab.runtime.rtp_port_pool.get("used", ()))
    binding = None
    application = None

    async def consume(_conversation):
        await asyncio.Event().wait()

    monkeypatch.setattr(AssistConversation, "_pipeline_loop", consume)
    lab.runtime.assist_config.update(assist_name="Assistant", assist_pipeline="preferred")
    lab.roster.append(RosterEntry("Assistant", metadata={"virtual_endpoint": "assist_pipeline"}))
    from dataclasses import replace
    lab.forward = replace(lab.forward,
        start_local_assist_bridge=AssistEndpoint(lab.hass, async_terminate_sip_bridge_session).start)
    lab.calls.forward_call = partial(call_forwarder.async_forward_existing_call, lab.forward)
    if route == "group":
        _add_group(lab, ["bedroom1"])
    lab.runtime.directory.replace(lab.roster)
    destination = {"application": "Wakeup-Caller", "native_action": "Wakeup-Caller",
        "assist": "Assistant", "sip": "bedroom1", "group": "Redirect team"}[route]
    if route == "native_action":
        execution = automation_context.CallExecution(session.token, {"automation_control": "ha_anchored"})
        binding = automation_context.current_execution.set(execution)
        monkeypatch.setattr(peer_snapshot, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
        action = ServiceCall(lab.hass, "voip_stack", "tts_say", {"call_id": session.call_id})
        application, _ = await automation_call.resolve_application_action(action)
    elif route == "application":
        task = await lab.calls.forward_call(call_id=session.call_id,
            destination=destination, on_failure="resume")
        assert (await task).status in {"ringing", "connected"}
        application = automation_call.automation_call(lab.hass, session.call_id)
        assert application is not None
    initial = session.owner, session.state, dict(session.endpoint_claims)
    endpoint_claims = {endpoint.endpoint_id: endpoint.active_call_id
        for endpoint in lab.runtime.endpoints.endpoints}
    previous_descriptor = lab.calls.resource_for(session.call_id, "softphone_media")
    previous_connection = lab.calls.resource_for(session.call_id, "relay")
    assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
    flush = MediaConnection.flush
    seen = []

    def fail_flush(connection):
        expected = LocalCallMedia if route in {"application", "native_action", "assist"} else DirectBrowserConnection
        if not any(isinstance(item.owner, expected) for item in connection.attachments):
            return flush(connection)
        seen.append(True)
        assert original_leg not in session.legs.values()
        assert not original_leg.closed and not original._closing and not original._closed
        assert original_watcher is None or not original_watcher.cancelled()
        assert all(sock.fileno() >= 0 for sock in sockets)
        assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
        if failure == "after_flush":
            flush(connection)
        raise RuntimeError("injected UAC route flush failure")

    async def attempt():
        if application is not None:
            await application.answer()
            return None
        task = await lab.calls.forward_call(call_id=session.call_id,
            destination=destination, on_failure="resume")
        return await task

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(MediaConnection, "flush", fail_flush)
            if application is not None:
                with pytest.raises(RuntimeError, match="injected UAC route flush failure"):
                    await attempt()
            else:
                result = await attempt()
                assert result.status == "failed_resumed", result
                assert result.reason is TerminalReason.PROTOCOL_ERROR, result
                assert result.detail == "injected UAC route flush failure", result
        assert seen == [True]
        assert session.live and (session.owner, session.state, dict(session.endpoint_claims)) == initial
        assert {endpoint.endpoint_id: endpoint.active_call_id
            for endpoint in lab.runtime.endpoints.endpoints} == endpoint_claims
        assert session.legs[original.dialog_ids.call_id] is original_leg
        assert lab.calls.sip_client_for(original.dialog_ids.call_id) is original
        assert lab.calls.task_for(session.call_id, f"client_watcher:{original.dialog_ids.call_id}") is original_watcher
        assert lab.calls.resource_for(session.call_id, "softphone_media") is previous_descriptor
        assert lab.calls.resource_for(session.call_id, "relay") is previous_connection
        assert all(sock.fileno() >= 0 for sock in sockets)
        assert set(lab.runtime.rtp_port_pool.get("used", ())) == used
        assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
        result = await attempt()
        if result is not None:
            assert result.status == "connected", result
        async with asyncio.timeout(3):
            while not any(request.method == "CANCEL" for request in first.requests):
                await asyncio.sleep(.005)
        assert session.live and session.state == "in_call"
        assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
    finally:
        if binding is not None:
            automation_context.current_execution.reset(binding)
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))


async def test_failed_browser_forward_preserves_exact_original_destination_with_same_call(browser_lab, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.voip_stack.call_forwarder")
    lab = browser_lab
    first, second = lab.phones
    first.auto_answer = False
    second.final_status = 486
    session = await originate(lab)
    token = session.token
    original = lab.calls.sip_client_for(session.call_id)
    forward = await lab.calls.forward_call(call_id=session.call_id, destination="bedroom1", on_failure="resume")
    assert (await forward).status == "failed_resumed"
    assert session.live and session.token == token
    assert session.owner == "ha_softphone" and session.state == "remote_ringing"
    assert len(second.invites) == len(first.invites) == 1
    assert lab.calls.sip_client_for(session.call_id) is original
    assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
    assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
    assert lab.runtime.endpoints.require("bedroom0").active_call_id == session.call_id
    decisions = [record for record in caplog.records
                 if record.name == "custom_components.voip_stack.call_forwarder" and "Forward to bedroom1 failed" in record.getMessage()]
    assert len(decisions) == 1
    assert "failure policy=resume, original call resumed=True" in decisions[0].getMessage()
    assert decisions[0].getMessage().endswith(f"[call_id={session.call_id}]")
    await lab.calls.request_termination(session.call_id, TerminationIntent.from_external("test_done"))
    assert not lab.calls.sessions


async def test_named_core_automation_attributes_an_ordinary_unanswered_forward(
    browser_lab, caplog, enable_custom_integrations,
):
    from homeassistant.setup import async_setup_component

    lab = browser_lab
    caplog.set_level(logging.DEBUG, logger="custom_components.voip_stack.automation_context")
    assert await async_setup_component(lab.hass, "automation", {"automation": [{
        "id": "office_unanswered_forward", "alias": "Office unanswered forwarding",
        "triggers": [{"trigger": "voip_stack.call_unanswered",
                      "options": {"destination": "bedroom0", "for": {"seconds": 1}}}],
        "actions": [{"action": "voip_stack.forward", "data": {"destination": "bedroom1"}}],
    }]})
    await lab.hass.async_start()
    await lab.hass.async_block_till_done()
    lab.phones[0].auto_answer = False
    session = await originate(lab)
    async with asyncio.timeout(4):
        while session.state != "in_call" or session.callee != "bedroom1":
            await asyncio.sleep(.01)
    assert len(lab.phones[1].invites) == 1
    choices = [record.getMessage() for record in caplog.records
               if record.name == "custom_components.voip_stack.automation_context"
               and "requests forwarding" in record.getMessage()]
    assert len(choices) == 1
    assert 'Automation "Office unanswered forwarding" requests forwarding to bedroom1' in choices[0]
    assert choices[0].endswith(f"[call_id={session.call_id}]")
    await lab.calls.request_termination(session.call_id, TerminationIntent.from_external("test_done"))
    assert not lab.calls.sessions
