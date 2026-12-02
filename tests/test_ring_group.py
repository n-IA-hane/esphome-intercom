"""Group participants and terminal causes observed through the actual HA bus."""

from dataclasses import replace
import asyncio

import pytest

from custom_components.voip_stack.dial_fork import DialDisposition
from custom_components.voip_stack.duration_config import initialize_duration_config
from custom_components.voip_stack.endpoint_admission import native_phone
from custom_components.voip_stack.call_registry import TERMINAL_STATES
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.group_config import materialize_ring_step
from custom_components.voip_stack.outbound_attempts import BrowserLeg
from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint
from custom_components.voip_stack.ring_group import (
    endpoint_preflight_disposition, publish_browser_candidates_ringing, settle_browser_candidates,
)
from custom_components.voip_stack.ring_group_orchestrator import RingGroupRuntime, run_ring_group_call
from custom_components.voip_stack.roster import RosterEntry
from custom_components.voip_stack.route_abort import RouteAbortContext, RouteAbortIntent, async_abort_route
from custom_components.voip_stack.routing_selection import DestinationSelection

from .test_inbound_softphone_routing import _invite, routing as routing

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("browser,availability,dnd,active_call,expected", [
    (True, "available", False, "", None),
    (True, "offline", False, "", None),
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
    assert endpoint_preflight_disposition(endpoint, call_id="call-1", browser=browser) is expected


def ring(hass, runtime):
    registry = runtime.sip
    for identity in ("hall", "casa", "test", "ws3"):
        runtime.endpoints.register(PhoneEndpoint(identity, identity.title(),
            kind=EndpointKind.BROWSER, availability="available", device_id="device-" + identity))
    selected = DestinationSelection.collected("RG Casa")
    session = registry.upsert("call-1", state="calling", owner="router",
        caller="Door", callee="RG Casa", source_endpoint_id="hall", endpoint_id="hall")
    registry.claim_endpoint(session.call_id, "hall", role="source")
    registry.observe_leg(session.call_id, "browser:hall", role="ha_softphone",
        endpoint_id="hall", state="calling", generation=session.generation)
    invite = replace(_invite(), caller="Door", target="RG Casa")
    registry.set_pending_invite(session.call_id, invite)
    legs = [BrowserLeg(identity, identity, identity.title(), "device-" + identity, selection=selected)
        for identity in ("casa", "test", "ws3")]
    for leg in legs:
        registry.claim_endpoint(session.call_id, leg.endpoint_id, role="group_candidate")
    publish_browser_candidates_ringing(hass, registry, legs, invite=invite,
        callee="RG Casa", route_kind="ring", origin_endpoint_id="hall",
        source_endpoint_id="hall", origin_media_client_id="browser-owner")
    return session, legs


async def test_settlement_releases_every_loser_even_if_one_observer_fails(hass, routing, monkeypatch):
    runtime, _events = routing
    registry = runtime.sip
    session, legs = ring(hass, runtime)
    origin = session.browser_participant("hall")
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
    settle_browser_candidates(hass, registry, legs, call_id=session.call_id,
        caller="Door", callee="RG Casa", state="cancelled", reason=TerminalReason.CANCELLED,
        route_kind="ring", keep_endpoint_id="casa")
    await hass.async_block_till_done()
    assert observed == ["test", "ws3"]
    assert set(session.endpoint_claims) == {"hall", "casa"}
    assert not runtime.endpoints.require("test").active_call_id
    assert not runtime.endpoints.require("ws3").active_call_id
    assert session.browser_participant("casa").state == "ringing"
    assert session.browser_participant("hall") is origin and origin.state == origin_state


async def test_browser_ringing_projects_each_canonical_candidate_and_its_selection(hass, routing):
    runtime, events = routing
    session, legs = ring(hass, runtime)
    await hass.async_block_till_done()
    for leg in legs:
        participant = session.browser_participant(leg.endpoint_id)
        assert participant.selection is leg.selection
        assert participant.state == "ringing"
        projected = [event for event in events if event.get("endpoint_id") == leg.endpoint_id]
        assert projected[-1]["state"] == "ringing"
        assert projected[-1]["call_id"] == session.call_id
        assert projected[-1]["generation"] == session.generation
        assert projected[-1]["sip_status_code"] == 180
        assert projected[-1]["selected_tx_rtp_format"].endswith("/20ms")
        assert runtime.softphones[leg.endpoint_id]["state"] == "ringing"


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
    session, legs = ring(hass, runtime)
    await hass.async_block_till_done()
    events.clear()

    def settle(terminal_state, cause):
        settle_browser_candidates(hass, registry, legs, call_id=session.call_id,
            caller="Door", callee="RG Casa", state=terminal_state, reason=cause, route_kind="ring")

    await async_abort_route(RouteAbortContext(hass, registry, session.call_id, settle=settle),
        RouteAbortIntent(reason, sip_status=status))
    await hass.async_block_till_done()
    origin = [event for event in events if event.get("endpoint_id") == "hall"
        and event.get("state") in TERMINAL_STATES]
    assert len(origin) == 1, "A group feature published a competing source terminal state"
    assert origin[0]["call_id"] == session.call_id
    assert origin[0]["generation"] == session.generation
    assert origin[0]["state"] == state
    assert origin[0]["reason"] == reason.value
    assert origin[0]["terminal_reason"] == reason.value
    if status:
        assert origin[0]["sip_status_code"] == status
    else:
        assert "sip_status_code" not in origin[0], "Cancellation invented a final INVITE response"
    assert origin[0]["last_sip_event"] == ("SIP_RESPONSE" if status else "CANCEL")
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
    registry.observe_leg(session.call_id, "browser:hall", role="ha_softphone", endpoint_id="hall",
        state="calling", generation=session.generation)
    invite = replace(_invite(), caller="Door", target="Empty group")
    registry.set_pending_invite(session.call_id, invite)
    await hass.async_block_till_done()
    events.clear()

    def no_member(*args, **kwargs):
        raise AssertionError("An empty group must not prepare a participant")

    entry = RosterEntry("empty", name="Empty group",
        metadata=materialize_ring_step({"members": [], "ring_timeout": 30}))
    group = RingGroupRuntime(hass=hass, config=initialize_duration_config({"sip_port": 5060}),
        local_ip="192.0.2.10", ha_peer_name=lambda _hass: "House",
        browser_leg_for_member=no_member, logical_endpoint_for_member=no_member,
        prepare_outbound_leg=no_member, terminate_sip_bridge=no_member)
    await run_ring_group_call(group, invite, entry, [], [], origin_endpoint_id="hall")
    await hass.async_block_till_done()

    terminal = [event for event in events if event.get("endpoint_id") == "hall"
        and event.get("state") in TERMINAL_STATES]
    assert len(terminal) == 1, "The orchestrator published a source terminal before its final intent"
    assert terminal[0]["reason"] == TerminalReason.TRANSPORT_UNREACHABLE.value
    assert terminal[0]["terminal_reason"] == TerminalReason.TRANSPORT_UNREACHABLE.value
    assert terminal[0]["sip_status_code"] == 480
    assert terminal[0]["call_id"] == session.call_id
    assert terminal[0]["generation"] == session.generation
    assert session.termination_intent.reason is TerminalReason.TRANSPORT_UNREACHABLE
    assert session.terminated.is_set() and not registry.sessions
    assert not runtime.endpoints.require("hall").active_call_id


async def test_browser_offer_preserves_group_control_until_cancellation_cleanup(hass, routing):
    runtime, _events = routing
    registry = runtime.sip
    invite = replace(_invite(), target="Browser group")
    session = registry.upsert(invite.call_id, state="ringing", owner="router",
        caller=invite.caller, callee=invite.target, source_endpoint_id="esp")
    registry.claim_endpoint(session.call_id, "esp", role="source")
    registry.add_leg(session.call_id, invite.call_id, role="caller", endpoint_id="esp",
        state="ringing")
    registry.set_pending_invite(session.call_id, invite)
    control = session.control
    receiver = runtime.endpoints.require("browser")
    entry = RosterEntry("browser-group", name=invite.target,
        metadata=materialize_ring_step({"members": [receiver.endpoint_id], "ring_timeout": 30}))

    def no_native(*args, **kwargs):
        raise AssertionError("This browser-only offer has no SIP Contact")

    group = RingGroupRuntime(hass=hass, config=initialize_duration_config({"sip_port": 5060}),
        local_ip="192.0.2.10", ha_peer_name=lambda _hass: "House",
        browser_leg_for_member=lambda *_: BrowserLeg(receiver.endpoint_id, receiver.endpoint_id,
            receiver.name, receiver.device_id), logical_endpoint_for_member=lambda *_: receiver,
        prepare_outbound_leg=no_native, terminate_sip_bridge=no_native)
    task = asyncio.create_task(run_ring_group_call(group, invite, entry, [], []))
    session.own_task(task, name="ring_group")
    try:
        async with asyncio.timeout(1):
            while session.browser_participant(receiver.endpoint_id) is None:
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
