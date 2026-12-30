"""Outgoing browser calls keep their session while a SIP destination is replaced."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
import logging
import re
import socket as socket
import struct
from contextlib import AsyncExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.composition.routing import call_forwarder
from custom_components.voip_stack.ha.services import browser_originate
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry, dump_roster_json
from custom_components.voip_stack.core import rtp

from .test_automation_originate_ha import lab as lab
from .browser_document_test_inputs import connect_browser
from .document_media_test_inputs import connected_document

pytestmark = pytest.mark.ha


@pytest.fixture
async def browser_lab(lab, monkeypatch, hass_admin_user):
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.store import config_entry
    lab.context = Context(user_id=hass_admin_user.id)
    for name in ("bedroom0", "bedroom1"):
        lab.runtime.endpoints.update(name, availability="available")
    for name in ("browser", "kitchen"):
        lab.runtime.endpoints.register(PhoneEndpoint(
            endpoint_id=name, name=name, device_id=f"device-{name}", kind=EndpointKind.BROWSER,
            availability="available", capabilities=frozenset({"audio", "dtmf"}),
        ))
        entity = er.async_get(lab.hass).async_get_or_create("event", "voip_stack", f"{name}-call",
            config_entry=config_entry(lab.hass), suggested_object_id=f"{name}_call")
        lab.runtime.endpoints.update(name, entity_ids=(entity.entity_id,))
        connect_browser(lab.runtime, name, document_id=f"{name}-owner", user_id=hass_admin_user.id)
        lab.roster.append(RosterEntry(name, metadata={"local_ha": True, "endpoint_id": name}))
    lab.hass.states.async_set("sensor.voip_phonebook", "4", {"roster_json": dump_roster_json(lab.roster)})
    lab.runtime.directory.replace(lab.roster)
    monkeypatch.setattr(browser_originate, "_resolve_target_device", AsyncMock(return_value=None))
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: lab.roster)
    async with AsyncExitStack() as stack:
        lab.documents = {}
        lab.document_stack = stack
        yield lab


async def document_command(lab, command, *, endpoint_id="browser", call_id=""):
    task = asyncio.create_task(command)
    try:
        if endpoint_id not in lab.documents:
            document = await lab.document_stack.enter_async_context(connected_document(lab,
                endpoint_id, f"{endpoint_id}-owner", command=task, call_id=call_id))
            lab.documents[endpoint_id] = document
        return await task
    except BaseException:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        raise


async def test_unknown_card_destination_reports_a_translatable_error_and_releases_the_phone(browser_lab):
    lab = browser_lab
    endpoint = lab.runtime.endpoints.require("browser")
    with pytest.raises(ServiceValidationError) as rejected:
        await browser_originate.async_originate_browser_call(
            ServiceCall(lab.hass, "voip_stack", "call", {
                "destination": "unlisted-desk", "device_id": endpoint.device_id, "media_client_id": "browser-owner",
            }, context=lab.context), endpoint_id=endpoint.endpoint_id, browser_endpoint=endpoint,
        )
    assert rejected.value.translation_key == "route_not_found"
    assert not lab.calls.sessions and not any(phone.invites for phone in lab.phones)


async def originate(lab, *, send_video=False):
    endpoint = lab.runtime.endpoints.get("browser")
    response = await document_command(lab, browser_originate.async_originate_browser_call(
        ServiceCall(lab.hass, "voip_stack", "call", {
            "destination": "bedroom0", "device_id": endpoint.device_id, "media_client_id": "browser-owner",
            "send_video": send_video,
        }, context=lab.context), endpoint_id=endpoint.endpoint_id, browser_endpoint=endpoint,
    ))
    session = lab.calls.get_session(response.call_id)
    async with asyncio.timeout(3):
        while not lab.phones[0].invites:
            await asyncio.sleep(.005)
        expected = "in_call" if lab.phones[0].auto_answer else "remote_ringing"
        while session.state != expected:
            await asyncio.sleep(.005)
    return session


def outgoing_client(lab, session, peer=0):
    wire_id = lab.phones[peer].invites[-1].header("Call-ID")
    return sip_calls.sip_client_for(lab.calls, wire_id)


async def wait_for_phone_release(lab, endpoint_id):
    # The endpoint directory mirrors the committed participant release asynchronously.
    async with asyncio.timeout(2):
        while lab.runtime.endpoints.require(endpoint_id).active_call_id:
            await asyncio.sleep(.005)


@pytest.mark.parametrize("destination", ["kitchen", "bedroom0"])
async def test_originate_response_keeps_operation_identity_when_card_cache_is_stale(
    browser_lab, monkeypatch, destination,
):
    from custom_components.voip_stack.ha.services import phone_control

    lab = browser_lab
    native = phone_control.async_originate_browser_call
    completed = []

    async def delayed_render(*args, **kwargs):
        result = await native(*args, **kwargs)
        endpoint = lab.runtime.endpoints.require("browser")
        session = lab.calls.control_session(endpoint.active_call_id)
        participant = find_document_participant(session, endpoint.endpoint_id)
        completed.append((session, participant.state))
        # A stale card render is permitted; it must not replace the identity
        # and outcome returned by the completed PBX operation.
        lab.runtime.browser_phone_states[endpoint.endpoint_id].update(
            call_id="unrelated-old-call", state="held")
        return result

    monkeypatch.setattr(phone_control, "async_originate_browser_call", delayed_render)
    try:
        response = await document_command(lab, lab.hass.services.async_call("voip_stack", "call", {
            "device_id": "device-browser", "destination": destination,
            "media_client_id": "browser-owner",
        }, blocking=True, return_response=True, context=lab.context))
        session, state = completed[0]
        assert response["call"]["call_id"] == session.call_id
        assert response["call"]["state"] == state
        assert lab.calls.control_session(session.call_id) is session
        assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
    finally:
        for session, _state in completed:
            await lab.calls.terminate_call_wait(session.call_id,
                intent=legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("destination", ["Wakeup-Caller", "kitchen", "bedroom1"])
@pytest.mark.parametrize("late_answer", [False, True])
async def test_outgoing_browser_forward_preserves_caller_and_closes_old_sip_leg(browser_lab, destination, late_answer):
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.ha.automation.automation_call import automation_call
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.core.audio_format import parse_audio_format_token
    from aiohttp import WSMsgType

    lab = browser_lab
    first = lab.phones[0]
    first.auto_answer = False
    first.answer_on_cancel = late_answer
    session = await originate(lab)
    token = session.token
    source = find_document_participant(session, "browser")
    source_identity = source, source.driver, document_audio_port(source)
    document = lab.documents["browser"]
    assert session.state == "remote_ringing" and session.owner == "router"
    assert session.participants.source_endpoint_id == "browser"
    assert lab.calls.event_context(session.call_id).state == "remote_ringing"
    task = await lab.runtime.forwarding.forward(call_id=session.call_id,
        destination=destination, on_failure="terminate")
    if destination == "kitchen":
        async with asyncio.timeout(3):
            while lab.runtime.browser_phone_states.get("kitchen", {}).get("state") != "ringing":
                await asyncio.sleep(.005)
        await document_command(lab, lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": "device-kitchen", "call_id": session.call_id,
            "media_client_id": "kitchen-owner",
        }, blocking=True, context=lab.context), endpoint_id="kitchen", call_id=session.call_id)
    result = await asyncio.wait_for(task, 4)
    assert result.status == ("started" if destination == "Wakeup-Caller" else "connected"), result
    assert session.live and session.token == token
    assert (source, source.driver, document_audio_port(source)) == source_identity
    if destination == "Wakeup-Caller":
        app = automation_call(lab.hass, session.call_id)
        assert app is not None and app.local_source.leg is source
        await app.answer()
        assert app.answered and app.media.audio_leg is document_audio_port(source)
    async with asyncio.timeout(3):
        while not any(request.method == "CANCEL" for request in first.requests):
            await asyncio.sleep(.005)
        if late_answer:
            await first.bye.wait()
    assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
    await wait_for_phone_release(lab, "bedroom0")
    assert lab.runtime.endpoints.require("bedroom0").active_call_id == ""
    assert sip_calls.sip_client_for(lab.calls, first.invites[0].header("Call-ID")) is None
    if destination == "kitchen":
        target = find_document_participant(session, "kitchen")
        assert target is not None and document_audio_port(target) is lab.documents["kitchen"].media.frame_audio
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    elif destination == "bedroom1":
        assert len(lab.phones[1].invites) == 1 and session.state == "in_call"
        descriptor = browser_media_descriptor(lab.calls, session.call_id, "browser", document_id="browser-owner")
        assert descriptor["frame_audio"] is document_audio_port(source) is document.media.frame_audio
        connection = lab.calls.resource_for(session.call_id, "relay")
        destination_client = outgoing_client(lab, session, 1)
        owner = lab.calls.get_leg_media(session.call_id, destination_client.dialog_ids.call_id)
        assert owner.audio is not document_audio_port(source)
        assert {connection.left_media, connection.right_media} == {owner.audio, document_audio_port(source)}
        capture = parse_audio_format_token(document.socket.contracts[0]["tx_format"])
        frame = audio_ws.encode_audio_frame(struct.pack("<h", 1000) * (capture.nominal_frame_bytes // 2))
        peer = lab.phones[1]
        while not peer.audio.empty():
            peer.audio.get_nowait()
        for _ in range(round(120 / capture.frame_ms)):
            document.socket.incoming.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=frame))
            await asyncio.sleep(capture.frame_ms / 1000)
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet((await peer.audio.get())[0])
                assert packet.payload_type == peer.payload_type
                samples = struct.unpack(f"!{len(packet.payload) // 2}h", packet.payload)
                if samples and min(samples[-64:]) >= 950:
                    break
        destination_port = int(re.search(rb"m=audio (\d+)", peer.invites[0].body)[1])
        assert destination_port == owner.audio.local_port
        for index in range(8):
            reverse = rtp.build_packet(rtp.RtpPacket(peer.payload_type, index, index * 320, 2002,
                struct.pack("!h", 5000) * 320))
            await lab.hass.loop.sock_sendto(peer.rtp_socket, reverse, ("127.0.0.1", destination_port))
            await asyncio.sleep(.02)
        async with asyncio.timeout(2):
            while True:
                returned = await document.socket.audio.get()
                samples = struct.unpack(f"<{len(returned) // 2}h", returned)
                if samples and min(samples[-64:]) >= 4900:
                    break
        assert not owner.closed and not owner.audio.stream.lease.released
    await lab.hass.services.async_call("voip_stack", "hangup", {
        "device_id": "device-browser", "call_id": session.call_id,
    }, blocking=True, context=lab.context)
    barrier = lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
    if barrier is not None:
        await barrier
    assert not session.live and not lab.calls.sessions
    assert all(not phone.active_call_id for phone in lab.runtime.endpoints.endpoints)


async def test_two_no_answer_destinations_then_automation_keep_the_browser_caller(browser_lab):
    from homeassistant.core import callback
    from custom_components.voip_stack.ha.automation.automation_call import automation_call
    from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT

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
        await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        assert not lab.calls.sessions
    finally:
        unsubscribe()


async def test_answer_during_forward_resolution_keeps_original_browser_call(browser_lab, monkeypatch):
    from homeassistant.core import callback
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
    from custom_components.voip_stack.ha.web.websocket_api import CALL_EVENT

    lab = browser_lab
    first = lab.phones[0]
    first.auto_answer = False
    session = await originate(lab)
    original = outgoing_client(lab, session)
    source = find_document_participant(session, "browser")
    driver, port = source.driver, document_audio_port(source)
    grant = session.controllers.document_grant_for(source.leg_id)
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
        with pytest.raises(PlanAdmissionError) as refused:
            await lab.runtime.forwarding.forward(call_id=session.call_id, destination="bedroom1", on_failure="terminate")
        assert refused.value.code == "call_changed_during_operation"
        assert refused.value.cause is TerminalReason.CANCELLED
        assert session.live and session.state == "in_call" and session.control.application is None
        assert outgoing_client(lab, session) is original
        assert lab.calls.artifact_for(session.call_id, "pending_invite") is None
        assert find_document_participant(session, "browser") is source
        assert source.driver is driver and document_audio_port(source) is port
        assert session.controllers.document_grant_for(source.leg_id) is grant
        assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
    finally:
        unsubscribe()


async def test_cancel_prepared_browser_forward_preserves_original_uac_and_allows_retry(browser_lab, monkeypatch):
    from custom_components.voip_stack.pbx.bridge import connection as participation_connection

    lab = browser_lab
    lab.phones[0].auto_answer = True
    session = await originate(lab)
    original = outgoing_client(lab, session)
    original_leg = session.legs[original.dialog_ids.call_id]
    original_connection = lab.calls.resource_for(session.call_id, "relay")
    original_port = original_leg.media.audio
    original_control = session.control
    original_state = session.owner, session.state
    original_claims = dict(session.endpoint_claims)
    source = find_document_participant(session, "browser")
    source_port = document_audio_port(source)
    entered, finish = asyncio.Event(), asyncio.Event()
    prepare = participation_connection.prepare_participant_connection

    async def paused_prepare(*args, **kwargs):
        prepared = await prepare(*args, **kwargs)
        entered.set()
        try:
            await finish.wait()
            return prepared
        except BaseException:
            await prepared.rollback()
            raise

    with monkeypatch.context() as scoped:
        scoped.setattr(participation_connection, "prepare_participant_connection", paused_prepare)
        task = await lab.runtime.forwarding.forward(call_id=session.call_id,
            destination="bedroom1", control_endpoint_id="bedroom0", on_failure="resume")
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        assert (await asyncio.wait_for(task, 3)).status == "failed_resumed"
    assert session.live and (session.owner, session.state) == original_state
    assert session.control is original_control and session.endpoint_claims == original_claims
    assert outgoing_client(lab, session) is original
    assert session.legs[original.dialog_ids.call_id] is original_leg and original_leg.media.audio is original_port
    assert lab.calls.resource_for(session.call_id, "relay") is original_connection and original_connection.connected
    assert document_audio_port(source) is source_port and not source_port.closed
    assert not original_port.stream.lease.released
    assert not any(request.method in {"CANCEL", "BYE"} for request in lab.phones[0].requests)
    retry = await lab.runtime.forwarding.forward(call_id=session.call_id,
        destination="bedroom1", control_endpoint_id="bedroom0", on_failure="resume")
    assert (await retry).status == "connected"
    assert session.live and session.state == "in_call"


@pytest.mark.parametrize("destination", ["kitchen", "bedroom1"])
async def test_forward_preserves_explicit_browser_camera_intent(browser_lab, destination):
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND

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
    source = await find_document_participant(session, "browser").driver.acquire_source()
    source_port, grant = source.audio_leg, session.controllers.document_grant_for(source.leg.leg_id)
    assert b"m=video " in lab.phones[0].invites[0].body
    task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination=destination, on_failure="terminate")
    if destination == "kitchen":
        async with asyncio.timeout(3):
            while lab.runtime.browser_phone_states.get("kitchen", {}).get("state") != "ringing":
                await asyncio.sleep(.005)
        await document_command(lab, lab.hass.services.async_call("voip_stack", "answer", {
            "device_id": "device-kitchen", "call_id": session.call_id,
            "media_client_id": "kitchen-owner",
        }, blocking=True, context=lab.context), endpoint_id="kitchen", call_id=session.call_id)
    assert (await asyncio.wait_for(task, 3)).status == "connected"
    assert session.live
    assert source.validate() is session and source.audio_leg is source_port
    assert session.controllers.document_grant_for(source.leg.leg_id) is grant
    assert source.video_requested and source.caller_video_send
    assert source.media_capabilities.video_send
    if destination == "bedroom1":
        assert b"m=video " in lab.phones[1].invites[0].body
        # The simulated peer declines video but accepts audio.
        assert session.state == "in_call"


async def test_native_unanswered_action_can_speak_to_outgoing_browser_caller(browser_lab, monkeypatch):
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.ha.automation import automation_call
    from custom_components.voip_stack.ha.automation import automation_context

    lab = browser_lab
    lab.phones[0].auto_answer = False
    session = await originate(lab)
    context = lab.calls.event_context(session.call_id)
    execution = automation_context.CallExecution(session.token, {"automation_control": "ha_anchored"},
        ringing_guard=(context.sequence, session.callee))
    binding = automation_context.current_execution.set(execution)
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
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
        await wait_for_phone_release(lab, "bedroom0")
        assert not lab.runtime.endpoints.require("bedroom0").active_call_id
        await voip_stack._handle_sip_hangup_service(automation_context.bind_call_action(
            ServiceCall(lab.hass, "voip_stack", "hangup", {}),
        ))
        assert not lab.calls.sessions
    finally:
        automation_context.current_execution.reset(binding)


@pytest.mark.parametrize("route", ["application", "ha_transfer", "assist", "sip", "group"])
@pytest.mark.parametrize("failure", ["before_flush", "after_flush"])
async def test_outgoing_uac_retirement_waits_for_route_flush_and_retry(browser_lab, monkeypatch, route, failure):
    from custom_components.voip_stack.ha.automation import automation_context
    from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation
    from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
    from custom_components.voip_stack.pbx.bridge.pcm_connection import PcmDuplexConnection
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
    from .test_forwarded_local_redirect_ha import _add_group

    lab = browser_lab
    first = lab.phones[0]
    first.auto_answer = True
    session = await originate(lab)
    original = outgoing_client(lab, session)
    original_leg = session.legs[original.dialog_ids.call_id]
    lifetime_name = original_leg.driver.lifetime_name
    original_watcher = lab.calls.task_for(session.call_id, lifetime_name)
    source_port = document_audio_port(find_document_participant(session, "browser"))
    original_media = original_leg.media.audio
    sockets = original_media.stream.rtp_socket, original_media.stream.rtcp_socket
    assert all(sock is not None and sock.fileno() >= 0 for sock in sockets)
    used = set(lab.runtime.rtp_port_pool.snapshot().used_ports)
    binding = None
    _retained_application = None

    async def consume(_conversation, _conversation_id):
        await asyncio.Event().wait()

    monkeypatch.setattr(AssistConversation, "_run_audio_turn", consume)
    lab.runtime.assist_config.update(assist_name="Assistant", assist_pipeline="preferred")
    lab.roster.append(RosterEntry("Assistant", metadata={"virtual_endpoint": "assist_pipeline"}))
    if route == "group":
        _add_group(lab, ["bedroom1"])
    lab.runtime.directory.replace(lab.roster)
    destination = {"application": "Wakeup-Caller", "ha_transfer": "Wakeup-Caller",
        "assist": "Assistant", "sip": "bedroom1", "group": "Redirect team"}[route]
    initial = session.owner, session.state, dict(session.endpoint_claims)
    endpoint_claims = {endpoint.endpoint_id: endpoint.active_call_id
        for endpoint in lab.runtime.endpoints.endpoints}
    previous_descriptor = lab.calls.resource_for(session.call_id, "softphone_media")
    previous_connection = lab.calls.resource_for(session.call_id, "relay")
    assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
    flush = MediaConnection.flush
    seen = []

    def fail_flush(connection):
        expected = LocalCallMedia if route in {"application", "ha_transfer", "assist"} else PcmDuplexConnection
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
        if route == "ha_transfer":
            from custom_components.voip_stack.ha.services.transfer import async_transfer_call, CallTransferRequest
            return await async_transfer_call(lab.runtime, CallTransferRequest(session.call_id,
                destination, endpoint_id="bedroom0"), hass=lab.hass)
        task = await lab.runtime.forwarding.forward(call_id=session.call_id,
            destination=destination, control_endpoint_id="bedroom0", on_failure="resume")
        return await task

    try:
        with monkeypatch.context() as scoped:
            scoped.setattr(MediaConnection, "flush", fail_flush)
            result = await attempt()
            if route == "ha_transfer":
                assert not result.accepted and result.cause is TerminalReason.PROTOCOL_ERROR, result
                assert result.detail == "protocol_error", result
            else:
                assert result.status == "failed_resumed", result
                assert result.cause is TerminalReason.PROTOCOL_ERROR, result
                assert result.detail == "injected UAC route flush failure", result
        assert seen == [True]
        assert session.live and (session.owner, session.state, dict(session.endpoint_claims)) == initial
        assert {endpoint.endpoint_id: endpoint.active_call_id
            for endpoint in lab.runtime.endpoints.endpoints} == endpoint_claims
        assert session.legs[original.dialog_ids.call_id] is original_leg
        assert sip_calls.sip_client_for(lab.calls, original.dialog_ids.call_id) is original
        assert lab.calls.task_for(session.call_id, lifetime_name) is original_watcher
        assert lab.calls.resource_for(session.call_id, "softphone_media") is previous_descriptor
        assert lab.calls.resource_for(session.call_id, "relay") is previous_connection
        assert all(sock.fileno() >= 0 for sock in sockets)
        assert set(lab.runtime.rtp_port_pool.snapshot().used_ports) == used
        assert not any(request.method in {"CANCEL", "BYE"} for request in first.requests)
        result = await attempt()
        if route == "ha_transfer":
            assert result.accepted, result
        else:
            assert result.status == "connected", result
        async with asyncio.timeout(3):
            while not any(request.method == "BYE" for request in first.requests):
                await asyncio.sleep(.005)
            while not all(sock.fileno() == -1 for sock in sockets):
                await asyncio.sleep(.005)
        assert session.live and session.state == "in_call"
        assert document_audio_port(find_document_participant(session, "browser")) is source_port
        assert all(sock.fileno() == -1 for sock in sockets)
        assert original_media.stream.lease.released
        assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
    finally:
        if binding is not None:
            automation_context.current_execution.reset(binding)
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))


async def test_failed_browser_forward_retries_the_original_plan_with_same_call(browser_lab, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.voip_stack.ha.composition.routing.forward_operation")
    lab = browser_lab
    first, second = lab.phones
    first.auto_answer = False
    second.final_status = 486
    session = await originate(lab)
    token = session.token
    original = outgoing_client(lab, session)
    previous_wire_id = original.dialog_ids.call_id
    source = find_document_participant(session, "browser")
    driver, port = source.driver, document_audio_port(source)
    grant = session.controllers.document_grant_for(source.leg_id)
    forward = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="bedroom1", on_failure="resume")
    async with asyncio.timeout(3):
        while len(first.invites) != 2:
            await asyncio.sleep(.005)
    assert first.invites[1].header("Call-ID") != previous_wire_id
    assert any(request.method == "CANCEL" and request.header("Call-ID") == previous_wire_id
        for request in first.requests)
    assert sip_calls.sip_client_for(lab.calls, previous_wire_id) is None
    first.answer()
    result = await asyncio.wait_for(forward, 3)
    assert result.status == "failed_resumed" and result.cause is TerminalReason.BUSY
    assert result.sip_status == 486 and result.receipt.current and result.receipt.session is session
    assert session.live and session.token == token
    assert session.state == "in_call" and session.callee == "bedroom0"
    assert len(second.invites) == 1 and len(first.invites) == 2
    assert outgoing_client(lab, session) is not original
    assert find_document_participant(session, "browser") is source
    assert source.driver is driver and document_audio_port(source) is port
    assert session.controllers.document_grant_for(source.leg_id) is grant
    assert len(lab.calls.sessions) == 1 and not port.closed
    assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
    assert lab.runtime.endpoints.require("bedroom0").active_call_id == session.call_id
    decisions = [record for record in caplog.records
                 if record.name == "custom_components.voip_stack.ha.composition.routing.forward_operation"
                 and record.getMessage() == f"Forward failed call_id={session.call_id} destination=bedroom1"]
    assert len(decisions) == 1
    await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
    assert not lab.calls.sessions


async def test_named_core_automation_attributes_an_ordinary_unanswered_forward(
    browser_lab, caplog, enable_custom_integrations,
):
    from homeassistant.setup import async_setup_component

    lab = browser_lab
    caplog.set_level(logging.DEBUG, logger="custom_components.voip_stack.ha.automation.automation_context")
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
               if record.name == "custom_components.voip_stack.ha.automation.automation_context"
               and "requests forwarding" in record.getMessage()]
    assert len(choices) == 1
    assert 'Automation "Office unanswered forwarding" requests forwarding to bedroom1' in choices[0]
    assert choices[0].endswith(f"[call_id={session.call_id}]")
    await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
    assert not lab.calls.sessions
