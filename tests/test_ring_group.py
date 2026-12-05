"""Group participants and terminal causes observed through the actual HA bus."""

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.participants import bind_document_controller, find_document_participant


from dataclasses import replace
import asyncio

import pytest

from custom_components.voip_stack.pbx.dial.dial_fork import DialDisposition
from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
from custom_components.voip_stack.drivers.sip.endpoint_admission import native_phone
from custom_components.voip_stack.pbx.call.observations import TERMINAL_STATES
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.ha.configuration.group_config import materialize_ring_step
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.pbx.dial.preflight import endpoint_preflight_disposition
from custom_components.voip_stack.drivers.ws.dial import settle_browser_candidates
from .route_test_inputs import dial_group
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.dial.route_abort import RouteAbortContext, RouteAbortIntent, async_abort_route
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection

from .routing_test_inputs import _invite, routing as routing
from .route_test_inputs import route_runtime

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("browser,availability,dnd,active_call,expected", [
    (True, "available", False, "", None),
    (True, "offline", False, "", DialDisposition.UNAVAILABLE),
    (True, "unavailable", False, "", DialDisposition.UNAVAILABLE),
    (False, "offline", False, "", DialDisposition.UNAVAILABLE),
    (False, "available", True, "", DialDisposition.DND),
    (False, "available", False, "other", DialDisposition.BUSY),
    (False, "available", False, "call-1", None),
])
def test_endpoint_preflight_matrix(browser, availability, dnd, active_call, expected):
    endpoint = PhoneEndpoint("receiver", "Receiver",
        kind=EndpointKind.BROWSER if browser else EndpointKind.SIP_ACCOUNT,
        availability=availability, dnd=dnd, active_call_id=active_call)
    assert endpoint_preflight_disposition(endpoint, call_id="call-1") is expected


async def ring(hass, runtime):
    from custom_components.voip_stack.ha.media.document import create_browser_application_source
    from .browser_document_test_inputs import connect_browser

    registry = runtime.sip
    for identity in ("hall", "casa", "test", "ws3"):
        runtime.endpoints.register(PhoneEndpoint(identity, identity.title(),
            kind=EndpointKind.BROWSER, availability="available", device_id="device-" + identity,
            capabilities=frozenset({"audio"})))
    selected = DestinationSelection.collected("RG Casa")
    legs = []
    for identity in ("casa", "test", "ws3"):
        document = connect_browser(runtime, identity, document_id="doc-" + identity)
        legs.append(BrowserLeg(identity, identity, identity.title(), "device-" + identity,
            selection=selected, media_client_id=document.document_id,
            presence_record=document, presence_token=document.token))
    group = route_runtime(hass, runtime,
        browser_legs_for_member=lambda member, *_args: tuple(leg for leg in legs if leg.member == member),
        prepare_outbound_leg=lambda **_kwargs: None)
    session = registry.upsert("call-1", state="calling", owner="router",
        caller="Door", callee="RG Casa", source_endpoint_id="hall", endpoint_id="hall")
    connect_browser(runtime, "hall", document_id="browser-owner")
    source = create_browser_application_source(hass, session,
        runtime.endpoints.require("hall"), "browser-owner")
    entry = RosterEntry("RG Casa", name="RG Casa", metadata=materialize_ring_step({
        "members": [leg.member for leg in legs], "ring_timeout": 30}))
    task = session.create_task(dial_group(group, session, session.legs[source.owner_leg_id], entry, selection=selected), name="forward")
    async with asyncio.timeout(1):
        while (any(find_document_participant(session, leg.endpoint_id) is None for leg in legs)
                or session.artifacts.dial_attempt is None
                or len(session.artifacts.dial_attempt.offers.pending) != len(legs)):
            if task.done():
                raise AssertionError(f"Dial ended before its candidates rang: {task.result()}")
            await asyncio.sleep(0)
    return session, [session.artifacts.dial_attempt.offers.pending[leg.candidate_id].leg
        for leg in legs]


async def test_settlement_releases_every_loser_even_if_one_observer_fails(hass, routing, monkeypatch):
    runtime, _events = routing
    registry = runtime.sip
    session, legs = await ring(hass, runtime)
    # Finish the admitted ringing indication before capturing the source. Its
    # driver may otherwise deliver that independent progress during settlement.
    await hass.async_block_till_done()
    origin = find_document_participant(session, "hall")
    origin_state = origin.state
    observe = registry.observe_leg
    observed = []

    def observe_candidate(*args, **kwargs):
        if kwargs.get("cause") is not None:
            observed.append(kwargs["endpoint_id"])
            if kwargs["endpoint_id"] == "test":
                raise RuntimeError("injected participant observer failure")
        return observe(*args, **kwargs)

    monkeypatch.setattr(registry, "observe_leg", observe_candidate)
    settle_browser_candidates(registry, legs, call_id=session.call_id,
        dial=session.artifacts.dial_attempt,
          state="cancelled", reason=TerminalReason.CANCELLED,
         keep_endpoint_id="casa")
    await hass.async_block_till_done()
    assert observed == ["test", "ws3"]
    assert set(session.endpoint_claims) == {"hall", "casa"}
    assert not runtime.endpoints.require("test").active_call_id
    assert not runtime.endpoints.require("ws3").active_call_id
    assert find_document_participant(session, "casa").state == "ringing"
    assert find_document_participant(session, "hall") is origin and origin.state == origin_state


async def test_browser_ringing_projects_each_canonical_candidate_and_its_selection(hass, routing):
    runtime, events = routing
    session, legs = await ring(hass, runtime)
    await hass.async_block_till_done()
    for leg in legs:
        participant = find_document_participant(session, leg.endpoint_id)
        assert participant.selection is leg.selection
        assert participant.state == "ringing"
        projected = [event for event in events if event.get("endpoint_id") == leg.endpoint_id]
        assert projected[-1]["state"] == "ringing"
        assert projected[-1]["call_id"] == session.call_id
        assert projected[-1]["generation"] == session.generation
        assert projected[-1]["sip_status_code"] == 180
        assert not projected[-1].get("selected_tx_rtp_format"), "A native document has no RTP negotiation"
        assert runtime.softphones[leg.endpoint_id]["state"] == "ringing"


async def test_settlement_keeps_the_first_document_outcome_and_releases_other_offers(hass, routing):
    from custom_components.voip_stack.pbx.call.route_selection import RouteChoice

    runtime, events = routing
    registry = runtime.sip
    session, legs = await ring(hass, runtime)
    dial = session.artifacts.dial_attempt
    payload = next(leg for leg in legs if leg.endpoint_id == "test")
    offer = dial.offers.pending[payload.candidate_id]
    assert dial.offers.respond(RouteChoice(action="decline", endpoint_id=payload.endpoint_id,
        media_client_id=payload.media_client_id))
    await asyncio.wait_for(asyncio.shield(offer.completion), 2)
    await hass.async_block_till_done()
    assert offer.participant.closed and "test" not in session.endpoint_claims
    settle_browser_candidates(registry, legs, dial=dial, call_id=session.call_id,
          state="cancelled", reason=TerminalReason.CANCELLED,
         keep_endpoint_id="casa")
    await hass.async_block_till_done()
    terminal = [event for event in events if event.get("terminal_reason")]
    assert [event["terminal_reason"] for event in terminal if event.get("endpoint_id") == "test"] == ["declined"]
    assert [event["terminal_reason"] for event in terminal if event.get("endpoint_id") == "ws3"] == ["cancelled"]
    assert set(session.endpoint_claims) == {"hall", "casa"}


@pytest.mark.parametrize("replacement", ["leg", "grant", "claim", "dial", "control", "generation"])
async def test_settlement_cannot_retire_a_successor_of_its_captured_offer(hass, routing, replacement):
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    runtime, _events = routing
    registry = runtime.sip
    session, legs = await ring(hass, runtime)
    dial = session.artifacts.dial_attempt
    payload = next(leg for leg in legs if leg.endpoint_id == "test")
    old = dial.offers.pending[payload.candidate_id].participant
    if replacement == "claim":
        previous_claim = registry.endpoint_claim_receipt(session.call_id, "test")
        assert registry.claim_endpoint(session.call_id, "test", role="group_candidate")
        assert registry.endpoint_claim_receipt(session.call_id, "test") is not previous_claim
    if replacement == "generation":
        await registry.terminate_call_wait(session.call_id, intent=TerminationIntent(TerminalReason.CANCELLED))
        session = registry.upsert(session.call_id, owner="router", state="ringing", caller="Next", callee="Test")
        assert registry.claim_endpoint(session.call_id, "test", role="group_candidate")
    elif replacement == "leg":
        registry.remove_leg(session.call_id, old.leg_id)
    if replacement in {"leg", "generation"}:
        successor = registry.add_leg(session.call_id, old.leg_id, kind=LegKind.BROWSER, role="ha_softphone",
            endpoint_id="test", state="ringing")
    else:
        successor = old
    if replacement in {"leg", "grant", "generation"}:
        successor.media_client_id = "new-document"
        bind_document_controller(registry, session.call_id, leg_id=successor.leg_id,
            document_id="new-document", user_id="owner")
    if replacement in {"dial", "generation"}:
        newer = DialAttempt(session, offers=DocumentOffers(current=lambda _leg: True, legs=[]),
            attempts=[], invite=None)
        newer.offers.candidate(payload)
    elif replacement == "control":
        session.install_conversation_control("successor")
    before = (session.revision, session.control, successor.phase,
        session.controllers.document_grant_for(successor.leg_id), dict(session.endpoint_claims),
        tuple(session.call_activities))
    settle_browser_candidates(registry, [payload], dial=dial, call_id=session.call_id,
          state="cancelled", reason=TerminalReason.CANCELLED,
        )
    assert registry.get_session(session.call_id, generation=session.generation) is session
    assert session.legs[successor.leg_id] is successor
    assert (session.revision, session.control, successor.phase,
        session.controllers.document_grant_for(successor.leg_id), dict(session.endpoint_claims),
        tuple(session.call_activities)) == before
    assert runtime.endpoints.require("test").active_call_id == session.call_id


@pytest.mark.parametrize("previous_grant", [False, True])
@pytest.mark.parametrize("successor_grant", [False, True])
async def test_document_rollback_proves_only_its_exact_restored_grant(
    hass, routing, previous_grant, successor_grant,
):
    from custom_components.voip_stack.drivers.ws.document_connections import DocumentAdmission
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint

    runtime, _events = routing
    registry = runtime.sip
    session, legs = await ring(hass, runtime)
    dial = session.artifacts.dial_attempt
    payload = next(leg for leg in legs if leg.endpoint_id == "test")
    participant = find_document_participant(session, payload.endpoint_id)
    if previous_grant:
        participant.media_client_id = payload.media_client_id
        bind_document_controller(registry, session.call_id, leg_id=participant.leg_id,
            document_id=payload.media_client_id, user_id=payload.presence_record.user_id)
    previous = session.controllers.document_grant_for(participant.leg_id)
    prepared = prepare_document_endpoint(hass, session, payload.endpoint_id,
        payload.media_client_id, admission=DocumentAdmission.capture(session, required=True))
    binding = prepared.controller_binding
    assert binding.previous is previous and binding.grant is not previous
    assert not prepared.controller_rollback_current(binding.grant)
    await prepared.rollback()
    assert session.legs[participant.leg_id] is participant and not participant.closed
    assert session.controllers.document_grant_for(participant.leg_id) is previous
    assert prepared.controller_rollback_current(binding.grant)
    assert not prepared.controller_rollback_current(previous)
    assert session.artifacts.dial_attempt is dial

    if successor_grant:
        participant.media_client_id = "successor-document"
        newer = bind_document_controller(registry, session.call_id, leg_id=participant.leg_id,
            document_id="successor-document", user_id=payload.presence_record.user_id)
        before = (session.revision, session.control, participant.phase,
            dict(session.endpoint_claims), tuple(session.call_activities))
        assert not prepared.controller_rollback_current(binding.grant)
        await prepared.rollback()
        assert session.controllers.document_grant_for(participant.leg_id) is newer.grant
        assert (session.revision, session.control, participant.phase,
            dict(session.endpoint_claims), tuple(session.call_activities)) == before


async def test_settlement_retains_a_claim_owned_by_another_live_participant(hass, routing):
    runtime, _events = routing
    registry = runtime.sip
    session, legs = await ring(hass, runtime)
    dial = session.artifacts.dial_attempt
    payload = next(leg for leg in legs if leg.endpoint_id == "test")
    participant = dial.offers.pending[payload.candidate_id].participant
    sibling = registry.add_leg(session.call_id, "sip:test", kind=LegKind.SIP, role="callee", endpoint_id="test", state="ringing")
    settle_browser_candidates(registry, [payload], dial=dial, call_id=session.call_id,
          state="cancelled", reason=TerminalReason.CANCELLED,
        )
    assert participant.closed and sibling.state == "ringing" and not sibling.closed
    assert session.endpoint_claims["test"] == "group_candidate"
    assert runtime.endpoints.require("test").active_call_id == session.call_id


async def test_forward_group_settlement_preserves_same_account_after_control_changes(hass, routing, monkeypatch):
    from custom_components.voip_stack.core.sip import parse_sip_uri
    from custom_components.voip_stack.ha.composition.routing.forward_group import ForwardGroup
    from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
    from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

    groups = []
    initialize = ForwardGroup.__init__

    def capture_group(group, operation):
        initialize(group, operation)
        groups.append(group)

    monkeypatch.setattr(ForwardGroup, "__init__", capture_group)
    runtime, _events = routing
    registry = runtime.sip
    session, _legs = await ring(hass, runtime)
    await hass.async_block_till_done()
    group = next(group for group in groups if group.operation.source.session is session)
    dial = group.dial_attempt
    assert session.artifacts.dial_attempt is dial

    # Keep a prepared SIP offer in the old group's cleanup inventory. It must
    # exercise the claim pre-pass, before browser-offer ownership is checked.
    ports = runtime.rtp_port_pool.admit(())
    client = SipCallClient(local_ip="127.0.0.1", local_name="old-offer",
        local_sip_port=0, local_rtp_port=0)
    attempt = OutboundLeg(member="test", uri=parse_sip_uri("sip:test@127.0.0.1"),
        client=client, ports=ports, endpoint_id="test", candidate_id="old-sip-offer")
    group.candidates.attempts.append(attempt)
    unsubscribe = lambda: None
    try:
        successor = registry.add_leg(session.call_id, "sip:successor-test", kind=LegKind.SIP, role="callee",
            endpoint_id="test", state="in_call")
        session.install_conversation_control("successor")
        control = session.control
        assert dial.operation.control is not control
        assert session.endpoint_claims["test"] == "group_candidate"
        participant = find_document_participant(session, "test")
        before = (session.revision, dict(session.endpoint_claims), tuple(session.call_activities),
            participant.phase, session.controllers.document_grant_for(participant.leg_id))
        records = []
        unsubscribe = registry.subscribe_committed(records.append)

        group.settle("cancelled", TerminalReason.CANCELLED)

        assert session.artifacts.dial_attempt is dial and session.control is control
        assert session.legs[successor.leg_id] is successor and successor.state == "in_call"
        assert not successor.closed
        assert runtime.endpoints.require("test").active_call_id == session.call_id
        assert (session.revision, dict(session.endpoint_claims), tuple(session.call_activities),
            participant.phase, session.controllers.document_grant_for(participant.leg_id)) == before
        assert records == [], "A predecessor cannot publish a claim release or terminal activity"
    finally:
        unsubscribe()
        group.candidates.attempts.remove(attempt)
        await client.close()
        ports.release()


@pytest.mark.parametrize("reason,status,state", [
    (TerminalReason.BUSY, 486, "busy"),
    (TerminalReason.TRANSPORT_UNREACHABLE, 480, "transport_unreachable"),
    (TerminalReason.PROTOCOL_ERROR, 500, "transport_unreachable"),
    (TerminalReason.CANCELLED, 0, "cancelled"),
])
async def test_origin_terminal_state_and_cause_come_from_the_single_termination_intent(
    hass, routing, reason, status, state,
):
    runtime, events = routing
    registry = runtime.sip
    session, legs = await ring(hass, runtime)
    await hass.async_block_till_done()
    events.clear()

    def settle(terminal_state, cause):
        settle_browser_candidates(registry, legs, call_id=session.call_id,
            dial=session.artifacts.dial_attempt,
              state=terminal_state, reason=cause)

    await async_abort_route(RouteAbortContext(registry, session.call_id, settle=settle),
        RouteAbortIntent(reason))
    await hass.async_block_till_done()
    origin = [event for event in events if event.get("endpoint_id") == "hall"
        and event.get("state") in TERMINAL_STATES]
    assert len(origin) == 1, "A group feature published a competing source terminal state"
    assert origin[0]["call_id"] == session.call_id
    assert origin[0]["generation"] == session.generation
    assert origin[0]["state"] == state
    assert origin[0]["reason"] == reason.value
    assert origin[0]["terminal_reason"] == reason.value
    assert "sip_status_code" not in origin[0], "A browser-only source invented a SIP response"
    assert session.termination_preparation is None or not session.termination_preparation.sent
    assert origin[0]["peer_name"] == "RG Casa"
    assert session.termination_intent.reason is reason
    assert session.terminated.is_set() and not registry.sessions
    assert all(not runtime.endpoints.require(identity).active_call_id
        for identity in ("hall", "casa", "test", "ws3"))


def test_native_transport_admission_is_explicit():
    for kind in (EndpointKind.ESPHOME, EndpointKind.SIP_ACCOUNT, EndpointKind.BROWSER):
        endpoint = PhoneEndpoint("receiver", "Receiver", kind=kind)
        assert native_phone(endpoint) is (None if kind is EndpointKind.BROWSER else endpoint)


async def test_empty_group_orchestrator_emits_one_source_terminal_with_its_final_cause(hass, routing):
    runtime, events = routing
    registry = runtime.sip
    runtime.endpoints.register(PhoneEndpoint("hall", "Hall", kind=EndpointKind.BROWSER,
        availability="available", device_id="device-hall"))
    session = registry.upsert("call-1", state="calling", owner="router",
        caller="Door", callee="Empty group", source_endpoint_id="hall", endpoint_id="hall")
    registry.claim_endpoint(session.call_id, "hall", role="source")
    def no_member(*args, **kwargs):
        raise AssertionError("An empty group must not prepare a participant")

    group = route_runtime(hass, runtime, browser_legs_for_member=no_member,
        prepare_outbound_leg=no_member)
    from .browser_document_test_inputs import connect_browser
    from custom_components.voip_stack.ha.media.document import create_browser_application_source
    connect_browser(runtime, "hall", document_id="hall-document")
    source = create_browser_application_source(hass, session,
        runtime.endpoints.require("hall"), "hall-document")
    invite = source.invite
    registry.set_pending_invite(session.call_id, invite)
    await hass.async_block_till_done()
    events.clear()

    entry = RosterEntry("empty", name="Empty group",
        metadata=materialize_ring_step({"members": [], "ring_timeout": 30}))
    result = await dial_group(group, session, session.legs[source.owner_leg_id], entry)
    assert result.reason == TerminalReason.TRANSPORT_UNREACHABLE.value, result.detail
    await hass.async_block_till_done()

    terminal = [event for event in events if event.get("endpoint_id") == "hall"
        and event.get("state") in TERMINAL_STATES]
    assert len(terminal) == 1, "The orchestrator published a source terminal before its final intent"
    assert terminal[0]["reason"] == TerminalReason.TRANSPORT_UNREACHABLE.value
    assert terminal[0]["terminal_reason"] == TerminalReason.TRANSPORT_UNREACHABLE.value
    assert "sip_status_code" not in terminal[0]
    assert terminal[0]["call_id"] == session.call_id
    assert terminal[0]["generation"] == session.generation
    assert session.termination_intent.reason is TerminalReason.TRANSPORT_UNREACHABLE
    assert session.terminated.is_set() and not registry.sessions
    assert not runtime.endpoints.require("hall").active_call_id


async def test_browser_offer_preserves_group_control_until_cancellation_cleanup(hass, routing, socket_enabled):
    runtime, _events = routing
    registry = runtime.sip
    invite = replace(_invite(), target="Browser group")
    session = registry.upsert(invite.call_id, state="ringing", owner="router",
        caller=invite.caller, callee=invite.target, source_endpoint_id="esp")
    registry.claim_endpoint(session.call_id, "esp", role="source")
    registry.add_leg(session.call_id, invite.call_id, kind=LegKind.SIP, role="caller", endpoint_id="esp",
        state="ringing")
    registry.set_pending_invite(session.call_id, invite)
    control = session.control
    receiver = runtime.endpoints.require("browser")
    entry = RosterEntry("browser-group", name=invite.target,
        metadata=materialize_ring_step({"members": [receiver.endpoint_id], "ring_timeout": 30}))

    def no_native(*args, **kwargs):
        raise AssertionError("This browser-only offer has no SIP Contact")

    from .browser_document_test_inputs import connect_browser
    presence = connect_browser(runtime, receiver.endpoint_id, document_id="test-document-browser")
    group = route_runtime(hass, runtime,
        browser_legs_for_member=lambda *_: (BrowserLeg(receiver.endpoint_id, receiver.endpoint_id,
            receiver.name, receiver.device_id, media_client_id="test-document-browser",
            presence_record=presence, presence_token=presence.token),),
        prepare_outbound_leg=no_native)
    task = asyncio.create_task(dial_group(group, session, session.legs[invite.call_id], entry))
    session.own_task(task, name="ring_group")
    try:
        async with asyncio.timeout(1):
            while find_document_participant(session, receiver.endpoint_id) is None:
                await asyncio.sleep(0)
        task.cancel()
        result, = await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
        assert isinstance(result, asyncio.CancelledError)

        assert session.terminated.is_set(), "Browser publication revoked its group's abort authority"
        assert session.control is control
        assert session.termination_intent.reason is TerminalReason.CANCELLED
        assert registry.get_session(session.call_id) is None
        assert not runtime.endpoints.require(receiver.endpoint_id).active_call_id
        assert not runtime.endpoints.require("esp").active_call_id
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
