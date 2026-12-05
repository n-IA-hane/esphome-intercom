"""A failed forward drains only resources still owned by that attempt."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.composition.routing.forward_operation import ForwardOperation
from custom_components.voip_stack.ha.composition.forward_runtime import ForwardSource
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.dial.route_abort import RouteAbortContext
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("replacement", ["none", "generation", "leg", "control", "entry-control"])
async def test_failed_forward_cleanup_rechecks_ownership_after_media_rollback(replacement, monkeypatch):
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint("target", "Target", "sip_account", availability="available"))
    registry = CallRegistry()
    registry.activate()
    registry.bind_endpoint_registry(endpoints)
    clients = []

    def client():
        value = SipCallClient(local_ip="127.0.0.1", local_name="Target", local_sip_port=0,
            local_rtp_port=0, call_id="destination")
        monkeypatch.setattr(value, "close", AsyncMock(wraps=value.close))
        clients.append(value)
        return value

    def attach(session, current):
        with registry.state_operation():
            registry.claim_endpoint(session.call_id, "target", role="destination")
            sip_calls.attach_sip_client(registry, session.call_id, "destination", current,
                endpoint_id="target", role="callee", state="in_call")
            registry.set_bridge_link(session.call_id, "destination")
        return sip_calls.client_leg_for(registry, current, call_id=session.call_id)

    session = registry.upsert("source", owner="router", state="in_call", dest_endpoint_id="target")
    original_client = client()
    original_leg = attach(session, original_client)
    source = ForwardSource(session, original_leg.driver,
        SimpleNamespace(invite=None), session.control)
    abort = RouteAbortContext(registry, session.call_id,
        route_control=session.control, resume_control=session.control)
    operation = ForwardOperation(SimpleNamespace(), registry, source, None, session.artifacts, abort)
    operation.client = original_client
    operation.destination_call_id = original_leg.leg_id
    operation.claimed_endpoint_id = "target"
    entered, release = asyncio.Event(), asyncio.Event()

    async def rollback():
        entered.set()
        await release.wait()

    operation.prepared_media = SimpleNamespace(rollback=rollback, committed=False)
    if replacement == "entry-control":
        with SessionHandoff(registry, session):
            session.install_application_control(SimpleNamespace(session=session))
    task = asyncio.create_task(operation.cleanup_failed_route(TerminalReason.ROUTE_FAILED))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        successor, next_client, next_leg = session, original_client, original_leg
        if replacement == "generation":
            await registry.terminate_call_wait(session.call_id, intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))
            successor = registry.upsert("source", owner="router", state="in_call", dest_endpoint_id="target")
            next_client = client()
            next_leg = attach(successor, next_client)
        elif replacement == "leg":
            assert registry.remove_leg(session.call_id, original_leg.leg_id) is original_leg
            next_client = client()
            next_leg = attach(session, next_client)
        elif replacement == "control":
            with SessionHandoff(registry, session):
                session.install_application_control(SimpleNamespace(session=session))
        successor_control = successor.control
        release.set()
        await asyncio.wait_for(task, 1)
        if replacement == "none":
            assert original_leg.leg_id not in session.legs
            assert not session.endpoint_claims and not registry.bridge_link_for(session.call_id)
            original_client.close.assert_awaited_once()
        else:
            assert registry.get_session(successor.call_id) is successor and successor.live
            assert successor.control is successor_control
            assert successor.legs.get(next_leg.leg_id) is next_leg
            assert next_leg.dialog is next_client
            assert successor.endpoint_claims == {"target": "destination"}
            assert successor.participants.dest_endpoint_id == "target"
            assert registry.bridge_link_for(successor.call_id) == "destination"
            next_client.close.assert_not_awaited()
            if replacement == "leg":
                original_client.close.assert_awaited_once()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await registry.shutdown()
        for value in clients:
            await value.close()
        endpoints.close()
