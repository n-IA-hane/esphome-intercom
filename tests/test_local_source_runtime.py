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
                await calls.request_termination(session.call_id, TerminationIntent("test_done"))
        local.async_shutdown_local_softphone_bridge(hass)
        assert not runtime.rtp_port_pool.get("used")
        assert not runtime.rtp_port_pool.get("leases")
        assert not runtime.rtp_port_pool.get("streams")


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
