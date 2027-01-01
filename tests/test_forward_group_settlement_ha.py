"""One shared account departure is committed across SIP and browser offers."""

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
from types import SimpleNamespace

from homeassistant.core import callback
import pytest

from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.core.sip import parse_sip_uri
from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.ha.composition.routing.forward_group import ForwardGroup
from custom_components.voip_stack.ha.composition.routing.forward_operation import ForwardOperation
from custom_components.voip_stack.pbx.dial.forward_plan import ForwardPlan
from custom_components.voip_stack.ha.composition.forward_runtime import (
    ForwardRuntime,
    ForwardSource,
)
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.dial.route_abort import RouteAbortContext
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.ha.runtime.entry import require_runtime_data
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.apps.queue.ticket import QueueOfferObserver
from custom_components.voip_stack.pbx.dial.offers import DialDisposition, DialOutcome, ForkResult
from .test_automation_call import application as application
from .test_call_queues import manager as manager


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("sip_offers", [0, 1, 2])
@pytest.mark.parametrize("cause", [TerminalReason.CANCELLED, TerminalReason.BUSY, TerminalReason.DECLINED])
async def test_shared_account_settlement_has_one_committed_cause(application, sip_offers, cause):
    """Settle the exact Dial offer without changing the retained application."""
    app, registry, _peer, _released = application
    await app.answer()
    session = app.session
    media = app.media.audio_leg
    identity = media, media.sender, media.encoder, media.receiver, media.stream.rtp_socket.fileno()
    endpoint = PhoneEndpoint(endpoint_id="shared", name="Shared account", username="shared",
        kind=EndpointKind.SIP_ACCOUNT, device_id="shared-card")
    require_runtime_data(app.hass).endpoints.register(endpoint)
    entry = RosterEntry("Group", metadata={"group_type": "ring", "members": [endpoint.name]})
    runtime = ForwardRuntime(app.hass, {}, "127.0.0.1", None, None, None)
    source = ForwardSource(session, app.source_driver,
        await app.source_driver.acquire_source(), session.control, app)
    plan = ForwardPlan(entry.id, RouteDecision(RouteAction.GROUP, entry=entry), (), (entry,),
        None, False, False, None, "resume")
    operation = ForwardOperation(runtime, registry, source, plan, session.artifacts,
        RouteAbortContext(registry, session.call_id))
    group = ForwardGroup(operation)
    documents = require_runtime_data(app.hass).browser_documents
    contact = documents.acquire(endpoint.endpoint_id, "shared-document", object(), "shared-user")
    browser = BrowserLeg(endpoint.name, endpoint.endpoint_id, endpoint.name, endpoint.device_id,
        media_client_id=contact.document_id, presence_token=contact.token, presence_record=contact)
    group.candidates.browser_legs.append(browser)
    dial = DialAttempt(session,
        offers=DocumentOffers(current=lambda candidate: documents.is_current(candidate.presence_record)))
    group.dial_attempt = dial
    events = []
    @callback
    def observe(event):
        events.append(dict(event.data))
    unsubscribe = app.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        with registry.state_operation():
            registry.claim_endpoint(session.call_id, endpoint.endpoint_id, role="group_candidate")
            claim = registry.endpoint_claim_receipt(session.call_id, endpoint.endpoint_id)
            assert claim is not None
            group.candidates.claims[endpoint.endpoint_id] = claim
            registry.observe_leg(session.call_id, f"browser:{endpoint.endpoint_id}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                endpoint_id=endpoint.endpoint_id, state="ringing", generation=session.generation)
            for index in range(sip_offers):
                ports = reserve_rtp_ports(app.hass)
                client = SipCallClient(local_ip="127.0.0.1", local_name="Group",
                    local_sip_port=0, local_rtp_port=ports.ports[0],
                    call_id=f"shared-offer-{index}", media_reservation=ports)
                attempt = OutboundLeg(endpoint.name, parse_sip_uri("sip:shared@127.0.0.1"),
                    client, ports, endpoint_id=endpoint.endpoint_id)
                group.candidates.attempts.append(attempt)
                sip_calls.attach_sip_client(registry, session.call_id, client.dialog_ids.call_id, client,
                    role="callee", endpoint_id=endpoint.endpoint_id, state="ringing")
        dial.offers.candidate(browser)
        offered = dial.offers.pending[browser.candidate_id]
        participant = session.legs[f"browser:{endpoint.endpoint_id}"]
        assert offered.participant is participant
        assert session.artifacts.dial_attempt is dial and dial.routing_current
        await asyncio.sleep(0)
        events.clear()
        group.settle(cause.value, cause)
        await asyncio.sleep(0)
        first_events = tuple(events)
        group.settle(cause.value, cause)
        await asyncio.sleep(0)
        assert tuple(events) == first_events
        departures = [event for event in events if event.get("endpoint_id") == endpoint.endpoint_id
            and event.get("state") in {"cancelled", "busy", "declined"}]
        assert len(departures) == 1
        assert departures[0]["reason"] == cause.value
        assert departures[0]["terminal_reason"] == cause.value
        assert departures[0]["state"] == cause.value
        assert session.legs[participant.leg_id] is participant
        assert participant.state.value == cause.value
        assert endpoint.endpoint_id not in session.endpoint_claims
        assert session.live and session.control.application is app
        assert (media, media.sender, media.encoder, media.receiver,
            media.stream.rtp_socket.fileno()) == identity
    finally:
        unsubscribe()
        await dial.close()
        documents.withdraw(contact)
        for attempt in group.candidates.attempts:
            await attempt.client.close()
            attempt.ports.release()


async def test_superseded_queue_contact_does_not_count_as_missed(application, manager):
    app, *_ = application
    manager.configure("1002", {"auto_pause_after": 1, "strategy": "ring_all"})
    ticket = manager.enqueue("1002", "call", 1)
    operation = SimpleNamespace(
        queue_offer=QueueOfferObserver(manager, ticket),
        runtime=ForwardRuntime(app.hass, {}, "127.0.0.1", None, None, None),
        plan=SimpleNamespace(destination="1002", shown_destination="1002", decision=RouteDecision(RouteAction.GROUP)),
    )
    group = ForwardGroup(operation)
    group.dial_attempt = SimpleNamespace(offers=DocumentOffers(current=None))
    for endpoint in manager.claim_turn(ticket):
        group.offer_start(endpoint, rang=True)

    def contact(endpoint, key):
        return OutboundLeg(member=endpoint, uri=parse_sip_uri("sip:desk@192.0.2.2"),
            endpoint_id=endpoint, candidate_id=key, ports=SimpleNamespace(released=False),
            client=SimpleNamespace(dialog_ids=SimpleNamespace(call_id=key)))

    replacement = contact("sip:1", "new")
    group.candidates.attempts.extend([contact("sip:1", "old"), replacement, contact("sip:2", "pending")])
    assert group.candidates.try_retire_superseded("old")
    group.leg_outcome(replacement, DialOutcome(DialDisposition.BUSY))
    group.finish_offers(ForkResult(DialOutcome(DialDisposition.TIMEOUT)), winner_id="")
    assert manager.agent_states["1002"]["sip:1"] == "available"
    assert manager.agent_stats["1002"]["sip:1"]["consecutive_misses"] == 0
    assert manager.agent_states["1002"]["sip:2"] == "paused"
