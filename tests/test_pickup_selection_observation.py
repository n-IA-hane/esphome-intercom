"""Protocol progress cannot replace a participation's admitted route scope."""

from __future__ import annotations

import pytest

from custom_components.voip_stack.core.media.ports import RtpPortPool
from custom_components.voip_stack.core.sip import parse_sip_uri
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.pbx.dial.pickup_admission import pickup_selection
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.drivers.sip.dial_participant import group_leg_observer
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", ["calling", "remote_ringing"])
async def test_pickup_keeps_current_participation_scope_after_protocol_progress(progress):
    registry = CallRegistry(allow_dark_sessions=True)
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint("target", "Target", kind=EndpointKind.SIP_ACCOUNT))
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert("C1", state="ringing")
    assert registry.claim_endpoint(session.call_id, "target", role="group_candidate")
    client = SipCallClient(local_ip="127.0.0.1", local_name="Caller",
        local_sip_port=5060, local_rtp_port=10000, call_id="target-offer")
    pool = RtpPortPool()
    ports = pool.admit((10000,))
    initial = DestinationSelection("target")
    outbound = OutboundLeg("Target", parse_sip_uri("sip:target@example.invalid"),
        client, ports, endpoint_id="target", selection=initial)
    observe = group_leg_observer(registry, session)
    observe(outbound, "calling")
    participant = session.legs[client.dialog_ids.call_id]
    restricted = DestinationSelection.collected("target")
    participant.selection = restricted
    captured = session.routing_origin, session.routing_permissions, session.control
    try:
        assert pickup_selection(session, target_endpoint_id="target") is restricted
        observe(outbound, progress)
        assert session.legs[participant.leg_id] is participant
        assert outbound.retirement.participant is participant
        assert pickup_selection(session, target_endpoint_id="target") is restricted
        assert participant.selection is restricted
        assert outbound.selection is initial
        assert (session.routing_origin, session.routing_permissions, session.control) == captured
    finally:
        await registry.shutdown()
    assert ports.released and not pool.snapshot().used_ports
    assert participant.closed and not registry.sessions
