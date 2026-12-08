"""Native document participants keep one authority, media port and application."""

from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
import struct
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import WSMsgType
from homeassistant.core import ServiceCall
import pytest

from custom_components.voip_stack.core.media import audio_ws
from custom_components.voip_stack.ha.services import browser_originate
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from . import test_browser_phone_policy_ha as browser_policy_inputs
from .test_browser_phone_policy_ha import lab as lab
from .document_media_test_inputs import connected_document

pytestmark = pytest.mark.ha
local_source_lab = browser_policy_inputs.browser_lab


async def document_call(lab, *, answered=False, ready=True, send=False, receive=False,
                        caller_boundary=None, callee_boundary=None):
    """Use the real HA ingress, Dial, two document grants and common connection."""
    endpoint = lab.runtime.endpoints.require("browser")
    command = asyncio.create_task(browser_originate.async_originate_browser_call(
        ServiceCall(lab.hass, "voip_stack", "call", {
            "destination": "kitchen", "device_id": endpoint.device_id,
            "media_client_id": "browser-owner", "send_video": send, "receive_video": receive,
        }, context=lab.context), endpoint_id=endpoint.endpoint_id, browser_endpoint=endpoint))
    try:
        caller = await lab.document_stack.enter_async_context(connected_document(lab,
            "browser", "browser-owner", command=command, ready=ready, boundary=caller_boundary))
        lab.documents["browser"] = caller
        result = await command
        session = lab.calls.get_session(result.call_id)
        async with asyncio.timeout(3):
            while lab.runtime.browser_phone_states.get("kitchen", {}).get("state") != "ringing":
                await asyncio.sleep(.005)
        callee = None
        if answered:
            answer = asyncio.create_task(lab.hass.services.async_call("voip_stack", "answer", {
                "device_id": "device-kitchen", "call_id": session.call_id,
                "media_client_id": "kitchen-owner",
            }, blocking=True, context=lab.context))
            try:
                callee = await lab.document_stack.enter_async_context(connected_document(lab,
                    "kitchen", "kitchen-owner", call_id=session.call_id, command=answer,
                    boundary=callee_boundary))
                lab.documents["kitchen"] = callee
                await answer
            finally:
                if not answer.done():
                    answer.cancel()
                    await asyncio.gather(answer, return_exceptions=True)
            async with asyncio.timeout(3):
                while session.state != "in_call":
                    await asyncio.sleep(.005)
                route = lab.calls.task_for(session.call_id, "forward")
                if route is not None:
                    assert (await asyncio.shield(route)).status == "connected"
        source = await find_document_participant(session, "browser").driver.acquire_source()
        return session, source, caller, callee
    finally:
        if not command.done():
            command.cancel()
            await asyncio.gather(command, return_exceptions=True)


def microphone(document, pcm):
    quantum = document.media.frame_audio.input_format.nominal_frame_bytes
    assert len(pcm) % quantum == 0
    for offset in range(0, len(pcm), quantum):
        document.socket.incoming.put_nowait(SimpleNamespace(type=WSMsgType.BINARY,
            data=audio_ws.encode_audio_frame(pcm[offset:offset + quantum])))


@pytest.mark.parametrize("failure", ["before_flush", "after_flush", "revoked"])
async def test_failed_assist_cutover_restores_the_admitted_control_and_media(
    local_source_lab, monkeypatch, caplog, failure,
):
    from custom_components.voip_stack.ha.assist.assist_pipeline import AssistConversation
    from custom_components.voip_stack.drivers.ws.browser_media_descriptor import browser_media_descriptor
    from custom_components.voip_stack.ha.media.local_call_media import LocalCallMedia
    from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
    from custom_components.voip_stack.pbx.call.control import CallControl
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.drivers.ws.web_participation_driver import WebLegDriver

    caplog.set_level("DEBUG", logger="custom_components.voip_stack.ha.composition.routing.forward_operation")
    lab = local_source_lab
    session, source, caller, callee = await document_call(lab, answered=True)
    original = lab.calls.resource_for(session.call_id, "relay")
    original_control, original_route = session.control, session.route_kind
    original_origin, original_permissions = session.routing_origin, session.routing_permissions
    claims = dict(session.endpoint_claims)
    legs = tuple(session.legs.values())
    ports = tuple(document_audio_port(leg) for leg in legs)
    attachments = tuple(port.attachment for port in ports)
    descriptors = tuple(browser_media_descriptor(lab.calls, session.call_id,
        leg.endpoint_id, document_id=leg.media_client_id) for leg in legs)
    grants = session.controllers.document_grants
    lab.runtime.assist_config.update(name="Assistant", assist_pipeline="preferred")
    lab.roster.append(RosterEntry("Assistant", extension="403",
        metadata={"virtual_endpoint": "assist_pipeline"}))
    lab.runtime.directory.replace(lab.roster)

    async def consume(_conversation, _conversation_id):
        await asyncio.Event().wait()

    monkeypatch.setattr(AssistConversation, "_run_audio_turn", consume)

    async def attempt():
        task = await lab.runtime.forwarding.forward(call_id=session.call_id, destination="Assistant",
            control_endpoint_id="kitchen", on_failure="resume")
        return await task

    flush, seen = MediaConnection.flush, []

    def fail_flush(connection):
        if not any(isinstance(item.owner, LocalCallMedia) for item in connection.attachments):
            return flush(connection)
        seen.append(True)
        assert all(not port.closed for port in ports)
        if failure == "after_flush":
            flush(connection)
        raise RuntimeError("rejected Assist media flush")

    # Queue actual microphone frames before the attempted cutover. Rollback
    # must restore the consumers without dropping already delivered audio.
    queued = b"\x3c\x00" * 960
    packets = source.audio_leg.counters["rx_packets"]
    microphone(caller, queued)
    async with asyncio.timeout(2):
        while source.audio_leg.counters["rx_packets"] != packets + 2:
            await asyncio.sleep(0)
    with monkeypatch.context() as fault:
        if failure == "revoked":
            prepared, resume = asyncio.Event(), asyncio.Event()
            prepare = WebLegDriver.prepare_application

            async def gated_prepare(driver, *args, **kwargs):
                value = await prepare(driver, *args, **kwargs)
                prepared.set()
                await resume.wait()
                return value

            fault.setattr(WebLegDriver, "prepare_application", gated_prepare)
            task = asyncio.create_task(attempt())
            try:
                await asyncio.wait_for(prepared.wait(), 2)
                successor = CallControl(session, session.control.name)
                lab.calls.transition(session.call_id, control=successor, state="in_call", callee="kitchen")
                resume.set()
                result = await task
            finally:
                resume.set()
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
        else:
            fault.setattr(MediaConnection, "flush", fail_flush)
            result = await attempt()
    assert result.status == ("ended" if failure == "revoked" else "failed_resumed"), result
    assert result.cause is TerminalReason.PROTOCOL_ERROR
    if failure == "revoked":
        assert result.detail.startswith(f"Call operation {session.call_id}/") and result.detail.endswith("is revoked")
    else:
        assert result.detail == "rejected Assist media flush"
    assert seen == ([] if failure == "revoked" else [True])
    assert session.live and session.control is (successor if failure == "revoked" else original_control)
    assert session.control.application is None
    assert lab.calls.resource_for(session.call_id, "relay") is original and original.connected
    assert session.route_kind == original_route
    assert session.routing_origin == original_origin and session.routing_permissions == original_permissions
    assert tuple(session.legs.values()) == legs and session.endpoint_claims == claims
    assert session.controllers.document_grants == grants
    assert tuple(port.attachment for port in ports) == attachments
    assert all(not port.closed and attachment.current for port, attachment in zip(ports, attachments, strict=True))
    assert tuple(browser_media_descriptor(lab.calls, session.call_id, leg.endpoint_id,
        document_id=leg.media_client_id) for leg in legs) == descriptors
    assert lab.calls.resource_for(session.call_id, "assist_application") is None
    assert await callee.receive_signal() == queued
    response = b"\x65\x00" * 960
    microphone(callee, response)
    assert await caller.receive_signal() == response
    assert not session.video_intent_lock.locked()
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports and not sip_calls.sip_clients_snapshot(lab.calls)
    if failure == "revoked":
        assert not result.committed
        return
    result = await attempt()
    assert result.status == "connected" and result.committed_for(session)
    assert session.control.application is lab.calls.resource_for(session.call_id, "assist_application")
    assert session.control is not original_control and not original.connected
    assert document_audio_port(find_document_participant(session, "browser")) is source.audio_leg
    assert lab.runtime.endpoints.require("kitchen").active_call_id == ""
    assert not session.video_intent_lock.locked()


@pytest.mark.parametrize("send,receive", [(False, False), (False, True), (True, False), (True, True)])
async def test_pending_browser_source_preserves_pcm_rate_and_video_intent(local_source_lab, send, receive):
    from custom_components.voip_stack.ha.configuration.const import CONF_SIP_VIDEO, CONF_VIDEO_CAMERA_SEND
    from custom_components.voip_stack.core.audio_format import AudioFormat

    lab = local_source_lab
    lab.runtime.transport_config.update({CONF_SIP_VIDEO: True, CONF_VIDEO_CAMERA_SEND: True})
    for name in ("browser", "kitchen"):
        lab.runtime.endpoints.update(name, capabilities=frozenset({"audio", "dtmf", "video"}))
    session, source, _caller, _callee = await document_call(lab, send=send, receive=receive)
    session.update_metadata(inbound_from_uri="sip:previous-party@remote-pbx.example")
    previous, claims = dict(source.media), dict(session.endpoint_claims)
    assert source.leg.driver.document_source() is source
    assert source.validate() is session and source.invite.call_id == session.call_id
    assert source.invite.routing_caller == "browser"
    assert not source.invite.remote_rtp_host and not source.invite.remote_rtp_port
    assert source.leg.dialog is None and source.audio_leg is document_audio_port(source.leg)
    for format in (source.invite.send_format, source.invite.recv_format):
        assert isinstance(format, AudioFormat)
        assert format.sample_rate == 48000 and format.channels == 1
    assert source.audio_leg.input_format.nominal_frame_bytes == 960
    assert source.audio_leg.output_format.nominal_frame_bytes == 1920
    assert source.caller_video_send is send and source.caller_video_receive is receive
    assert bool(source.media_capabilities.video_send) is send
    assert bool(source.media_capabilities.video_receive) is receive
    assert source.media == previous and session.endpoint_claims == claims
    assert session.routing_origin.origin == "ha"
    assert not lab.runtime.rtp_port_pool.snapshot().used_ports and not sip_calls.sip_clients_snapshot(lab.calls)


@pytest.mark.parametrize("hangup_before_audio_ready", [False, True])
async def test_native_automation_takes_browser_caller_without_a_second_sip_call(
    local_source_lab, monkeypatch, hangup_before_audio_ready,
):
    from custom_components.voip_stack.ha.automation import automation_call
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution

    lab = local_source_lab
    session, source, caller, _callee = await document_call(lab, ready=False)
    execution = CallExecution(session.token, {"automation_control": "routable"})
    binding = current_execution.set(execution)
    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    announcement = None
    try:
        call = ServiceCall(lab.hass, "voip_stack", "tts_say", {
            "call_id": session.call_id, "expected_generation": session.generation})
        app, _ = await automation_call.resolve_application_action(call)
        assert app.local_source is source
        assert lab.calls.resource_for(session.call_id, "browser_source") is source
        assert lab.runtime.endpoints.require("browser").active_call_id == session.call_id
        synthesized, waiting = asyncio.Event(), asyncio.Event()

        async def samples():
            synthesized.set()
            yield b"\x40\x00" * 960

        wait_ready = source.playback.wait_ready

        async def observe_wait_ready(**options):
            waiting.set()
            await wait_ready(**options)

        monkeypatch.setattr(source.playback, "wait_ready", observe_wait_ready)
        announcement = asyncio.create_task(app._play_announcement(call, samples))
        await asyncio.wait_for(waiting.wait(), 2)
        assert find_document_participant(session, "browser").driver is app.source_driver
        assert not synthesized.is_set(), "Welcome must wait for actual document audio_ready"
        phone = await lab.hass.services.async_call("voip_stack", "get_phone_state",
            {"device_id": "device-browser"}, blocking=True, return_response=True, context=lab.context)
        assert any(row["call_id"] == session.call_id for row in phone["calls"])
        assert phone["state"] != "in_call"
        if not hangup_before_audio_ready:
            caller.socket.ready()
            await asyncio.wait_for(announcement, 2)
            pcm = await caller.receive_signal()
            samples = struct.unpack(f"<{len(pcm) // 2}h", pcm)
            # The input resampler has a startup transient; the settled tail
            # must reproduce the generated sample, with integer rounding only.
            assert min(samples[-64:]) >= 60 and max(samples[-64:]) <= 65
            assert synthesized.is_set() and app.answered and session.state == "in_call"
            assert app.media.audio_leg is source.audio_leg
            assert lab.runtime.endpoints.require("kitchen").active_call_id == ""
        assert len(lab.calls.sessions) == 1 and not sip_calls.sip_clients_snapshot(lab.calls)
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        current_execution.reset(binding)
        binding = None
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-browser", "call_id": session.call_id,
        }, blocking=True, context=lab.context)
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert not session.live and source.audio_leg.closed
        assert lab.runtime.endpoints.require("browser").active_call_id == ""
        assert lab.runtime.endpoints.require("kitchen").active_call_id == ""
        if hangup_before_audio_ready:
            with pytest.raises((asyncio.CancelledError, ConnectionError)):
                await announcement
            assert not synthesized.is_set()
    finally:
        if binding is not None:
            current_execution.reset(binding)
        if announcement is not None and not announcement.done():
            announcement.cancel()
            await asyncio.gather(announcement, return_exceptions=True)
