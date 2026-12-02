"""One shared account departure is committed across SIP and browser offers."""

import asyncio

from homeassistant.core import callback
import pytest

from custom_components.voip_stack.const import CALL_EVENT
from custom_components.voip_stack.core.sip import parse_sip_uri
from custom_components.voip_stack.forward_group import ForwardGroup
from custom_components.voip_stack.forward_operation import ForwardOperation
from custom_components.voip_stack.forward_plan import ForwardPlan, ForwardRuntime, ForwardSource
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.media_ports import RtpPortReservation
from custom_components.voip_stack.outbound_attempts import BrowserLeg, OutboundLeg
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.roster import RosterEntry
from custom_components.voip_stack.route_abort import RouteAbortContext
from custom_components.voip_stack.router import RouteAction, RouteDecision
from custom_components.voip_stack.runtime_data import require_runtime_data
from custom_components.voip_stack.sip_client import SipCallClient
from .test_automation_call import application as application


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("sip_offers", [0, 1, 2])
@pytest.mark.parametrize("cause", [TerminalReason.CANCELLED, TerminalReason.BUSY, TerminalReason.DECLINED])
async def test_shared_account_settlement_has_one_committed_cause(application, sip_offers, cause):
    app, registry, _peer, _released = application
    await app.answer()
    session = app.session
    media = app.media.audio_leg
    identity = media, media.sender, media.encoder, media.receiver, media.stream.rtp_socket.fileno()
    endpoint = PhoneEndpoint(endpoint_id="shared", name="Shared account", username="shared",
        kind=EndpointKind.SIP_ACCOUNT, device_id="shared-card")
    require_runtime_data(app.hass).endpoints.register(endpoint)
    entry = RosterEntry("Group", metadata={"group_type": "ring", "members": [endpoint.name]})
    runtime = ForwardRuntime(app.hass, {}, "127.0.0.1", None, None, None, None, None, None)
    source = ForwardSource(session.call_id, app.invite, app, None, None, False,
        session=session, control=session.control)
    plan = ForwardPlan(entry.id, RouteDecision(RouteAction.GROUP, entry=entry), (), (entry,),
        None, None, False, False, None, "resume")
    operation = ForwardOperation(runtime, registry, source, plan, session.artifacts,
        RouteAbortContext(app.hass, registry, session.call_id))
    group = ForwardGroup(operation)
    browser = BrowserLeg(endpoint.name, endpoint.endpoint_id, endpoint.name, endpoint.device_id)
    group.candidates.browser_legs.append(browser)
    events = []
    @callback
    def observe(event):
        events.append(dict(event.data))
    unsubscribe = app.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        with registry.state_operation():
            registry.claim_endpoint(session.call_id, endpoint.endpoint_id, role="group_candidate")
            registry.observe_leg(session.call_id, f"browser:{endpoint.endpoint_id}", role="ha_softphone",
                endpoint_id=endpoint.endpoint_id, state="ringing", generation=session.generation)
            for index in range(sip_offers):
                ports = RtpPortReservation.allocate(app.hass)
                client = SipCallClient(local_ip="127.0.0.1", local_name="Group",
                    local_sip_port=0, local_rtp_port=ports.ports[0],
                    call_id=f"shared-offer-{index}", media_reservation=ports)
                attempt = OutboundLeg(endpoint.name, parse_sip_uri("sip:shared@127.0.0.1"),
                    client, ports, endpoint_id=endpoint.endpoint_id)
                group.candidates.attempts.append(attempt)
                registry.attach_sip_client(session.call_id, client.dialog_ids.call_id, client,
                    role="callee", endpoint_id=endpoint.endpoint_id, state="ringing")
        await asyncio.sleep(0)
        events.clear()
        group.settle(cause.value, cause)
        await asyncio.sleep(0)
        departures = [event for event in events if event.get("endpoint_id") == endpoint.endpoint_id
            and event.get("state") in {"cancelled", "busy", "declined"}]
        assert len(departures) == 1
        assert departures[0]["reason"] == cause.value
        assert departures[0]["terminal_reason"] == cause.value
        assert departures[0]["state"] == cause.value
        assert endpoint.endpoint_id not in session.endpoint_claims
        assert session.live and session.control.application is app
        assert (media, media.sender, media.encoder, media.receiver,
            media.stream.rtp_socket.fileno()) == identity
    finally:
        unsubscribe()
        for attempt in group.candidates.attempts:
            await attempt.client.close()
            attempt.ports.release()
