"""Browser sources retain their real participant and permanent media owners."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import asyncio
import socket
import struct

from aiohttp import WSMsgType
import pytest
from homeassistant.core import Context, ServiceCall
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack import local_softphone_runtime as local
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from .test_retained_browser_video_handoff_ha import attach_recipient_audio

pytestmark = pytest.mark.ha


@pytest.fixture
async def local_source_lab(hass, socket_enabled):
    from custom_components.voip_stack.config import entry_transport_config
    from custom_components.voip_stack.duration_config import initialize_duration_config
    from custom_components.voip_stack.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
    from custom_components.voip_stack.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.runtime_data import VoipStackRuntime

    endpoints = EndpointRegistry()
    for name in ("caller", "callee"):
        endpoints.register(PhoneEndpoint(endpoint_id=name, name=name, kind=EndpointKind.BROWSER,
            device_id=f"device-{name}", availability="available",
            capabilities=frozenset({"audio", "dtmf", "video"})))
    calls = SipEndpointRuntime(allow_dark_sessions=True)
    calls.activate()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        base_port = probe.getsockname()[1]
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({
        "sip_port": 15060, "rtp_port": base_port, "advertise_host": "127.0.0.1"}))
    entry.add_to_hass(hass)
    runtime = entry.runtime_data = VoipStackRuntime(
        transport_config=entry_transport_config(entry), assist_config={}, trunk_config={},
        endpoints=endpoints, phones=PhoneAdapterRegistry(hass, endpoints), sip=calls)
    bridge = local.async_setup_local_softphone_bridge(hass)
    state = SimpleNamespace(hass=hass, runtime=runtime, calls=calls, bridge=bridge, entry=entry)
    try:
        yield state
    finally:
        for session in tuple(calls.sessions.values()):
            if session.live:
                await calls.request_termination(session.call_id, TerminationIntent.from_external("test_done"))
        local.async_shutdown_local_softphone_bridge(hass)
        assert not runtime.rtp_port_pool.get("used")
        assert not runtime.rtp_port_pool.get("leases")
        assert not runtime.rtp_port_pool.get("streams")


@pytest.mark.parametrize("failure", ["before_flush", "after_flush", "revoked"])
async def test_failed_assist_cutover_restores_the_admitted_control_and_media(
    local_source_lab, monkeypatch, failure,
):
    from custom_components.voip_stack import media_connections
    from custom_components.voip_stack.call_control import CallControl
    from custom_components.voip_stack.assist_endpoint import AssistEndpoint
    from custom_components.voip_stack.assist_runtime import AssistConversation
    from custom_components.voip_stack.forward_operation import ForwardOperation
    from custom_components.voip_stack.forward_plan import ForwardPlan, ForwardRuntime, ForwardSource
    from custom_components.voip_stack.fsm import TerminalReason
    from custom_components.voip_stack.local_call_media import LocalCallMedia
    from custom_components.voip_stack.media_connections import acquire_local_endpoint
    from custom_components.voip_stack.media_leg import MediaConnection
    from custom_components.voip_stack.route_abort import RouteAbortContext
    from custom_components.voip_stack.router import RouteAction, RouteDecision
    from custom_components.voip_stack.roster import RosterEntry

    lab = local_source_lab
    snapshot = local.start_local_softphone_call(lab.hass, "caller", "callee",
        caller_owner_id="caller-document")
    caller = lab.bridge.acquire_media(snapshot.call_id, "caller", "caller-document")
    callee = lab.bridge.answer(snapshot.call_id, "callee", "callee-document").media_lease
    session = lab.calls.get_session(snapshot.call_id)
    original = lab.bridge.connection_for(session.call_id)
    original_control, original_route = session.control, session.route_kind
    source = local.PendingLocalSource(lab.hass, lab.bridge.get_call(session.call_id),
        "127.0.0.1", 15060, retained_endpoint_id="caller")
    await acquire_local_endpoint(source)
    owners = tuple(lab.calls.get_leg_media(session.call_id, f"{kind}:caller")
        for kind in ("browser", "local"))
    transports = tuple((owner.audio, owner.audio.stream, owner.audio.stream.rtp_socket,
        owner.audio.stream.rtcp_socket, owner.audio.stream.lease) for owner in owners)
    claims = dict(session.endpoint_claims)
    descriptor, relay = (lab.calls.resource_for(session.call_id, name)
        for name in ("softphone_media", "relay"))
    lab.runtime.assist_config.update(name="Assistant", assist_pipeline="preferred")
    target = RosterEntry("Assistant", extension="403", metadata={"virtual_endpoint": "assist_pipeline"})

    async def consume(_conversation):
        await asyncio.Event().wait()

    async def terminate(_hass, call_id, *, terminal_reason, terminal_detail, expected_generation):
        await lab.calls.request_termination(call_id,
            TerminationIntent(terminal_reason, detail=terminal_detail), generation=expected_generation)

    monkeypatch.setattr(AssistConversation, "_pipeline_loop", consume)
    runtime = ForwardRuntime(lab.hass, {}, "127.0.0.1", None, None, None, None, None,
        AssistEndpoint(lab.hass, terminate).start)
    plan = ForwardPlan("Assistant", RouteDecision(RouteAction.ASSIST, entry=target),
        (), (target,), None, None, False, False, 1, "resume")

    async def attempt():
        lab.calls.own_resource(session.call_id, f"browser_source:{session.call_id}", source, None)
        lab.calls.set_pending_invite(session.call_id, source.invite)
        lab.calls.transition(session.call_id, owner="router", state="connecting", callee="Assistant")
        operation = ForwardOperation(runtime, lab.calls,
            ForwardSource(session.call_id, source.invite, None, source, None, False,
                session=session, control=original_control, frame_connection=original),
            plan, session.artifacts,
            RouteAbortContext(lab.hass, lab.calls, session.call_id, transition_resume=True,
                resume_control=original_control, route_control=session.control,
                resume_owner="local_bridge", resume_state="in_call", resume_callee="callee",
                resume_route_kind=original_route, publish_resume=source.resume,
                retained_frame_connection=original))
        return await operation.run()

    original_flush = MediaConnection.flush
    observed = []

    def fail_flush(connection):
        if not any(isinstance(item.owner, LocalCallMedia) for item in connection.attachments):
            return original_flush(connection)
        observed.append(True)
        if failure == "after_flush":
            original_flush(connection)
        raise RuntimeError("rejected Assist media flush")

    queued = b"\x3c\x00" * 480
    lab.bridge.send_audio(session.call_id, "caller", caller.token, queued)
    with monkeypatch.context() as fault:
        if failure == "revoked":
            prepared, resume = asyncio.Event(), asyncio.Event()
            prepare = media_connections.prepare_local_application

            async def gated_prepare(*args, **kwargs):
                result = await prepare(*args, **kwargs)
                prepared.set()
                await resume.wait()
                return result

            fault.setattr(media_connections, "prepare_local_application", gated_prepare)
            task = asyncio.create_task(attempt())
            try:
                await asyncio.wait_for(prepared.wait(), 1)
                successor = CallControl(session, session.control.name)
                lab.calls.transition(session.call_id, control=successor, state="in_call", callee="callee")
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
    assert result.reason is TerminalReason.PROTOCOL_ERROR
    assert result.detail == ("The call control changed before the operation completed"
        if failure == "revoked" else "rejected Assist media flush")
    assert observed == ([] if failure == "revoked" else [True])
    assert session.live and session.control is (successor if failure == "revoked" else original_control)
    assert session.control.application is None
    assert lab.bridge.connection_for(session.call_id) is original and not original.closed.is_set()
    assert session.endpoint_claims == claims
    assert lab.calls.resource_for(session.call_id, "softphone_media") is descriptor
    assert lab.calls.resource_for(session.call_id, "relay") is relay
    assert lab.calls.resource_for(session.call_id, "assist_application") is None
    assert tuple((owner.audio, owner.audio.stream, owner.audio.stream.rtp_socket,
        owner.audio.stream.rtcp_socket, owner.audio.stream.lease) for owner in owners) == transports
    assert all(rtp.fileno() >= 0 and rtcp.fileno() >= 0 and not lease.released
        for _, _, rtp, rtcp, lease in transports)
    assert lab.bridge.receive_audio_nowait(session.call_id, "callee", callee.token) == queued
    response = b"\x65\x00" * 480
    lab.bridge.send_audio(session.call_id, "callee", callee.token, response)
    assert lab.bridge.receive_audio_nowait(session.call_id, "caller", caller.token) == response
    assert not session.video_intent_lock.locked()
    if failure == "revoked":
        assert not source.committed and not result.committed
        return
    result = await attempt()
    assert result.status == "connected" and result.committed_for(session)
    assert session.control.application is lab.calls.resource_for(session.call_id, "assist_application")
    assert session.control is not original_control and original.closed.is_set()
    assert not session.video_intent_lock.locked()


@pytest.mark.parametrize("send,receive,direction", [
    (False, False, "inactive"), (False, True, "recvonly"),
    (True, False, "sendonly"), (True, True, "sendrecv"),
])
async def test_pending_browser_source_preserves_pcm_rate_and_video_intent(local_source_lab, send, receive, direction):
    from custom_components.voip_stack.core import sdp

    lab = local_source_lab
    snapshot = local.start_local_softphone_call(lab.hass, "caller", "callee", call_id="local-call",
        context=Context(), caller_owner_id="caller-owner", request_video=receive,
        enable_caller_video_send=send)
    session = lab.calls.get_session(snapshot.call_id)
    session.update_metadata(inbound_from_uri="sip:previous-party@remote-pbx.example")
    media = lab.calls.resource_for(snapshot.call_id, "softphone_media")
    previous = dict(media)
    claims = dict(session.endpoint_claims)
    source = local.PendingLocalSource(lab.hass, snapshot, "127.0.0.1", 15060,
        video_peer_format=sdp.RtpVideoFormat(payload_type=103, encoding="VP8"))
    assert source.validate() is session and source.media is media
    assert source.invite.call_id == "local-call"
    # The source is this actual browser, even with an older trunk provenance.
    assert str(source.invite.caller_uri) == "sip:caller@127.0.0.1:15060"
    assert not source.invite.received_via_trunk
    for format in (source.invite.send_format, source.invite.recv_format):
        assert format.audio_format.sample_rate == 48000
        assert format.audio_format.channels == 1
        assert format.audio_format.nominal_frame_bytes <= 1200
    assert source.caller_video_send is send
    assert source.caller_video_receive is receive
    if send or receive:
        assert source.invite.video_format.direction == direction
    else:
        assert source.invite.video_format is None
    assert media == previous and session.endpoint_claims == claims
    assert lab.bridge.require_call(snapshot.call_id) == snapshot
    assert not lab.runtime.rtp_port_pool.get("used") and not lab.calls.sip_clients_snapshot()


@pytest.mark.parametrize("hangup_before_audio_ready", [False, True])
async def test_native_automation_takes_browser_caller_without_a_second_sip_call(
    local_source_lab, monkeypatch, hangup_before_audio_ready,
):
    from custom_components.voip_stack import audio_ws, automation_call, peer_snapshot, local_application
    from custom_components.voip_stack.automation_context import CallExecution, current_execution
    from custom_components.voip_stack.phone_control import CallControlRequest, PhoneOperation

    lab = local_source_lab
    hass, calls, endpoints = lab.hass, lab.calls, lab.runtime.endpoints
    snapshot = local.start_local_softphone_call(hass, "caller", "callee", context=Context(),
        caller_owner_id="browser-caller-owner")
    session = calls.get_session(snapshot.call_id)
    execution = CallExecution(session.token, {"automation_control": "routable"})
    binding = current_execution.set(execution)
    monkeypatch.setattr(peer_snapshot, "async_advertise_host", AsyncMock(return_value="127.0.0.1"))
    sender = Mock(side_effect=AssertionError("A local browser has no SIP answer to send"))
    monkeypatch.setattr(local_application, "send_final_response", sender)
    state = SimpleNamespace(lab=lab, call_id=session.call_id, tasks=[])
    announcement = browser = None
    try:
        call = ServiceCall(hass, "voip_stack", "tts_say", {
            "call_id": session.call_id, "expected_generation": session.generation})
        app, _ = await automation_call.resolve_application_action(call)
        assert app.local_source is not None
        assert calls.resource_for(session.call_id, "browser_source") is app.local_source
        # Acquiring application policy does not destroy its still-live source.
        # The common media publication below is the retirement boundary.
        assert lab.bridge.get_call(session.call_id) is not None
        assert endpoints.require("callee").active_call_id == session.call_id
        assert endpoints.require("caller").active_call_id == session.call_id
        await app.answer()
        assert lab.bridge.get_call(session.call_id) is None
        assert endpoints.require("callee").active_call_id == ""
        assert app.session.state == "in_call"
        assert app.session.metadata["source_endpoint_id"] == "caller"
        sender.assert_not_called()
        assert not calls.sip_clients_snapshot()
        audio, browser = await attach_recipient_audio(state, endpoints.require("caller"),
            ready=False, client_id="browser-caller-owner")
        local_owner = calls.get_leg_media(session.call_id, "local:caller")
        browser_owner = calls.get_leg_media(session.call_id, "browser:caller")
        assert local_owner.audio is app.media.audio_leg and browser_owner.audio is audio.audio_leg
        assert local_owner.audio is not browser_owner.audio
        streams = (local_owner.audio.stream, browser_owner.audio.stream)
        fds = tuple((stream.rtp_socket, stream.rtcp_socket, stream.lease) for stream in streams)
        assert all(rtp_sock.fileno() >= 0 and rtcp_sock.fileno() >= 0 and not lease.released
            for rtp_sock, rtcp_sock, lease in fds)
        synthesized = asyncio.Event()
        async def samples():
            synthesized.set()
            yield b"\x40\x00" * 960
        waiting_for_browser = asyncio.Event()
        wait_ready = app.playback.wait_ready
        async def observe_wait_ready(**options):
            if asyncio.current_task() is app.operation:
                waiting_for_browser.set()
            await wait_ready(**options)
        monkeypatch.setattr(app.playback, "wait_ready", observe_wait_ready)
        announcement = asyncio.create_task(app._play_announcement(call, samples))
        await asyncio.wait_for(waiting_for_browser.wait(), 2)
        assert not synthesized.is_set(), "Welcome must not start synthesis before actual audio_ready"
        if not hangup_before_audio_ready:
            browser.messages.put_nowait(SimpleNamespace(type=WSMsgType.TEXT, data='{"type":"audio_ready"}'))
            async with asyncio.timeout(2):
                await announcement
                while True:
                    pcm = audio_ws.decode_audio_frame(await browser.audio.get())
                    decoded = struct.unpack(f"<{len(pcm) // 2}h", pcm)
                    if decoded and any(decoded):
                        assert max(decoded) >= 60
                        break
            assert synthesized.is_set()
        assert len(calls.sessions) == 1 and not calls.sip_clients_snapshot()
        # A card command has its own context, independent of the automation.
        current_execution.reset(binding)
        binding = None
        hangup = ServiceCall(hass, "voip_stack", "hangup", {
            "device_id": "device-caller", "call_id": session.call_id})
        await lab.runtime.phones.control(hangup, PhoneOperation.HANGUP, CallControlRequest(call_id=session.call_id))
        assert not session.live
        assert all(rtp_sock.fileno() == -1 and rtcp_sock.fileno() == -1 and lease.released
            for rtp_sock, rtcp_sock, lease in fds)
        assert endpoints.require("caller").active_call_id == ""
        assert endpoints.require("callee").active_call_id == ""
        if hangup_before_audio_ready:
            with pytest.raises((asyncio.CancelledError, ConnectionError)):
                await announcement
            assert not synthesized.is_set()
    finally:
        if binding is not None:
            current_execution.reset(binding)
        if announcement is not None:
            announcement.cancel()
            await asyncio.gather(announcement, return_exceptions=True)
        if browser is not None:
            browser.force_close()
        for task in state.tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*state.tasks, return_exceptions=True)
