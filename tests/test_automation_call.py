"""Automation application ownership, real UDP playback and Assist handoff."""

from __future__ import annotations

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.ha.presentation import call_occurrence


from tests.terminal_test_inputs import legacy_intent_from

from custom_components.voip_stack.pbx.call.causes import TerminalReason


import asyncio
import socket
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.automation import automation_call as module
from custom_components.voip_stack.ha.media import media_ports
from custom_components.voip_stack.ha.sip import signaling as sip_runtime
from custom_components.voip_stack.drivers.ws.browser_playback import BrowserPlayback
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.plan.routing import RouteAction
from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite

pytestmark = pytest.mark.ha


async def test_automation_idle_deadline_uses_the_session_resource_owner(application):
    app, registry, _peer, _released = application
    app.arm_deadline()
    timers = [resource for resource in app.session.resources if resource.name.startswith("deadline:automation:")]
    assert len(timers) == 1
    resource, lease = timers[0], app.deadline
    try:
        assert resource in app.session.resources
        assert not lease.closed and not resource.value.closed
    finally:
        app.cancel_deadline()
    assert lease.closed and resource.value.closed
    assert resource not in app.session.resources


@pytest.fixture
async def application(hass, monkeypatch, socket_enabled):
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    configured = MockConfigEntry(domain="voip_stack", version=7, minor_version=7,
                                 data=initialize_duration_config({"advertise_host": "127.0.0.1"}))
    configured.add_to_hass(hass)
    registry = CallRegistry(allow_dark_sessions=True)
    registry.activate()
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.drivers.sip.media_stream import MediaStream
    endpoints = EndpointRegistry()
    configured.runtime_data = VoipStackRuntime(transport_config=entry_transport_config(configured),
        assist_config={}, trunk_config={}, endpoints=endpoints,
        phones=PhoneAdapterRegistry(hass, endpoints), sip=registry)
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    compose_call_runtime(hass, configured.runtime_data)
    from custom_components.voip_stack.ha.composition.application_composition import compose_plan
    from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
    from custom_components.voip_stack.ha.composition.forward_runtime import ForwardRuntime
    from custom_components.voip_stack.ha.composition.application_route import ApplicationRoute
    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    runtime = configured.runtime_data
    from custom_components.voip_stack.ha.composition.automation_application import AutomationRouting
    from custom_components.voip_stack.ha.composition.routing.endpoint_dialing import EndpointDialer
    from custom_components.voip_stack.ha.sip.signaling import enable_reused_tcp_connection, uri_transport
    dialer = EndpointDialer(hass, "127.0.0.1", runtime.transport_config, resolver,
        uri_transport, enable_reused_tcp_connection)
    runtime.automation_commands = AutomationRouting(runtime, resolver, dialer)
    runtime.plan = compose_plan(hass, resolver, "127.0.0.1")
    from custom_components.voip_stack.ha.composition.routing.call_forwarder import bind_forward_admission
    runtime.application_route = ApplicationRoute(bind_forward_admission(ForwardRuntime(
        hass, runtime.transport_config, "127.0.0.1", resolver,
        lambda *_args: (), lambda **_arguments: None, runtime.plan), registry))
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.1", 0))
    peer.setblocking(False)
    # Keep one shared reservation for the caller and any pre-answer packets.
    # The real allocator checks both RTP and RTCP for each media leg.
    released = []
    pool = configured.runtime_data.rtp_port_pool
    reservation = media_ports.reserve_rtp_ports(hass)
    port = reservation.ports[0]
    close_stream = MediaStream.close
    closed_legs = set()
    async def observe_close(stream):
        first = stream.local_port == port and id(stream) not in closed_legs
        if first:
            closed_legs.add(id(stream))
        await close_stream(stream)
        if first:
            released.append(stream.local_port)
    monkeypatch.setattr(MediaStream, "close", observe_close)
    allocate = pool.reserve
    monkeypatch.setattr(pool, "reserve", lambda bounds, **kwargs: (
        reservation if not reservation.released else allocate(bounds, **kwargs)))
    monkeypatch.setattr(module, "call_registry", lambda _h: registry)
    from custom_components.voip_stack.ha.sip import signaling as sip_runtime
    monkeypatch.setattr(sip_runtime, "send_final_response", Mock(return_value=True))
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    invite = SipInvite(
        source_host="127.0.0.1",
        source_port=5060,
        request_uri=sip.SipUri("666", "127.0.0.1", 5060),
        caller_uri=sip.SipUri("caller", "127.0.0.1", 5060),
        target="666",
        caller="Caller",
        call_id="automation-test",
        cseq="1 INVITE",
        remote_sdp=b"v=0\r\nc=IN IP4 127.0.0.1\r\nm=audio 40000 RTP/AVP 96\r\na=rtpmap:96 L16/16000\r\na=ptime:20\r\n",
        send_format=fmt,
        recv_format=fmt,
        remote_rtp_host="127.0.0.1",
        remote_rtp_port=peer.getsockname()[1],
    )
    contact = RosterEntry(
        "Welcome",
        extension="666",
        ha_bridge=True,
        metadata={"virtual_endpoint": "automation", "automation_timeout": 30},
    )
    session = registry.upsert(
        invite.call_id, state="ringing", owner="automation", callee="Welcome"
    )
    registry.set_pending_invite(invite.call_id, invite)
    registry.observe_leg(session.call_id, invite.call_id, kind=LegKind.SIP, role="caller",
        sip_call_id=invite.call_id, state="ringing", generation=session.generation)
    from custom_components.voip_stack.ha.composition.automation_application import attach_automation_application
    app = attach_automation_application(hass, session, invite, contact, "127.0.0.1")
    try:
        yield app, registry, peer, released
    finally:
        await registry.shutdown()
        reservation.release()
        peer.close()


def service(app, *, context=None, **data):
    return ServiceCall(
        app.hass,
        "voip_stack",
        "tts_say",
        {
            "call_id": app.session.call_id,
            "expected_generation": app.session.generation,
            "tts_entity_id": "tts.test",
            "message": "Hello",
            **data,
        },
        context=context or Context(),
    )


def keypad_service(app, **data):
    """A plain keypad wait has no message or provider from the TTS fixture."""
    return ServiceCall(app.hass, "voip_stack", "wait_for_dtmf", {
        "call_id": app.session.call_id, "expected_generation": app.session.generation, **data,
    }, context=Context())


def observe_application_route(monkeypatch, destination, *, invalid_uri=False):
    """Catalog and unavailable transport I/O around real route admission."""
    from custom_components.voip_stack.ha.composition.routing import call_forwarder

    entry = RosterEntry(destination, sip_uri="sip:" if invalid_uri else "sip:target@example.invalid")
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: [entry])
    actual = call_forwarder.async_admit_forward_request
    admissions = []

    async def admitted(runtime, request):
        receipt = await actual(runtime, request)
        admissions.append((request, receipt))
        await receipt.task
        return receipt

    monkeypatch.setattr(call_forwarder, "async_admit_forward_request", admitted)
    return admissions


@pytest.mark.parametrize("target", ["Welcome", "666"])
def test_automation_contact_is_local_even_with_external_trunk(target):
    contact = RosterEntry(
        "Welcome", extension="666", metadata={"virtual_endpoint": "automation", "automation_timeout": 30}
    )
    assert (
        resolve_ha_router(target, [contact], trunk_ready=True).action
        is RouteAction.AUTOMATION
    )


@pytest.mark.parametrize("phone_takeover", [False, True])
async def test_announcement_answers_once_and_sends_complete_pcm(
    application, monkeypatch, phone_takeover
):
    app, registry, peer, released = application
    binding = None
    if phone_takeover:
        from custom_components.voip_stack.ha.automation import automation_context
        from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
        from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
        from custom_components.voip_stack.pbx.call.call_scope import call_belongs_to_endpoint
        registry.release_resource(app.session.call_id, f"automation:{app.session.call_id}", value=app)
        app.session.install_conversation_control('browser_phone')
        registry.transition(app.session.call_id, owner='browser_phone', state="ringing")
        app.session.update_participants(endpoint_id="old-phone", source_endpoint_id="sip-caller",
                                    dest_endpoint_id="old-phone", target_endpoint_id="old-phone")
        endpoints = require_runtime_data(app.hass).endpoints
        endpoints.register(PhoneEndpoint(endpoint_id="old-phone", name="Old phone", kind="browser"))
        endpoints.register(PhoneEndpoint(endpoint_id="sip-caller", name="SIP caller", kind="sip_account",
                                         username="sip-caller"))
        registry.bind_endpoint_registry(endpoints)
        registry.claim_endpoint(app.session.call_id, "old-phone", role="callee")
        registry.claim_endpoint(app.session.call_id, "sip-caller", role="source")
        registry.observe_leg(app.session.call_id, "browser:old-phone", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                             endpoint_id="old-phone", state="ringing")
        fields = call_occurrence.event_fields(registry, app.session.call_id, "ringing")
        execution = automation_context.CallExecution(app.session.token, {
            **fields, "automation_control": "routable",
        }, ringing_guard=(fields["sequence"], app.session.callee))
        binding = module.current_execution.set(execution)
        monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", AsyncMock(return_value="127.0.0.1"))
        original_token = app.session.token
        app, _ = await module.resolve_application_action(service(app))
        assert app.session.token == original_token
        assert app.session.owner == "automation"
        assert app.controller == execution.controller
        assert execution.ringing_guard is None
        assert not call_belongs_to_endpoint(registry, app.session.call_id, "old-phone")
        assert call_belongs_to_endpoint(registry, app.session.call_id, "sip-caller")
    pcm = b"\x80\x01" * 960

    class Stream:
        def async_set_message(self, message):
            assert message == "Hello"

        async def async_stream_result(self):
            for chunk in (pcm[:13], pcm[13:777], pcm[777:]):
                yield chunk

    from homeassistant.components import tts

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args: Stream())
    try:
        await app.say(service(app))
        assert app.answered
        assert sip_runtime.send_final_response.call_count == 1
        received = bytearray()
        async with asyncio.timeout(2):
            while len(received) < len(pcm):
                raw = await asyncio.get_running_loop().sock_recv(peer, 2048)
                packet = rtp.parse_packet(raw)
                # RTP L16 is network byte order, independent of the input PCM.
                if any(packet.payload):
                    swapped = bytearray(len(packet.payload))
                    swapped[::2], swapped[1::2] = (
                        packet.payload[1::2],
                        packet.payload[::2],
                    )
                    received.extend(swapped)
        assert bytes(received) == pcm
        assert app.media._consumer_task is None
    finally:
        await registry.request_termination(
            app.session.call_id, legacy_intent_from(TerminationIntent, "test_done")
        )
        if binding is not None:
            module.current_execution.reset(binding)
    assert len(released) == 1
    assert app.media.transport is None


async def test_call_id_alone_cannot_take_over_a_ringing_phone(application):
    app, registry, _peer, _released = application
    registry.release_resource(app.session.call_id, f"automation:{app.session.call_id}", value=app)
    registry.transition(app.session.call_id, owner='browser_phone', state="ringing")
    try:
        with pytest.raises(ServiceValidationError, match="no call handled"):
            await module.resolve_application_action(service(app))
        assert app.session.owner == 'browser_phone'
        assert registry.resource_for(app.session.call_id, "automation") is None
    finally:
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("answered", [False, True])
async def test_application_hangup_uses_its_controller_without_a_browser_phone(application, monkeypatch, answered):
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.ha.runtime import entry as runtime_data

    app, registry, _peer, _released = application
    monkeypatch.setattr(runtime_data, "call_runtime_artifacts", lambda _h: registry)
    controller = Context()
    app.claim(service(app, context=controller))
    if answered:
        await app.answer()
    call = ServiceCall(app.hass, "voip_stack", "hangup", {
        "call_id": app.session.call_id, "expected_generation": app.session.generation,
    }, context=controller)
    await voip_stack._handle_sip_hangup_service(call)
    assert not app.session.live
    assert app.session.termination_intent.reason == "local_hangup"


@pytest.mark.parametrize("changed", ["answered", "ended", "owner", "generation"])
async def test_phone_takeover_rechecks_call_after_address_resolution(application, monkeypatch, changed):
    from custom_components.voip_stack.ha.automation import automation_context
    from custom_components.voip_stack.pbx.call.session import CallToken

    app, registry, _peer, _released = application
    registry.release_resource(app.session.call_id, f"automation:{app.session.call_id}", value=app)
    registry.transition(app.session.call_id, owner='browser_phone', state="ringing")
    token = app.session.token
    if changed == "generation":
        token = CallToken(token.call_id, token.generation + 1)
    binding = module.current_execution.set(automation_context.CallExecution(token, {"automation_control": "routable"}))

    async def resolve_host(_hass):
        if changed == "answered":
            registry.transition(app.session.call_id, state="in_call")
        elif changed == "owner":
            registry.transition(app.session.call_id, owner="router")
        elif changed == "ended":
            await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "remote_hangup"))
        return "127.0.0.1"

    monkeypatch.setattr("custom_components.voip_stack.ha.configuration.config.async_advertise_host", resolve_host)
    try:
        with pytest.raises(ServiceValidationError, match="no longer an unanswered"):
            await module.resolve_application_action(service(app))
        assert registry.resource_for(app.session.call_id, "automation") is None
        assert app.session.owner != "automation"
    finally:
        module.current_execution.reset(binding)
        barrier = registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        if barrier is not None:
            await barrier


async def test_native_automation_can_hangup_implicitly_after_speaking(application, monkeypatch):
    from custom_components.voip_stack.ha.services import service_handlers as voip_stack
    from custom_components.voip_stack.ha.automation import automation_context
    from custom_components.voip_stack.ha.runtime import entry as runtime_data

    app, registry, _peer, _released = application
    monkeypatch.setattr(runtime_data, "call_runtime_artifacts", lambda _h: registry)
    monkeypatch.setattr(automation_context, "call_registry", lambda _h: registry)
    execution = automation_context.CallExecution(app.session.token, {"automation_control": "routable"})
    binding = module.current_execution.set(execution)
    try:
        app.claim(service(app))
        await app.answer()
        call = automation_context.bind_call_action(ServiceCall(app.hass, "voip_stack", "hangup", {}))
        await voip_stack._handle_sip_hangup_service(call)
        assert not app.session.live
        assert app.media.transport is None
    finally:
        module.current_execution.reset(binding)
        barrier = registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        if barrier is not None:
            await barrier


async def test_browser_announcement_waits_for_current_connection(application, monkeypatch):
    app, registry, _peer, _released = application
    app.playback = BrowserPlayback()
    old_connection, current_connection = object(), object()
    app.playback.attach(old_connection)
    app.playback.attach(current_connection)
    synthesized = asyncio.Event()

    class Stream:
        def async_set_message(self, _message):
            synthesized.set()

        async def async_stream_result(self):
            yield b"\x80\x01" * 320

    from homeassistant.components import tts

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args: Stream())
    task = asyncio.create_task(app.say(service(app)))
    try:
        async with asyncio.timeout(2):
            while not app.answered:
                if task.done():
                    task.result()
                    pytest.fail("Announcement ended before the call was answered")
                await asyncio.sleep(0)
        app.playback.ready(old_connection)
        await asyncio.sleep(0)
        assert not synthesized.is_set()
        app.playback.ready(current_connection)
        app.playback.detach(old_connection)
        async with asyncio.timeout(2):
            await task
        assert synthesized.is_set()
        assert sip_runtime.send_final_response.call_count == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("caller_budget", [30.0, 120.0])
async def test_browser_readiness_after_five_seconds_respects_caller_budget(monkeypatch, caller_budget):
    playback = BrowserPlayback()
    previous, current = object(), object()
    playback.attach(previous)
    playback.attach(current)
    loop = asyncio.get_running_loop()
    actual_time = loop.time
    offset = 0.0

    async def wait_for_owner():
        async with asyncio.timeout(caller_budget):
            await playback.wait_ready()

    task = None
    try:
        with monkeypatch.context() as clock:
            clock.setattr(loop, "time", lambda: actual_time() + offset)
            task = asyncio.create_task(wait_for_owner())
            await asyncio.sleep(0)
            offset = 6.0
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            assert not task.done()
            playback.ready(previous)
            await asyncio.sleep(0)
            assert not task.done()
            playback.ready(current)
            await task
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await playback.close("test_done")


async def test_closed_browser_playback_wakes_waiter():
    playback = BrowserPlayback()
    waiter = asyncio.create_task(playback.wait_ready())
    await asyncio.sleep(0)
    await playback.close("remote_hangup")
    with pytest.raises(ConnectionError, match="ended"):
        await waiter
    with pytest.raises(ConnectionError, match="ended"):
        playback.attach(object())


async def test_wait_for_digits_uses_internal_input_and_ignores_public_event_injection(application):
    from custom_components.voip_stack.ha.web.websocket_api import SIP_DTMF_EVENT

    app, registry, _peer, _released = application
    task = asyncio.create_task(app.wait_for_dtmf(keypad_service(app, max_digits=2, timeout=1)))
    try:
        async with asyncio.timeout(2):
            while not app.answered:
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        payload = {"call_id": app.session.call_id, "generation": app.session.generation, "source_leg": "caller"}
        for event in (
            {**payload, "call_id": "another", "digit": "9"},
            {**payload, "generation": app.session.generation + 1, "digit": "9"},
            {**payload, "digit": "9"},
            {**payload, "digit": "9"},
        ):
            app.hass.bus.async_fire(SIP_DTMF_EVENT, event)
        await asyncio.sleep(0)
        assert not task.done(), "Even a matching public HA event must not acquire keypad input"
        for digit in "42":
            app.handle_dtmf("left", digit, "sip_info")
        assert await task == {"status": "received", "digits": "42"}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("finish", ["gap", "total", "hangup"])
async def test_dtmf_inter_digit_deadline_resets_and_releases(application, finish):
    from custom_components.voip_stack.ha.configuration.const import SIP_DTMF_EVENT

    app, registry, _peer, _released = application
    initial_listeners = app.hass.bus.async_listeners().get(SIP_DTMF_EVENT, 0)
    total = 0.3 if finish == "total" else 2
    task = asyncio.create_task(app.wait_for_dtmf(keypad_service(
        app, max_digits=8, timeout=total, inter_digit_timeout=0.2)))
    try:
        async with asyncio.timeout(2):
            while not app.answered:
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        acquisition = app.session.dtmf_input.active
        app.handle_dtmf("left", "4", "sip_info")
        await asyncio.sleep(0.12)
        app.handle_dtmf("left", "2", "sip_info")
        await asyncio.sleep(0.12)
        assert not task.done(), "The second digit must renew the inter-digit deadline"
        if finish == "hangup":
            await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            await asyncio.gather(task, return_exceptions=True)
        else:
            # A continuing stream cannot extend the original total limit.
            if finish == "total":
                app.handle_dtmf("left", "3", "sip_info")
            async with asyncio.timeout(0.25):
                result = await task
            assert result == {"status": "timeout", "digits": "423" if finish == "total" else "42"}
        assert not acquisition.current and app.session.dtmf_input.active is None
        assert app.hass.bus.async_listeners().get(SIP_DTMF_EVENT, 0) == initial_listeners
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if (remaining := registry.get_session(app.session.call_id)) is not None and remaining.live:
            await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("digits", ["1", "111"])
async def test_ivr_selection_finishes_on_digit_gap_without_end_key(application, digits):

    app, registry, _peer, _released = application
    task = asyncio.create_task(app.wait_for_dtmf(keypad_service(
        app, max_digits=32, timeout=2, inter_digit_timeout=0.1, terminator="")))
    try:
        async with asyncio.timeout(2):
            while not app.answered:
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        for digit in digits:
            app.handle_dtmf("left", digit, "sip_info")
            await asyncio.sleep(0)
            assert not task.done(), "A menu prefix must not consume an extension"
        async with asyncio.timeout(1):
            result = await task
        assert result == {"status": "timeout", "digits": digits}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("digits", ["1", "111"])
@pytest.mark.parametrize("transport", ["sip_info", "rtp_event"])
async def test_native_keypad_defaults_collect_the_sequence_until_pause(application, digits, transport):
    from custom_components.voip_stack.core.media import negotiator
    from custom_components.voip_stack.ha.services import services
    from custom_components.voip_stack.ha.sip.in_dialog import call_digits

    app, registry, peer, _released = application
    if transport == "rtp_event":
        offer = (app.invite.remote_sdp.replace(b"RTP/AVP 96", b"RTP/AVP 96 100")
                 + b"a=rtpmap:100 telephone-event/8000\r\na=fmtp:100 0-15\r\n")
        events = negotiator.negotiate_dtmf(offer,
            send_clock_rate=app.invite.send_format.rtp_clock_rate,
            receive_clock_rate=app.invite.recv_format.rtp_clock_rate)
        app.invite = replace(app.invite, remote_sdp=offer, dtmf_direction=events)
        registry.set_pending_invite(app.session.call_id, app.invite)
    await services.async_register_services(app.hass, {"wait_for_dtmf": module.async_wait_for_dtmf})
    task = asyncio.create_task(app.hass.services.async_call("voip_stack", "wait_for_dtmf", {
        "call_id": app.session.call_id,
        "expected_generation": app.session.generation,
    }, blocking=True, return_response=True))
    try:
        async with asyncio.timeout(2):
            while not app.answered or app.session.dtmf_input.active is None:
                await asyncio.sleep(0)
        started = app.hass.loop.time()
        for index, digit in enumerate(digits):
            if transport == "sip_info":
                request = sip.parse_message(sip.build_request("INFO", "sip:666@127.0.0.1", [
                    ("Call-ID", app.session.call_id),
                    ("Content-Type", "application/dtmf-relay"),
                ], f"Signal={digit}\r\nDuration=160\r\n".encode()))
                await call_digits(app.hass).handle_sip_info(request, ("127.0.0.1", 5060), "udp")
            else:
                from custom_components.voip_stack.core.dtmf import build_telephone_event_payload

                packet = rtp.build_packet(rtp.RtpPacket(payload_type=100, sequence=index + 1,
                    timestamp=1000 + index * 1600, ssrc=123,
                    payload=build_telephone_event_payload(digit, duration=160, end=True)))
                await app.hass.loop.sock_sendto(peer, packet, ("127.0.0.1", app.media.local_rtp_port))
            await asyncio.sleep(0.05)
            assert not task.done(), "A menu prefix must not consume a longer extension"
        async with asyncio.timeout(4):
            result = await task
        assert result == {"status": "timeout", "digits": digits}
        assert app.hass.loop.time() - started >= 3
        assert app.session.dtmf_input.active is None
        assert app.session.live
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_direct_keypad_defaults_treat_hash_as_a_digit_until_pause(application):
    app, registry, _peer, _released = application
    task = asyncio.create_task(app.wait_for_dtmf(keypad_service(app)))
    try:
        async with asyncio.timeout(2):
            while not app.answered or app.session.dtmf_input.active is None:
                await asyncio.sleep(0)
        for digit in "1#1":
            app.handle_dtmf("left", digit, "sip_info")
            await asyncio.sleep(0)
            assert not task.done()
        async with asyncio.timeout(4):
            assert await task == {"status": "timeout", "digits": "1#1"}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("options,digits,expected", [
    ({"max_digits": 1}, "12", {"status": "received", "digits": "1"}),
    ({"max_digits": 8, "terminator": "#"}, "12#", {"status": "received", "digits": "12"}),
    ({"max_digits": 8, "terminator": "*"}, "12*", {"status": "received", "digits": "12"}),
    ({"max_digits": 8, "inter_digit_timeout": .1, "terminator": ""}, "12",
     {"status": "timeout", "digits": "12"}),
    ({"max_digits": 8, "timeout": .1, "inter_digit_timeout": 1, "terminator": ""}, "1",
     {"status": "timeout", "digits": "1"}),
])
async def test_native_keypad_explicit_options_keep_their_response(application, options, digits, expected):
    from custom_components.voip_stack.ha.services import services

    app, registry, _peer, _released = application
    await services.async_register_services(app.hass, {"wait_for_dtmf": module.async_wait_for_dtmf})
    task = asyncio.create_task(app.hass.services.async_call("voip_stack", "wait_for_dtmf", {
        "call_id": app.session.call_id,
        "expected_generation": app.session.generation,
        **options,
    }, blocking=True, return_response=True))
    try:
        async with asyncio.timeout(2):
            while not app.answered or app.session.dtmf_input.active is None:
                await asyncio.sleep(0)
        for digit in digits:
            if task.done():
                break
            app.handle_dtmf("left", digit, "sip_info")
            await asyncio.sleep(0)
        async with asyncio.timeout(1):
            assert await task == expected
        assert app.session.dtmf_input.active is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_direct_keypad_default_limit_collects_thirty_two_digits(application):
    app, registry, _peer, _released = application
    task = asyncio.create_task(app.wait_for_dtmf(keypad_service(app)))
    digits = "1" * 31 + "2"
    try:
        async with asyncio.timeout(2):
            while not app.answered or app.session.dtmf_input.active is None:
                await asyncio.sleep(0)
        for index, digit in enumerate(digits):
            app.handle_dtmf("left", digit, "sip_info")
            await asyncio.sleep(0)
            if index < 31:
                assert not task.done()
        async with asyncio.timeout(1):
            assert await task == {"status": "received", "digits": digits}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_keypad_omitted_total_timeout_still_reads_the_live_pbx_policy(application):
    from custom_components.voip_stack.pbx.plan.durations import CONF_SERVICE_TIMEOUTS
    from custom_components.voip_stack.ha.services import services

    app, registry, _peer, _released = application
    entry = app.hass.config_entries.async_entries("voip_stack")[0]
    data = {**entry.data, CONF_SERVICE_TIMEOUTS: {
        **entry.data[CONF_SERVICE_TIMEOUTS], "dtmf_timeout": .1}}
    app.hass.config_entries.async_update_entry(entry, data=data)
    await services.async_register_services(app.hass, {"wait_for_dtmf": module.async_wait_for_dtmf})
    task = asyncio.create_task(app.hass.services.async_call("voip_stack", "wait_for_dtmf", {
        "call_id": app.session.call_id,
        "expected_generation": app.session.generation,
    }, blocking=True, return_response=True))
    try:
        async with asyncio.timeout(1):
            assert await task == {"status": "timeout", "digits": ""}
        assert app.session.dtmf_input.active is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


@pytest.mark.parametrize("failure_stage", ["source", "readiness"])
async def test_browser_forward_preparation_failure_preserves_original_playback(application, monkeypatch, failure_stage):
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
    from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
    from .test_browser_application_rollback_ha import prepare_forward, audio_identity

    app, registry, playback, target, _events, unsubscribe, _runtime = await prepare_forward(application)
    audio = app.media.audio_leg
    original = audio_identity(audio)
    endpoint = prepare_document_endpoint(app.hass, app.session, target.endpoint_id, "selected-document")
    try:
        if failure_stage == "source":
            # Fault injection is at the permanent port contract, not inside the
            # membership algorithm. Preparation must preserve its old consumer.
            def unavailable_consumer(*_args, **_kwargs):
                raise RuntimeError("source media witness")
            monkeypatch.setattr(audio, "prepare_consumer", unavailable_consumer)
            with pytest.raises(RuntimeError, match="source media witness"):
                await prepare_participant_connection(app.session,
                    app.source_driver, endpoint.leg.driver)
        else:
            socket = object()
            endpoint.playback.attach(socket)
            wait = asyncio.create_task(endpoint.wait_ready())
            await asyncio.sleep(0)
            endpoint.playback.detach(socket)
            with pytest.raises(ConnectionError, match="connection ended"):
                await wait
        await endpoint.rollback()
        assert registry.resource_for(app.session.call_id, "browser_playback") is playback
        assert sum(resource.name == f"browser_playback:{app.session.call_id}"
            for resource in app.session.resources) == 1
        assert audio_identity(audio) == original and audio.attachment.current
        assert app.media is not None and not app.media.closed.is_set()
        assert app.session.live
    finally:
        await endpoint.rollback()
        unsubscribe()
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_local_announcement_decodes_negotiated_rtp_dtmf_once(application):
    app, registry, peer, _released = application
    from custom_components.voip_stack.core.media import negotiator
    offer = app.invite.remote_sdp.replace(b"RTP/AVP 96", b"RTP/AVP 96 100") + b"a=rtpmap:100 telephone-event/8000\r\na=fmtp:100 0-15\r\n"
    events = negotiator.negotiate_dtmf(offer,
        send_clock_rate=app.invite.send_format.rtp_clock_rate,
        receive_clock_rate=app.invite.recv_format.rtp_clock_rate)
    app.invite = replace(app.invite, remote_sdp=offer, dtmf_direction=events)
    registry.set_pending_invite(app.session.call_id, app.invite)
    try:
        await app.answer()
        received = []
        app.media.on_dtmf = lambda side, digit, transport: received.append((side, digit, transport))
        packet = rtp.build_packet(rtp.RtpPacket(payload_type=100, sequence=1, timestamp=1000, ssrc=123, payload=b"\x01\x80\x00\xa0"))
        await app.hass.loop.sock_sendto(peer, packet, ("127.0.0.1", app.media.local_rtp_port))
        await app.hass.loop.sock_sendto(peer, packet, ("127.0.0.1", app.media.local_rtp_port))
        async with asyncio.timeout(1):
            while not received:
                await asyncio.sleep(0)
        assert received == [("left", "1", "rtp_event")]
        assert app.media.counters["drop_payload"] == 0
    finally:
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_competing_automation_and_stale_generation_are_rejected(application):
    app, registry, _peer, _released = application
    first = service(app)
    app.claim(first)
    app.claim(first)
    with pytest.raises(ServiceValidationError, match="Another automation"):
        app.claim(service(app))
    with pytest.raises(ServiceValidationError, match="ended or changed"):
        app.claim(service(app, expected_generation=app.session.generation + 1))
    await registry.request_termination(
        app.session.call_id, legacy_intent_from(TerminationIntent, "test_done")
    )


async def test_hangup_cancels_blocked_tts_provider(application, monkeypatch):
    app, registry, _peer, released = application
    entered = asyncio.Event()

    class Stream:
        def async_set_message(self, _message):
            pass

        async def async_stream_result(self):
            entered.set()
            await asyncio.Event().wait()
            yield b""

    from homeassistant.components import tts

    monkeypatch.setattr(tts, "async_create_stream", lambda *_args: Stream())
    task = asyncio.create_task(app.say(service(app)))
    await asyncio.wait_for(entered.wait(), 2)
    await registry.request_termination(
        app.session.call_id, legacy_intent_from(TerminationIntent, "remote_hangup")
    )
    result = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(result[0], asyncio.CancelledError)
    assert len(released) == 1
    assert app.deadline is None


async def test_provider_error_allows_same_automation_to_forward(
    application, monkeypatch
):
    app, registry, _peer, _released = application
    from homeassistant.components import tts

    monkeypatch.setattr(
        tts,
        "async_create_stream",
        Mock(side_effect=RuntimeError("provider unavailable")),
    )
    call = service(app)
    try:
        with pytest.raises(RuntimeError, match="provider unavailable"):
            await app.say(call)
        admissions = observe_application_route(monkeypatch, "Assist")
        await app.forward("Assist")
        assert len(admissions) == 1
        request, receipt = admissions[0]
        assert request.call_id == app.session.call_id and request.destination == "Assist"
        assert request.on_failure == "resume" and request.ring_timeout is None and not request.trunk_id
        assert receipt.session is app.session and receipt.task.done()
        assert receipt.task.result().cause is TerminalReason.TRANSPORT_UNREACHABLE
        assert app.policy.call.current and app.session.live
    finally:
        await registry.request_termination(
            app.session.call_id, legacy_intent_from(TerminationIntent, "test_done")
        )


async def test_confirmed_call_handoff_changes_owner_without_second_answer(application):
    from custom_components.voip_stack.drivers.sip.inbound_answer import async_commit_runtime_answer

    app, registry, _peer, released = application
    try:
        await app.answer()
        assert app.session.answer_committed
        sender = Mock(return_value=True)
        result = await async_commit_runtime_answer(
            registry,
            app.session.call_id,
            "",
            send_final_response=sender,
            owner="assist",
            callee="Assistant",
            route_kind="assist",
            response_already_sent=True,
        )
        assert result.committed and not result.response_sent
        assert app.session.owner == "assist"
        sender.assert_not_called()
    finally:
        await registry.request_termination(
            app.session.call_id, legacy_intent_from(TerminationIntent, "test_done")
        )
    assert len(released) == 1


async def test_forward_to_another_automation_reuses_media_and_releases_old_controller(application, monkeypatch):
    from pytest_homeassistant.common import MockConfigEntry
    from custom_components.voip_stack.ha.composition.routing import call_forwarder
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime

    app, registry, peer, released = application
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(app.hass)
    entry.runtime_data = VoipStackRuntime(
        transport_config={}, assist_config={}, trunk_config={},
        endpoints=EndpointRegistry(), phones=None, sip=registry,
    )
    next_contact = RosterEntry("Next", extension="777", metadata={"virtual_endpoint": "automation", "automation_timeout": 30})
    requested = asyncio.Event()
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
    unsubscribe = app.hass.bus.async_listen(CALL_EVENT, lambda event: (
        requested.set() if event.data.get("event_type") == "automation_requested"
        and event.data.get("call_id") == app.session.call_id else None))
    monkeypatch.setattr(call_forwarder, "_call_registry", lambda _h: registry)
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: [next_contact])
    forbidden = Mock(side_effect=AssertionError("A local application must not dial a new SIP leg"))
    from tests.route_test_inputs import route_runtime
    from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
    runtime = route_runtime(app.hass, require_runtime_data(app.hass),
        browser_legs_for_member=forbidden, prepare_outbound_leg=forbidden)
    try:
        await app.answer()
        original_media, original_transport = app.media, app.media.transport
        app.controller = "previous-execution"
        await call_forwarder.bind_forward_admission(runtime, registry).forward(
            call_id=app.session.call_id, destination="Next",
        )
        task = registry.task_for(app.session.call_id, "forward")
        if task is not None:
            await task
        # Audio workers intentionally stay alive for the conversation. Wait
        # for this handoff's event rather than every task in Home Assistant.
        await asyncio.wait_for(requested.wait(), 2)
        assert registry.resource_for(app.session.call_id, "automation") is app
        assert app.session.owner == "automation"
        assert app.session.callee == "Next"
        assert app.controller == ""
        assert app.media is original_media
        assert app.media.transport is original_transport
        assert sip_runtime.send_final_response.call_count == 1

        pcm = b"\x11\x00" * 320

        async def samples():
            yield pcm

        await app.media.play_pcm_stream(samples())
        async with asyncio.timeout(2):
            while True:
                packet = rtp.parse_packet(await app.hass.loop.sock_recv(peer, 2048))
                if any(packet.payload):
                    assert packet.payload == b"\x00\x11" * 320
                    break
    finally:
        unsubscribe()
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
    assert len(released) == 1


async def test_inactivity_without_fallback_terminates_call(application):
    app, registry, _peer, _released = application
    await app.expire()
    await app.session.terminate(legacy_intent_from(TerminationIntent, "test_done"))
    assert not registry.is_generation_current(
        app.session.call_id, app.session.generation
    )


async def test_invalid_fallback_does_not_rearm_forever(application, monkeypatch):
    from dataclasses import replace

    app, registry, _peer, _released = application
    app.contact = replace(
        app.contact,
        metadata={**app.contact.metadata, "fallback_destination": "Missing"},
    )
    app.policy.settings = replace(app.policy.settings, fallback="Missing")
    # The configured alias reaches the real Plan's malformed-destination
    # rejection, preserving the original fallback-exception terminal oracle.
    admissions = observe_application_route(monkeypatch, "Missing", invalid_uri=True)
    await app.expire()
    await app.session.terminate(legacy_intent_from(TerminationIntent, "test_done"))
    assert app.deadline is None
    assert app.session.termination_intent.reason == "route_failed"
    assert app.session.termination_intent.detail == "fallback_failed"
    assert not admissions


async def test_named_contact_without_extension_can_be_selected():
    contact = RosterEntry("Reception", metadata={"virtual_endpoint": "automation", "automation_timeout": 30})
    assert (
        resolve_ha_router("Reception", [contact], trunk_ready=True).action
        is RouteAction.AUTOMATION
    )
    assert (
        resolve_ha_router("666", [contact], trunk_ready=True).action
        is RouteAction.TRUNK
    )


@pytest.mark.parametrize(
    "metadata",
    [
        {"virtual_endpoint": "automation", "automation_timeout": 0},
        {"virtual_endpoint": "automation", "automation_timeout": 301},
    ],
)
def test_imported_automation_contacts_reject_unbounded_timeouts(metadata):
    from custom_components.voip_stack.pbx.plan.roster import RosterError, parse_roster_json

    with pytest.raises(RosterError):
        parse_roster_json([{"name": "Reception", "metadata": metadata}])


@pytest.mark.parametrize("owner", ["automation", "assist", "bridge"])
async def test_confirmed_native_answer_does_not_reclaim_newer_control(application, owner):
    app, registry, _peer, _released = application
    await app.answer()
    session, driver = app.session, app.source_driver
    native_leg = driver.leg
    assert registry.observe_leg(session.call_id, driver.leg_id, kind=LegKind.SIP, role="caller",
        state="in_call", endpoint_id="native-caller")
    assert native_leg is driver.leg and driver.answered
    captured = session.control
    session.install_conversation_control(owner)
    registry.transition(session.call_id, state="in_call", owner=owner, callee="Application")
    current, media = session.control, app.media
    assert current is not captured
    # The retained, already answered SIP driver can complete again after a
    # new relation commits. Its old connected-party text is not authority to
    # republish control, endpoint membership or the current application name.
    result = await driver.answer(connected_party="Old dialed name", route_kind="direct")
    assert result.committed and not result.response_sent
    assert session.control is current and session.owner == owner
    assert session.callee == "Application" and app.media is media
    assert sip_runtime.send_final_response.call_count == 1
    assert find_document_participant(session, "caller-browser") is None
    assert session.legs[driver.leg_id] is native_leg
    assert native_leg.endpoint_id == "native-caller" and native_leg.driver is driver
    await registry.request_termination(
        session.call_id, legacy_intent_from(TerminationIntent, "test_done")
    )


async def test_tcp_reset_releases_listener_connection_without_unhandled_error(
    socket_enabled,
):
    import struct
    from custom_components.voip_stack.drivers.sip.sip_listener import SipTcpServer

    server = SipTcpServer(
        host="127.0.0.1",
        port=0,
        local_ip="127.0.0.1",
        local_rtp_port=40000,
        supported_formats=[sdp.RtpPcmFormat(96, "L16", 16000, 1, 20).audio_format],
        on_invite=AsyncMock(),
    )
    assert await server.start()
    try:
        _reader, writer = await asyncio.open_connection(
            "127.0.0.1", server.server.sockets[0].getsockname()[1]
        )
        async with asyncio.timeout(2):
            while not server._client_tasks:
                await asyncio.sleep(0)
        tasks = list(server._client_tasks)
        writer.get_extra_info("socket").setsockopt(
            socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
        )
        writer.transport.abort()
        results = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), 2
        )
        assert results == [None]
        assert not server._client_tasks
        assert not server._writers
    finally:
        await server.stop()


async def test_tts_confirms_existing_trunk_early_media(application):
    app, registry, _peer, _released = application
    reservation = media_ports.reserve_rtp_ports(app.hass)
    registry.attach_media(
        app.session.call_id,
        {
            "rtp_reservation": reservation,
            "local_rtp_port": reservation.ports[0],
            "final_response_sent": False,
        },
        provisional=True,
    )
    try:
        await app.answer()
        assert registry.resource_for(app.session.call_id, "preanswered")[
            "final_response_sent"
        ]
        assert app.session.answer_committed
        assert sip_runtime.send_final_response.call_count == 1
    finally:
        await registry.request_termination(
            app.session.call_id, legacy_intent_from(TerminationIntent, "test_done")
        )


async def test_resuming_unchanged_application_emits_no_call_or_state_event(application):
    app, registry, _peer, _released = application
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
    await asyncio.sleep(0)
    events = []
    unsubscribe = app.hass.bus.async_listen(CALL_EVENT, lambda event: events.append(event.data))
    before = app.session.committed_state
    try:
        await app.resume()
        await asyncio.sleep(0)
        assert events == []
        assert app.session.committed_state == before
        assert app.session.call_activities == before.activities
        timers = [resource for resource in app.session.resources if resource.name.startswith("deadline:automation:")]
        assert len(timers) == 1 and not app.deadline.closed
        assert timers[0] in app.session.resources
    finally:
        unsubscribe()
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_announcement_handoff_keeps_the_same_rtp_sender_state(application):
    app, registry, _peer, _released = application
    try:
        await app.answer()
        source = app.media.rtp_source
        provisional = registry.resource_for(app.session.call_id, "preanswered")
        assert provisional["audio_rtp_source"] is source
        await app.release_media_for_forward()
        assert app.media is None
        assert provisional["audio_rtp_source"] is source
    finally:
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_wait_unanswered_keeps_ringing_without_answer_or_media(application):
    app, registry, peer, released = application
    app.policy.settings = replace(app.policy.settings, idle_timeout=1)
    app.arm_deadline()
    try:
        await app.wait_unanswered(service(app, duration=1.1))
        assert app.session.live and app.session.state == 'ringing'
        assert not app.answered and app.media is None
        sip_runtime.send_final_response.assert_not_called()
        with pytest.raises(BlockingIOError):
            peer.recv(2048)
        assert released == []
        assert app.operation is None and not app.lock.locked()
    finally:
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, 'test_done'))
    assert app.deadline is None


async def test_caller_cancel_interrupts_unanswered_wait(application):
    app, registry, _peer, released = application
    task = asyncio.create_task(app.wait_unanswered(service(app, duration=60)))
    async with asyncio.timeout(2):
        while app.operation is None:
            await asyncio.sleep(0)
    await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, 'remote_cancelled'))
    result, = await asyncio.gather(task, return_exceptions=True)
    assert isinstance(result, asyncio.CancelledError)
    assert app.operation is None and app.deadline is None
    assert not app.answered and app.media is None and released == []
    sip_runtime.send_final_response.assert_not_called()


@pytest.mark.parametrize("termination", [True, False])
async def test_unanswered_wait_resumption_distinguishes_call_cancel_from_control_revocation(
    application, monkeypatch, termination,
):
    app, registry, _peer, released = application
    from tests.support.virtual_clock import VirtualClock
    clock = registry.clock = VirtualClock()
    task = asyncio.create_task(app.wait_unanswered(service(app, duration=60)))
    async with asyncio.timeout(1):
        while not clock.pending:
            await asyncio.sleep(0)
    # Wake the real owned operation, then revoke authority before it resumes.
    clock.advance(60)
    if termination:
        cleanup = registry.request_termination(app.session.call_id,
            TerminationIntent(TerminalReason.CANCELLED, detail="remote_cancelled"))
    else:
        app.session.install_conversation_control("router")
        registry.transition(app.session.call_id, owner="router", state="ringing")
        cleanup = None
    result, = await asyncio.gather(task, return_exceptions=True)
    if cleanup is not None:
        await cleanup
    assert isinstance(result, asyncio.CancelledError if termination else ServiceValidationError)
    assert app.session.live is not termination
    assert app.operation is None and app.deadline is None and not app.lock.locked()
    assert not app.answered and app.media is None and released == []
    sip_runtime.send_final_response.assert_not_called()


async def test_terminal_call_rejects_a_new_automation_action_instead_of_cancelling_it(application):
    app, registry, _peer, released = application
    await registry.request_termination(app.session.call_id,
        TerminationIntent(TerminalReason.CANCELLED, detail="remote_cancelled"))
    operation = AsyncMock()
    with pytest.raises(ServiceValidationError, match="ended or changed owner"):
        await app.run_operation(service(app), operation, timeout=None)
    operation.assert_not_called()
    assert app.operation is None and not app.lock.locked()
    assert not app.answered and app.media is None and released == []


async def test_unanswered_wait_rejects_an_already_answered_call(application):
    app, registry, _peer, _released = application
    app.answered = True
    try:
        with pytest.raises(ServiceValidationError, match='unanswered'):
            await app.wait_unanswered(service(app, duration=1))
        assert not app.controller
        assert app.operation is None
    finally:
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, 'test_done'))


async def test_wait_then_forward_does_not_answer_early(application, monkeypatch):
    app, registry, _peer, _released = application
    admissions = observe_application_route(monkeypatch, "Reception")
    try:
        await app.wait_unanswered(service(app, duration=1))
        await app.forward('Reception')
        assert len(admissions) == 1
        request, receipt = admissions[0]
        assert request.call_id == app.session.call_id and request.destination == "Reception"
        assert request.on_failure == "resume" and request.ring_timeout is None and not request.trunk_id
        assert receipt.session is app.session and receipt.task.done()
        assert receipt.task.result().cause is TerminalReason.TRANSPORT_UNREACHABLE
        assert not app.answered and app.media is None
        sip_runtime.send_final_response.assert_not_called()
    finally:
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, 'test_done'))


@pytest.mark.parametrize("source_kind", ["browser", "sip_account"])
@pytest.mark.parametrize("route_kind", ["direct", "transfer", "automation"])
async def test_native_ha_script_waits_without_call_id_then_finishes_unanswered(
    application, monkeypatch, source_kind, route_kind,
):
    from homeassistant.helpers.script import Script
    from homeassistant.helpers.trigger import TriggerConfig
    from custom_components.voip_stack.ha.automation import automation_context
    from custom_components.voip_stack import trigger
    from custom_components.voip_stack.ha.services import services
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.ha.runtime.entry import require_runtime_data

    app, registry, _peer, _released = application
    registry.transition(app.session.call_id, route_kind=route_kind)
    directory = require_runtime_data(app.hass).endpoints
    directory.register(PhoneEndpoint("caller-account", "Caller account", kind=source_kind,
        username="caller-account", availability="available"))
    registry.bind_endpoint_registry(directory)
    with registry.state_operation():
        from custom_components.voip_stack.pbx.call.origin import CallOrigin
        app.session.update_participants(source_endpoint_id="caller-account")
        app.session.set_routing(origin=CallOrigin(ingress="extension", origin="extension"))
        registry.claim_endpoint(app.session.call_id, "caller-account", role="source")
        registry.observe_leg(app.session.call_id,
            "browser:caller-account" if source_kind == "browser" else app.session.call_id,
            kind=LegKind.BROWSER if source_kind == 'browser' else LegKind.SIP, role='browser_phone' if source_kind == "browser" else "caller",
            endpoint_id="caller-account", state="ringing")
    origin, permissions = app.session.routing_origin, app.session.routing_permissions
    requests = []
    unsubscribe = app.hass.bus.async_listen(trigger.CALL_EVENT, lambda event:
        requests.append(event.data) if event.data.get("event_type") == "automation_requested" else None)
    monkeypatch.setattr(automation_context, 'call_registry', lambda _: registry)
    monkeypatch.setattr(trigger, 'call_registry', lambda _: registry)
    await services.async_register_services(app.hass, {'wait_unanswered': module.async_wait_unanswered})
    script = Script(app.hass, [{'action':'voip_stack.wait_unanswered','data':{'duration':1}}], 'Unanswered test', 'automation')
    finished = asyncio.Event()
    tasks = []
    def runner(payload, description, context):
        assert payload["call"]["callee"] == "Welcome"
        assert payload["call"]["event_type"] == "automation_requested"
        task = app.hass.async_create_task(script.async_run({'trigger':payload}, context))
        tasks.append(task)
        task.add_done_callback(lambda _: finished.set())
        return task
    subject = trigger.VoipCallTrigger(app.hass, TriggerConfig('voip_stack.call_received',
        options={'destination':'Welcome', 'ingress': 'extension'}))
    detach = await subject.async_attach_runner(runner)
    committed = []
    remove_commits = registry.subscribe_committed(committed.append)
    try:
        module.queue_automation_request(app)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(requests) == 1
        assert requests[0]["direction"] == "incoming"
        assert requests[0]["route_kind"] == route_kind
        assert requests[0]["call_id"] == app.session.call_id
        assert requests[0]["generation"] == app.session.generation
        assert (app.session.routing_origin, app.session.routing_permissions) == (origin, permissions)
        await asyncio.wait_for(finished.wait(),3)
        await app.hass.async_block_till_done()
        await asyncio.wait_for(app.session.terminated.wait(), 3)
        terminal = [record for record in committed
            if record.snapshot.call_id == app.session.call_id
            and record.snapshot.generation == app.session.generation
            and record.snapshot.termination_intent is not None]
        assert len(terminal) == 1
        assert terminal[0].snapshot.termination_intent.reason is TerminalReason.TIMEOUT
        assert terminal[0].snapshot.termination_intent.initiator.value == "timeout"
        assert app.session.terminated.is_set()
        assert app.controller and not app.answered and app.media is None
        sip_runtime.send_final_response.assert_not_called()
    finally:
        unsubscribe()
        detach()
        remove_commits()
        cleanup = registry.request_termination(app.session.call_id,
            legacy_intent_from(TerminationIntent, 'test_done'))
        if cleanup is not None:
            await cleanup


async def test_new_input_wait_clears_previous_digits_even_when_cancelled(application):
    from custom_components.voip_stack.ha.automation.automation_context import CallExecution, current_execution

    app, registry, _peer, _released = application
    execution = CallExecution(app.session.token, {})
    binding = current_execution.set(execution)
    first = second = None
    try:
        first = asyncio.create_task(app.wait_for_dtmf(keypad_service(app, max_digits=2, timeout=1)))
        async with asyncio.timeout(2):
            while not app.answered:
                await asyncio.sleep(0)
        await asyncio.sleep(0)
        for digit in '42':
            app.handle_dtmf('left', digit, 'sip_info')
        assert await first == {'status': 'received', 'digits': '42'}
        assert execution.dtmf_result['digits'] == '42'
        second = asyncio.create_task(app.wait_for_dtmf(keypad_service(app, timeout=1)))
        async with asyncio.timeout(2):
            while execution.dtmf_result is not None:
                await asyncio.sleep(0)
        await registry.request_termination(app.session.call_id, legacy_intent_from(TerminationIntent, 'test_done'))
        await asyncio.gather(second, return_exceptions=True)
        assert execution.dtmf_result is None
    finally:
        current_execution.reset(binding)
        for task in (first, second):
            if task is not None:
                task.cancel()
        await asyncio.gather(*(task for task in (first, second) if task is not None), return_exceptions=True)
