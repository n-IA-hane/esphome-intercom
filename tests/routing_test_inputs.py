"""Inbound browser routing observed through the real registry and HA projector."""

from tests import media_negotiation_inputs as media_inputs

import asyncio

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.composition.call_views import bind_state_publisher
from custom_components.voip_stack.ha.presentation.call_projection import project_session_termination
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.core import sdp, sip
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite

pytestmark = pytest.mark.ha


@pytest.fixture
async def routing(hass):
    endpoints = EndpointRegistry()
    for identity, kind in (("esp", "esphome"), ("browser", "browser"), ("default", "browser")):
        endpoints.register(PhoneEndpoint(endpoint_id=identity, name=identity,
            kind=kind, device_id=f"{identity}-device", availability="available",
            capabilities=frozenset({"audio"})))
    registry = CallRegistry()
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
    remote = media_inputs.build_offer_directional("192.0.2.20", "192.0.2.20", 42000,
        [audio.audio_format], [audio.audio_format]).encode()
    return SipInvite(source_host="192.0.2.20", source_port=5060,
        request_uri=sip.parse_sip_uri("sip:HA@192.0.2.10"),
        caller_uri=sip.parse_sip_uri("sip:ESP@192.0.2.20"),
        target="HA", caller="ESP", call_id="call-1", cseq="1 INVITE",
        remote_sdp=remote, send_format=audio, recv_format=audio,
        remote_rtp_host="192.0.2.20", remote_rtp_port=42000)
