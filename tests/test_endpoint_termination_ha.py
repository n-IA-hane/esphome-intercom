"""Transport termination drains the real Call once and projects its cause."""

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.ha.sip.endpoint_termination import EndpointTerminationHandler
from custom_components.voip_stack.ha.composition.call_views import bind_state_publisher
from custom_components.voip_stack.ha.presentation.call_projection import project_session_termination
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationInitiator, TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.ha.sip.signaling import prepare_sip_termination
from .command_test_inputs import command_runtime as command_runtime
from .support.reference_driver import Gate, ReferencePort

pytestmark = pytest.mark.ha


@pytest.fixture
async def termination_runtime(command_runtime):
    lab = command_runtime
    lab.calls.bind_termination_preparer(
        lambda session, intent: prepare_sip_termination(lab.hass, session, intent))
    lab.calls.bind_termination_observer(
        lambda session, intent: project_session_termination(lab.hass, session, intent))
    bind_state_publisher(lab.hass, lab.calls)
    events = []

    @callback
    def observe(event):
        events.append(dict(event.data))

    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, observe)
    try:
        yield SimpleNamespace(lab=lab, events=events, handler=EndpointTerminationHandler(lab.hass))
    finally:
        unsubscribe()


def terminal_events(runtime, session):
    return [event for event in runtime.events
        if event.get("call_id") == session.call_id and event.get("terminal_reason")]


def unowned_phone_call(lab, identity, route_kind):
    """An ingress Call owns media but has not admitted a browser participant."""
    session = lab.calls.upsert(identity, state="ringing", caller="Door",
        callee="Destination", route_kind=route_kind)
    port = ReferencePort()
    assert lab.calls.own_resource(identity, "incoming_media", port,
        lambda _reason: port.close())
    return session, port


async def test_duplicate_transport_termination_has_no_side_effects(termination_runtime):
    runtime = termination_runtime
    session, driver = runtime.lab.create(state="in_call")
    await runtime.handler.handle(session.call_id)
    await runtime.lab.hass.async_block_till_done()
    first_events = tuple(terminal_events(runtime, session))
    assert len(first_events) == 1 and driver.port.closes == 1
    assert session.terminal_reason is TerminalReason.REMOTE_HANGUP
    assert session.termination_intent.initiator is TerminationInitiator.REMOTE_PEER
    first_result = await session.terminate(session.termination_intent)

    await runtime.handler.handle(session.call_id)
    assert not runtime.handler.request(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
    await runtime.lab.hass.async_block_till_done()
    assert tuple(terminal_events(runtime, session)) == first_events
    assert await session.terminate(session.termination_intent) is first_result
    assert driver.port.closes == 1 and not first_result.errors


async def test_sync_request_claims_once_then_drains_in_runtime_task(termination_runtime):
    runtime = termination_runtime
    session, driver = runtime.lab.create(state="in_call")
    gate = Gate()
    closes = []

    async def close(reason):
        closes.append(reason)
        await gate.wait()

    assert runtime.lab.calls.own_resource(session.call_id, "delayed_cleanup", gate, close)
    assert runtime.handler.request(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
    assert not session.live
    assert not runtime.handler.request(session.call_id, TerminationIntent(TerminalReason.REMOTE_HANGUP))
    try:
        await asyncio.wait_for(gate.entered.wait(), 1)
        assert not session.terminated.is_set()
        assert closes == [TerminalReason.LOCAL_HANGUP]
    finally:
        gate.release.set()
    await asyncio.wait_for(session.terminated.wait(), 1)
    await runtime.lab.hass.async_block_till_done()
    assert session.terminal_reason is TerminalReason.LOCAL_HANGUP
    assert driver.port.closes == 1 and len(terminal_events(runtime, session)) == 1


async def test_bridge_termination_delegates_cleanup_to_the_session(termination_runtime):
    runtime = termination_runtime
    lab = runtime.lab
    session, port = unowned_phone_call(lab, "call-1", "bridge")
    client = SipCallClient(local_ip="127.0.0.1", local_name="peer",
        local_sip_port=5060, local_rtp_port=0, call_id="dest-1")
    sip_calls.attach_sip_client(lab.calls, session.call_id, "dest-1", client, state="calling")
    lab.calls.set_bridge_link(session.call_id, "dest-1")
    await runtime.handler.handle(session.call_id, "remote_hangup")
    await lab.hass.async_block_till_done()
    await asyncio.wait_for(client.wait_media_closed(), 1)
    result = await session.terminate(session.termination_intent)
    assert port.closes == 1 and not result.errors
    assert "incoming_media" in result.closed_resources
    assert not lab.calls.sessions and session.terminated.is_set()
    assert session.termination_intent.initiator is TerminationInitiator.REMOTE_PEER
    events = terminal_events(runtime, session)
    assert len(events) == 1
    assert (events[0]["state"], events[0]["call_id"], events[0]["reason"]) == (
        "idle", "call-1", "remote_hangup")


async def test_pending_softphone_termination_uses_owning_endpoint(termination_runtime):
    runtime = termination_runtime
    session, driver = runtime.lab.create("call-2", endpoint_id="bedroom")
    runtime.lab.calls.transition(session.call_id, route_kind="answer_ha")
    await runtime.handler.handle(session.call_id, "cancelled")
    await runtime.lab.hass.async_block_till_done()
    events = terminal_events(runtime, session)
    assert len(events) == 1
    assert (events[0]["state"], events[0]["endpoint_id"], events[0]["call_id"]) == (
        "cancelled", "bedroom", "call-2")
    assert events[0]["reason"] == "cancelled" and events[0]["last_sip_event"] == "CANCEL"
    assert driver.port.closes == 1 and session.terminal_reason is TerminalReason.CANCELLED
    assert not runtime.lab.endpoints.require("bedroom").active_call_id
    assert not runtime.lab.endpoints.require("kitchen").active_call_id


async def test_early_redial_requires_one_pair_and_its_own_silent_contact(command_runtime, monkeypatch):
    from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
    from custom_components.voip_stack.ha.sip.endpoint_termination import _redial_pair
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.pbx.call.phases import LegKind

    lab = command_runtime
    session, _ = lab.create(state="in_call", role="source")
    source = session.legs["browser:kitchen"]
    source.media_client_id = "document"
    lab.calls.bind_document_controller(session, source, document_id="document", user_id=lab.context.user_id)
    lab.calls.claim_endpoint(session.call_id, "bedroom", role="destination")
    target = lab.calls.add_leg(session.call_id, "winner", kind=LegKind.SIP,
        role="callee", state="in_call", endpoint_id="bedroom")
    assert session.claim_answer(session.token, lambda: True)
    winner = OutboundLeg("bedroom", None, object(), None, endpoint_id="bedroom")
    silent = OutboundLeg("bedroom", None, SimpleNamespace(awaiting_initial_response=True), None,
                         endpoint_id="bedroom")
    dial = SimpleNamespace(selected_payload=winner, acceptance_limit=1, attempts=[winner, silent])
    monkeypatch.setattr(session.artifacts, "dial_attempt", dial)
    prepared = SimpleNamespace(outgoing=(target, winner.client), bye_started=None)
    assert {claim.value.endpoint_id for claim in _redial_pair(session, prepared)} == {"kitchen", "bedroom"}

    dial.acceptance_limit = 2
    assert not _redial_pair(session, prepared)
    dial.acceptance_limit = 1
    silent.endpoint_id = "office"
    assert not _redial_pair(session, prepared)
    silent.endpoint_id = "bedroom"
    lab.endpoints.register(PhoneEndpoint("office", "Office", kind="browser"))
    lab.calls.claim_endpoint(session.call_id, "office", role="destination")
    assert not _redial_pair(session, prepared)


async def test_early_router_cancel_publishes_one_terminal_event(termination_runtime):
    runtime = termination_runtime
    session, port = unowned_phone_call(runtime.lab, "call-3", "group")
    await runtime.handler.handle(session.call_id, "cancelled")
    await runtime.lab.hass.async_block_till_done()
    events = terminal_events(runtime, session)
    assert len(events) == 1
    assert (events[0]["state"], events[0]["route_kind"], events[0]["last_sip_event"]) == (
        "cancelled", "group", "CANCEL")
    assert port.closes == 1 and session.terminal_reason is TerminalReason.CANCELLED


async def test_preanswer_cancel_without_phone_owner_projects_bridge_terminal(termination_runtime):
    runtime = termination_runtime
    session, port = unowned_phone_call(runtime.lab, "call-4", "trunk")
    await runtime.handler.handle(session.call_id, "remote_hangup")
    await runtime.lab.hass.async_block_till_done()
    events = terminal_events(runtime, session)
    assert len(events) == 1
    assert (events[0]["state"], events[0]["route_kind"], events[0]["last_sip_event"]) == (
        "idle", "trunk", "BYE")
    assert port.closes == 1 and session.terminal_reason is TerminalReason.REMOTE_HANGUP
