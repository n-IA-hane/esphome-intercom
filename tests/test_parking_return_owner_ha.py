"""Parking return keeps exact admission even when a real Plan worker finishes."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.composition.routing import call_forwarder
from custom_components.voip_stack.ha.composition.application_composition import compose_plan
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.ha.composition.forward_runtime import ForwardRuntime
from custom_components.voip_stack.ha.composition.parking import (
    ParkingReturnRoute, compose_parking, enter_parking_application, get_parking_lot,
)
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.park import ParkReturnRequest, ParkingReturn
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from tests.support.parking_inputs import parking_application_request
from tests.support.virtual_clock import VirtualClock


pytestmark = pytest.mark.ha


@pytest.fixture
async def return_lab(hass, caplog):
    clock = VirtualClock()
    calls = CallRegistry(allow_dark_sessions=True, clock=clock)
    calls.activate()
    endpoints = EndpointRegistry()
    calls.bind_endpoint_registry(endpoints)
    config = {"advertise_host": "127.0.0.1", "sip_port": 5060, "rtp_port": 10000}
    runtime = VoipStackRuntime(
        config, {}, {}, endpoints, PhoneAdapterRegistry(hass, endpoints), sip=calls,
    )
    entry = MockConfigEntry(domain="voip_stack", data={
        "parking": {"access": "700", "slots": ["701", "702"], "timeout": 0},
    })
    entry.runtime_data = runtime
    entry.add_to_hass(hass)
    compose_parking(hass, runtime)
    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    runtime.plan = compose_plan(hass, resolver, "127.0.0.1")
    destinations = []

    def unavailable(**arguments):
        destinations.append(arguments)
        return None

    forward = ForwardRuntime(
        hass, config, "127.0.0.1", resolver, lambda *_args: (), unavailable,
        runtime.plan,
    )
    route = ParkingReturnRoute(call_forwarder.bind_forward_admission(forward, calls), endpoints.resolve)
    runtime.parking_route = route
    request, driver = parking_application_request(hass, calls)
    result = await enter_parking_application(hass, request, "")
    await asyncio.gather(*tuple(request.session.tasks))
    state = SimpleNamespace(
        calls=calls, session=request.session, runtime=runtime, clock=clock,
        driver=driver, route=route, application=result.application,
        lot=get_parking_lot(hass), destinations=destinations,
    )
    try:
        yield state
    finally:
        await runtime.services.shutdown(calls)
    assert driver.port.closes == 1
    assert not calls.sessions and not request.session.tasks
    assert not request.session.cleanup_tasks and not clock.pending
    assert request.session.task_failures == ()
    assert not [record for record in caplog.records
        if record.name == "custom_components.voip_stack.core.transactions"
        and record.levelname == "ERROR"]


@pytest.mark.parametrize("successor_route", [False, True])
async def test_return_receipt_survives_fast_worker_without_discovering_successor(
    return_lab, monkeypatch, successor_route,
):
    state = return_lab
    received = []
    actual = call_forwarder.async_admit_forward_request
    successor = []

    async def deliver_after_worker(runtime, request):
        # Delay only the result delivery. Admission, Plan, application and worker
        # all remain production owners, including the complete repark commit.
        receipt = await actual(runtime, request)
        result = await receipt.task
        assert result.status == "connected" and result.committed
        await asyncio.sleep(0)
        assert state.calls.task_for(state.session.call_id, "forward") is None
        received.append(receipt)
        if successor_route:
            successor.append(state.session.control.admit_route())
        return receipt

    monkeypatch.setattr(call_forwarder, "async_admit_forward_request", deliver_after_worker)
    previous = state.application
    request = ParkReturnRequest(
        state.application.commit_receipt, state.lot.claim("701", "return:test"),
        DestinationSelection("park.701"), None,
    )
    receipt = await state.route(request)
    assert receipt is not None
    assert len(received) == 1
    assert receipt.operation is received[0].operation
    assert receipt.task is received[0].task and receipt.task.done()
    assert receipt.current is not successor_route
    await asyncio.gather(*tuple(state.session.cleanup_tasks))
    assert not state.session.task_failures
    current = state.session.control.application
    assert current is not previous and current.commit_receipt.current is not successor_route
    assert current.parked is not previous.parked and current.parked.slot == "701"
    assert state.lot.calls["701"] is current.parked
    await previous.close("captured_old_cleanup")
    assert state.lot.calls["701"] is current.parked and state.session.live
    assert state.driver.port is current.media.audio_leg and not state.driver.port.closed
    state.driver.port.dispatch(b"frame after fast repark", None)
    assert current.media.received[-1] == b"frame after fast repark"
    for operation in successor:
        operation.finish()


async def test_return_losing_its_slot_during_discovery_cannot_start_a_route(return_lab, monkeypatch):
    from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError

    state = return_lab
    claim = state.lot.claim("701", "return:original")
    request = ParkReturnRequest(
        state.application.commit_receipt, claim, DestinationSelection("unavailable"), 2,
    )
    discover = call_forwarder._async_build_peer_snapshot
    successor = None

    async def replace_claim(hass):
        nonlocal successor
        claim.rollback()
        successor = state.lot.claim("701", "pickup:new")
        return await discover(hass)

    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", replace_claim)
    with pytest.raises(PlanAdmissionError) as refused:
        await state.route(request)
    assert refused.value.code == "call_changed_during_operation"
    assert successor is not None and successor.current
    assert state.lot.calls["701"].claim is successor
    assert state.session.control.application is state.application
    assert not state.destinations


async def test_return_claim_releases_only_old_slot_after_actual_plan_repark(return_lab):
    state = return_lab
    previous = state.application
    claim = state.lot.claim("701", "timer:exact-return")
    returning = ParkingReturn(claim, previous.commit_receipt, state.route)
    await returning.redirect("park.701", 3)
    async with asyncio.timeout(1):
        while state.session.control.application is previous:
            await asyncio.sleep(0)
    task = state.calls.task_for(state.session.call_id, "forward")
    if task is not None:
        result = await task
        assert result.status == "connected"
    current = state.session.control.application
    await asyncio.gather(*tuple(state.session.tasks))
    await asyncio.gather(*tuple(state.session.cleanup_tasks))
    assert not state.session.task_failures
    assert current.commit_receipt.current and current.parked is not previous.parked
    assert state.lot.calls["701"] is current.parked and not claim.current
    claim.rollback()
    await previous.close("old_timer_cleanup")
    state.clock.advance(3)
    await asyncio.sleep(0)
    assert state.session.live and state.lot.calls["701"] is current.parked
    state.driver.port.dispatch(b"retained repark source", None)
    assert current.media.received[-1] == b"retained repark source"


async def test_return_failure_uses_actual_plan_cause_and_drains_exact_park(return_lab):
    state = return_lab
    claim = state.lot.claim("701", "timer:failed-return")
    returning = ParkingReturn(claim, state.application.commit_receipt, state.route)
    await returning.redirect("sip:unavailable@example.invalid", 4)
    await asyncio.wait_for(state.session.terminated.wait(), 1)
    assert len(state.destinations) == 1
    assert state.session.termination_intent.reason is TerminalReason.TRANSPORT_UNREACHABLE
    assert not state.lot.calls and not claim.current
    assert state.driver.port.closed
