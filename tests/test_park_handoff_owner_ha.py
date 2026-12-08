"""The real membership handoff retains preparation and retirement ownership."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition import parking
from custom_components.voip_stack.pbx import park
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from tests.support.parking_inputs import MemoryApplicationDriver
from tests.support.reference_driver import Gate, MemoryRelay, PortDriver


pytestmark = pytest.mark.ha




@pytest.fixture
async def conversation(hass):
    calls = CallRegistry(allow_dark_sessions=True)
    calls.activate()
    endpoints = EndpointRegistry()
    for identity in ("source", "operator"):
        endpoints.register(PhoneEndpoint(
            endpoint_id=identity, name=identity, username=identity,
            kind="sip_account", availability="available",
        ))
    calls.bind_endpoint_registry(endpoints)
    runtime = VoipStackRuntime({}, {}, {}, endpoints, None, sip=calls)
    entry = MockConfigEntry(domain="voip_stack", data={
        "parking": {"access": "700", "slots": ["701", "702"], "timeout": 0,
                    "return_timeout": None, "return_destination": "", "hold_media": ""},
    })
    entry.runtime_data = runtime
    entry.add_to_hass(hass)
    parking.compose_parking(hass, runtime)
    session = calls.upsert("retained-conversation", state="in_call", owner="bridge",
        caller="Caller", callee="Operator", source_endpoint_id="source",
        dest_endpoint_id="operator")
    source_leg = calls.add_leg(session.call_id, "source", kind=LegKind.SIP, role="caller",
        state="in_call", endpoint_id="source")
    operator_leg = calls.add_leg(session.call_id, "operator", kind=LegKind.SIP, role="callee",
        state="in_call", endpoint_id="operator")
    source = source_leg.bind_driver(MemoryApplicationDriver(hass, calls, session, source_leg))
    operator = operator_leg.bind_driver(PortDriver(calls, session, operator_leg))
    calls.attach_leg_media(session.call_id, source.leg_id, "audio", source.port)
    calls.attach_leg_media(session.call_id, operator.leg_id, "audio", operator.port)
    assert calls.claim_endpoint(session.call_id, "source", role="source")
    assert calls.claim_endpoint(session.call_id, "operator", role="destination")
    assert session.claim_answer(session.token, lambda: True)
    relay = MemoryRelay(source.port, operator.port)
    relay.media_connection.commit()
    calls.attach_relay(session.call_id, relay)
    calls.set_bridge_link(session.call_id, operator.leg_id)
    state = SimpleNamespace(hass=hass, runtime=runtime, calls=calls, session=session,
        source=source, operator=operator, relay=relay, lot=parking.get_parking_lot(hass))
    try:
        yield state
    finally:
        if source.preparation_gate is not None:
            source.preparation_gate.release.set()
        if relay.stop_gate is not None:
            relay.stop_gate.release.set()
        await runtime.services.shutdown(calls)


def retained_snapshot(state):
    """Capture exact public resources before admission, including consumers."""
    session = state.session
    return (session.control, session.committed_state, tuple(session.legs.items()),
        tuple(session.endpoint_claims.items()), tuple(session.resources),
        state.source.port.attachment, state.operator.port.attachment,
        state.calls.resource_for(session.call_id, "relay"))


async def test_park_cancellation_before_adoption_restores_exact_conversation(conversation):
    state = conversation
    state.source.preparation_gate = Gate()
    before = retained_snapshot(state)
    command = asyncio.create_task(parking.park_call(
        state.hass, state.session, "operator",
    ))
    await asyncio.wait_for(state.source.preparation_gate.entered.wait(), 1)
    assert retained_snapshot(state) == before and not state.lot.calls
    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command
    assert retained_snapshot(state) == before and not state.lot.calls
    assert state.source.preparations[0].rollbacks == 1
    assert not state.source.port.closed and not state.operator.port.closed
    assert state.relay.stops == 0 and state.session.live
    state.source.port.dispatch(b"caller after cancelled preparation", None)
    state.operator.port.dispatch(b"operator after cancelled preparation", None)
    assert state.relay.received == [
        b"caller after cancelled preparation", b"operator after cancelled preparation",
    ]


@pytest.mark.parametrize("cancellations", [1, 2])
async def test_park_waiter_cancellation_keeps_committed_drain_with_call(
    conversation, cancellations,
):
    state = conversation
    state.relay.stop_gate = Gate()
    source_leg, source_port = state.source.leg, state.source.port
    command = asyncio.create_task(parking.park_call(
        state.hass, state.session, "operator",
    ))
    await asyncio.wait_for(state.relay.stop_gate.entered.wait(), 1)
    application = state.session.control.application
    receipt = application.commit_receipt
    accepted = tuple(state.session.cleanup_tasks)
    assert accepted and isinstance(application, parking.ParkingCall)
    assert receipt.current and state.lot.calls["701"] is application.parked
    for _ in range(cancellations):
        command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command
    assert all(not task.cancelled() for task in accepted)
    assert state.session.live and receipt.current
    assert state.source.leg is source_leg and state.source.port is source_port
    source_port.dispatch(b"frame during predecessor drain", None)
    assert application.media.received == [b"frame during predecessor drain"]
    state.relay.stop_gate.release.set()
    await asyncio.wait_for(asyncio.gather(*accepted), 1)
    assert state.relay.stops == 1 and state.operator.port.closes == 1
    assert not source_port.closed and receipt.current
    assert state.lot.calls["701"] is application.parked
    source_port.dispatch(b"frame after predecessor drain", None)
    assert application.media.received[-1] == b"frame after predecessor drain"
    assert not state.runtime.rtp_port_pool.snapshot().used_ports


async def test_park_membership_publication_failure_restores_slot_and_exact_ports(
    conversation, monkeypatch,
):
    state = conversation
    before = retained_snapshot(state)
    records = []
    state.calls.subscribe_committed(records.append)
    commit = park.commit_parking
    error = RuntimeError("rejected parking attachment publication")

    def reject(*args, **kwargs):
        application = commit(*args, **kwargs)
        assert state.lot.calls["701"] is application.parked
        assert state.operator.leg_id not in state.session.legs
        raise error

    monkeypatch.setattr(park, "commit_parking", reject)
    with pytest.raises(RuntimeError) as raised:
        await parking.park_call(state.hass, state.session, "operator")
    assert raised.value is error and retained_snapshot(state) == before
    assert not records and not state.lot.calls and state.session.parking is None
    assert state.relay.stops == 0
    assert state.source.port.closes == state.operator.port.closes == 0
    state.source.port.dispatch(b"frame after failed publication", None)
    assert state.relay.received == [b"frame after failed publication"]


@pytest.mark.parametrize("new_route", [False, True])
async def test_park_retirement_error_affects_only_current_commit(conversation, new_route):
    state = conversation
    state.relay.stop_gate = Gate()
    fault = RuntimeError("captured predecessor failed to drain")
    state.relay.stop_error = fault
    command = asyncio.create_task(parking.park_call(
        state.hass, state.session, "operator",
    ))
    await asyncio.wait_for(state.relay.stop_gate.entered.wait(), 1)
    application = state.session.control.application
    captured = tuple(state.session.cleanup_tasks)
    successor = state.session.control.admit_route() if new_route else None
    state.relay.stop_gate.release.set()
    with pytest.raises(RuntimeError) as raised:
        await command
    assert raised.value is fault
    await asyncio.gather(*captured, return_exceptions=True)
    if successor is not None:
        assert successor.current and state.session.live
        application.commit_receipt.require_retained_for(successor)
        assert state.lot.calls["701"] is application.parked
        assert not state.source.port.closed
        state.source.port.dispatch(b"frame for successor route", None)
        assert application.media.received[-1] == b"frame for successor route"
        successor.finish()
        assert state.session.live and application.commit_receipt.current
    else:
        await asyncio.wait_for(state.session.terminated.wait(), 1)
        assert not state.lot.calls
        assert state.session.termination_intent.reason is TerminalReason.ROUTE_FAILED
        assert state.session.termination_intent.detail == "parking_failed"
    assert state.relay.stops == 1
