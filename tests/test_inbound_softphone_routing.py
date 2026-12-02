"""Inbound browser routing observed through the real registry and HA projector."""

import asyncio

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.call_projection import bind_state_publisher, project_session_termination
from custom_components.voip_stack.const import CALL_EVENT
from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.inbound_routing import softphone
from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.runtime_data import VoipStackRuntime
from custom_components.voip_stack.router import RouteAction, RouteDecision
from custom_components.voip_stack.sip_listener import SipInvite

pytestmark = pytest.mark.ha


@pytest.fixture
async def routing(hass):
    endpoints = EndpointRegistry()
    for identity, kind in (("esp", "esphome"), ("browser", "browser"), ("default", "browser")):
        endpoints.register(PhoneEndpoint(endpoint_id=identity, name=identity,
            kind=kind, device_id=f"{identity}-device", availability="available",
            capabilities=frozenset({"audio"})))
    registry = SipEndpointRuntime()
    registry.activate()
    registry.bind_endpoint_registry(endpoints)
    runtime = VoipStackRuntime(transport_config={}, assist_config={}, trunk_config={},
                              endpoints=endpoints, phones=None, sip=registry)
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    entry.runtime_data = runtime
    registry.bind_termination_observer(lambda session, intent: project_session_termination(hass, session, intent))
    bind_state_publisher(hass, registry)
    events = []
    unsub = hass.bus.async_listen(CALL_EVENT, lambda event: events.append(event.data))
    try:
        yield runtime, events
    finally:
        unsub()
        await registry.shutdown()


def _invite():
    audio = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    remote = sdp.build_offer_directional("192.0.2.20", "192.0.2.20", 42000,
        [audio.audio_format], [audio.audio_format]).encode()
    return SipInvite(source_host="192.0.2.20", source_port=5060,
        request_uri=sip.parse_sip_uri("sip:HA@192.0.2.10"),
        caller_uri=sip.parse_sip_uri("sip:ESP@192.0.2.20"),
        target="HA", caller="ESP", call_id="call-1", cseq="1 INVITE",
        remote_sdp=remote, send_format=audio, recv_format=audio,
        remote_rtp_host="192.0.2.20", remote_rtp_port=42000)


def _decision():
    return RouteDecision(RouteAction.ANSWER_HA, sip_uri="sip:ha@example.invalid")


async def test_deferred_browser_answer_rings_and_claims_source(hass, routing):
    runtime, events = routing
    registry = runtime.sip
    deferred = []

    def defer(invite, **values):
        deferred.append(values)
        softphone.defer_invite(hass, invite, **values)

    result = softphone.defer_browser_softphone_invite(hass=hass, registry=registry,
        invite=_invite(), decision=_decision(), resolved_callee="HA",
        source_endpoint=runtime.endpoints.get("esp"), target_endpoint=runtime.endpoints.get("browser"),
        defer_invite=defer)
    assert result.status == 180 and result.defer_final
    await hass.async_block_till_done()
    session = registry.get_session("call-1")
    assert session.endpoint_claims["esp"] == "source"
    assert session.endpoint_claims["browser"] == "destination"
    assert deferred[0]["endpoint_id"] == "browser"
    assert deferred[0]["endpoint_device_id"] == "browser-device"
    projected = [event for event in events if event.get("endpoint_id") == "browser"]
    assert projected[-1]["state"] == "ringing"
    assert projected[-1]["call_id"] == session.call_id
    assert runtime.softphones["browser"]["state"] == "ringing"


async def test_deferred_browser_answer_releases_busy_call(hass, routing):
    runtime, _events = routing
    registry = runtime.sip
    existing = registry.upsert("existing", owner="bridge", state="in_call")
    registry.claim_endpoint(existing.call_id, "browser", role="destination")
    deferred = []

    def defer(invite, **values):
        softphone.defer_invite(hass, invite, **values)
        deferred.append(True)

    result = softphone.defer_browser_softphone_invite(hass=hass, registry=registry,
        invite=_invite(), decision=_decision(), resolved_callee="HA",
        source_endpoint=runtime.endpoints.get("esp"), target_endpoint=runtime.endpoints.get("browser"),
        defer_invite=defer)
    rejected = registry.get_session("call-1")
    assert result.status == 486 and result.decline_reason == "busy"
    assert rejected.termination_intent.reason is TerminalReason.BUSY
    await asyncio.wait_for(rejected.terminated.wait(), 1)
    await hass.async_block_till_done()
    assert not deferred and rejected.terminated.is_set()
    assert registry.get_session("call-1") is None
    assert existing.live and runtime.endpoints.get("browser").active_call_id == "existing"
    assert runtime.softphones["browser"]["call_id"] == "existing"
    assert runtime.softphones["browser"]["state"] == "in_call"
    assert not runtime.endpoints.get("esp").active_call_id


async def test_immediate_answer_rejects_unavailable_browser(hass, routing):
    runtime, _events = routing
    browser = PhoneEndpoint(endpoint_id="default", name="default", kind="browser", availability="unavailable")
    result = softphone.answer_inbound_ha_softphone(hass=hass, local_ip="192.0.2.10",
        registry=runtime.sip, invite=_invite(), decision=_decision(), resolved_callee="HA",
        source_endpoint=None, target_endpoint=browser)
    assert result.status == 480 and result.decline_reason == "target_unreachable"
    assert runtime.sip.get_session("call-1") is None


async def test_immediate_audio_answer_owns_media_and_publishes_state(hass, routing, monkeypatch):
    runtime, events = routing
    ports, answers = [], []
    real_answer = softphone.build_answer_directional

    def answer(*args, **kwargs):
        answers.append((args, kwargs))
        return real_answer(*args, **kwargs)

    monkeypatch.setattr(softphone, "allocate_sip_rtp_port", lambda _hass: ports.append(_hass) or 40000)
    monkeypatch.setattr(softphone, "build_answer_directional", answer)
    result = softphone.answer_inbound_ha_softphone(hass=hass, local_ip="192.0.2.10",
        registry=runtime.sip, invite=_invite(), decision=_decision(), resolved_callee="HA",
        source_endpoint=None, target_endpoint=runtime.endpoints.get("default"))
    assert result.status == 200 and result.answer_sdp.startswith("v=0")
    assert ports == [hass] and answers[0][0][2] == 40000
    session = runtime.sip.get_session("call-1")
    assert session.endpoint_claims == {"default": "destination"}
    assert runtime.sip.resource_for("call-1", "softphone_media")["local_rtp_port"] == 40000
    await hass.async_block_till_done()
    projected = [event for event in events if event.get("endpoint_id") == "default"]
    assert projected[-1]["state"] == "in_call"
    assert projected[-1]["video_status"] == "inactive"
    assert projected[-1]["call_id"] == "call-1"
    assert runtime.softphones["default"]["state"] == "in_call"
    assert runtime.softphones["default"]["selected_tx_rtp_format"] == "pt=96:L16/16000/1/20ms"
