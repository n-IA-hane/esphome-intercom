"""HA termination preserves fork scope and delegates to real Call cleanup."""

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

import asyncio

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.services import softphone_commands, softphone_termination
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from .support.reference_driver import PortDriver
from .command_test_inputs import command_runtime as command_runtime

pytestmark = pytest.mark.ha


def command(lab, session, endpoint_id="kitchen"):
    endpoint = lab.endpoints.require(endpoint_id)
    return softphone_commands.BrowserCallCommand(endpoint_id, endpoint, endpoint.name,
        endpoint.device_id, session.call_id, lab.calls)


async def test_pending_ring_group_hangup_cancels_only_its_leg(command_runtime):
    lab = command_runtime
    session, driver = lab.create()
    dial = lab.offer(session, "kitchen", "bedroom")
    future = asyncio.get_running_loop().create_future()
    PendingRoute(future=future, ring_group_endpoint_ids=("kitchen", "bedroom")).publish(lab.calls, session.call_id)
    await softphone_termination.async_hangup_browser_call(lab.hass, command(lab, session))
    offer = dial.offers.pending["browser:kitchen:document-kitchen"]
    assert offer.response.done() and offer.choice.action == "cancel"
    assert offer.choice.decline_reason == "local_hangup"
    assert not dial.offers.pending["browser:bedroom:document-bedroom"].response.done()
    assert not future.done() and session.live and not driver.port.closed


@pytest.mark.parametrize("winner", ["kitchen", "bedroom"])
async def test_hangup_after_adoption_uses_participation_not_the_undrained_dial(
    command_runtime, winner,
):
    lab = command_runtime
    session, driver = lab.create(endpoint_id=winner, state="in_call")
    if winner != "kitchen":
        lab.calls.claim_endpoint(session.call_id, "kitchen", role="group_candidate")
        lab.calls.observe_leg(session.call_id, "browser:kitchen", kind=LegKind.BROWSER, role="ha_softphone", projects_account=True,
            state="ringing", endpoint_id="kitchen")
        leg = session.legs["browser:kitchen"]
        leg.bind_driver(PortDriver(lab.calls, session, leg))
    dial = lab.offer(session, "kitchen", "bedroom")
    future = asyncio.get_running_loop().create_future()
    PendingRoute(future=future, ring_group_endpoint_ids=("kitchen", "bedroom")).publish(lab.calls, session.call_id)
    payload = dial.offers.pending[f"browser:{winner}:document-{winner}"].leg
    receipt = dial.adopt(payload, driver.leg)
    assert receipt.current and not dial.accepting and not future.done()
    await softphone_termination.async_hangup_browser_call(lab.hass, command(lab, session))
    if winner == "kitchen":
        assert session.terminated.is_set() and not receipt.current
        assert session.termination_intent.reason is TerminalReason.LOCAL_HANGUP
        assert session.termination_intent.actor_endpoint_id == "kitchen"
        assert driver.port.closes == 1
    else:
        assert receipt.current and session.live and driver.port.closes == 0
        assert not future.done()
        assert lab.endpoints.require(winner).active_call_id == session.call_id


async def test_source_hangup_preserves_local_intent_with_a_candidate_claim(command_runtime):
    lab = command_runtime
    session, driver = lab.create(role="candidate")
    session.update_participants(source_endpoint_id="kitchen")
    lab.offer(session, "bedroom")
    future = asyncio.get_running_loop().create_future()
    PendingRoute(future=future, ring_group_endpoint_ids=("bedroom",)).publish(lab.calls, session.call_id)
    assert session.endpoint_claims["kitchen"] == "candidate"
    await softphone_termination.async_hangup_browser_call(lab.hass, command(lab, session))
    assert session.terminated.is_set() and driver.port.closes == 1
    assert session.termination_intent.reason is TerminalReason.LOCAL_HANGUP
    assert session.termination_intent.actor_endpoint_id == "kitchen"


async def test_outbound_hangup_delegates_to_session_cleanup_owner(command_runtime):
    lab = command_runtime
    session, driver = lab.create(role="source", state="in_call")
    await softphone_termination.async_hangup_browser_call(lab.hass, command(lab, session))
    assert session.terminated.is_set()
    assert session.terminal_reason is TerminalReason.LOCAL_HANGUP
    closed = await session.terminate(session.termination_intent)
    assert driver.port.closes == 1 and not closed.errors
    assert all(resource.name in closed.closed_resources for resource in session.resources)
    assert not session.endpoint_claims
    assert not lab.endpoints.require("kitchen").active_call_id
    await softphone_termination.async_hangup_browser_call(lab.hass, command(lab, session))
    assert driver.port.closes == 1


def bridge(lab):
    session, driver = lab.create("source-call", role="source", state="in_call")
    client = SipCallClient(local_ip="127.0.0.1", local_name="peer",
        local_sip_port=5060, local_rtp_port=0, call_id="dest-call")
    sip_calls.attach_sip_client(lab.calls, session.call_id, "dest-call", client, state="calling")
    lab.calls.set_bridge_link(session.call_id, "dest-call")
    return session, driver, client


async def test_bridge_termination_delegates_projection_to_session_owner(command_runtime):
    lab = command_runtime
    session, driver, client = bridge(lab)
    result = await softphone_termination.async_terminate_sip_bridge_session(lab.hass, session.call_id)
    assert result == (True, "source-call", "dest-call", True, True)
    assert session.terminated.is_set() and session.terminal_reason is TerminalReason.LOCAL_HANGUP
    await asyncio.wait_for(client.wait_media_closed(), 1)
    closed = await session.terminate(session.termination_intent)
    assert driver.port.closes == 1 and not closed.errors
    assert all(resource.name in closed.closed_resources for resource in session.resources)
    assert not session.endpoint_claims
    assert not lab.calls.sessions and not lab.endpoints.require("kitchen").active_call_id


async def test_bridge_termination_rejects_stale_generation(command_runtime):
    lab = command_runtime
    session, driver, client = bridge(lab)
    control = session.control
    resource_ids = tuple(id(resource) for resource in session.resources)
    result = await softphone_termination.async_terminate_sip_bridge_session(lab.hass,
        session.call_id, expected_generation=session.generation + 1)
    assert result == (False, "", "", False, False)
    assert session.live and session.control is control and driver.port.closes == 0
    assert tuple(id(resource) for resource in session.resources) == resource_ids
    assert sip_calls.sip_client_for(lab.calls, "dest-call") is client
