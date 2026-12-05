"""The common pickup owner admits only an unused, exact ingress occurrence."""

from __future__ import annotations

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

import asyncio

import pytest

from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase
from custom_components.voip_stack.pbx.call.termination import (
    TerminationInitiator,
    TerminationIntent,
)
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError, PickupRefusal
from custom_components.voip_stack.pbx.dial.preliminary_pickup import (
    PreliminaryPickupMedia,
    prepare_preliminary_pickup,
)
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointKind, PhoneEndpoint
from tests.support.reference_driver import PortDriver


def preliminary(*, initial=False):
    registry = CallRegistry(allow_dark_sessions=True)
    if initial:
        session = registry.upsert("C2", state="connecting")
        session.artifacts.routing_decisions[("initial", session.call_id)] = {}
    else:
        session = registry.create_session("C2", event_only=True)
    return registry, session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial", [False, True], ids=["observation", "initial-window"]
)
async def test_unused_preliminary_is_retired_before_the_pickup_continues(initial):
    registry, session = preliminary(initial=initial)
    assert await prepare_preliminary_pickup(registry, session.call_id) is None
    assert registry.get_session(session.call_id) is None
    assert session.termination_intent.reason is TerminalReason.FORWARDED
    assert session.termination_intent.initiator is TerminationInitiator.ROUTING
    assert not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "occupied", ["materialized", "claim", "resource", "route", "task", "leg", "media"]
)
async def test_owned_preliminary_is_refused_without_retiring_any_owner(occupied):
    registry, session = preliminary()
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint("picker", "Picker", kind=EndpointKind.BROWSER))
    registry.bind_endpoint_registry(endpoints)
    closed = []
    worker = None
    if occupied == "materialized":
        session.materialize()
    elif occupied == "claim":
        assert registry.claim_endpoint(session.call_id, "picker")
    elif occupied == "resource":
        session.add_resource("held", object(), lambda reason: closed.append(reason))
    elif occupied == "route":
        PendingRoute(future=asyncio.get_running_loop().create_future()).publish(registry, session.call_id)
    elif occupied == "task":
        worker = session.create_task(asyncio.Event().wait(), name="held")
    elif occupied == "leg":
        registry.add_leg(session.call_id, "owned", kind=LegKind.SIP, role="caller", state="ringing")
    captured = (
        session.control,
        session.phase,
        session.revision,
        tuple(session.resources),
        dict(session.legs),
        dict(session.endpoint_claims),
    )
    try:
        with pytest.raises(PickupError) as caught:
            await prepare_preliminary_pickup(
                registry, session.call_id, media_pending=occupied == "media"
            )
        assert caught.value.refusal is PickupRefusal.BUSY
        assert registry.get_session(session.call_id) is session and session.live
        assert (
            session.control,
            session.phase,
            session.revision,
            tuple(session.resources),
            dict(session.legs),
            dict(session.endpoint_claims),
        ) == captured
        assert not session.termination_started.is_set() and not closed
        if worker is not None:
            assert not worker.done()
    finally:
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "initial", [False, True], ids=["authenticated", "initial-window"]
)
async def test_retained_preliminary_prepares_the_same_driver_without_moving_it(initial):
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("C2", state="connecting")
    if initial:
        session.artifacts.routing_decisions[("initial", session.call_id)] = {}
    leg = registry.add_leg(session.call_id, "picker", kind=LegKind.SIP, role="caller", state="connecting")
    driver = leg.bind_driver(PortDriver(registry, session, leg))
    assert leg.phase is LegPhase.INVITING
    captured = (leg, driver, driver.port, session.control)
    calls = []

    def prepare():
        calls.append(driver)
        registry.attach_leg_media(session.call_id, leg.leg_id, "audio", driver.port)

    try:
        result = await prepare_preliminary_pickup(
            registry,
            session.call_id,
            media=PreliminaryPickupMedia(driver, prepare),
            media_pending=True,
        )
        assert result is driver and calls == [driver]
        assert (leg, leg.driver, driver.port, session.control) == captured
        assert driver.session is session and session.legs[leg.leg_id] is leg
        assert registry.leg_index[leg.leg_id] == session.call_id
        assert not session.absorbed_into_call_id and session.live
        assert not session.termination_started.is_set()
        assert leg.media.audio is driver.port and not driver.port.closed
    finally:
        await session.terminate(TerminationIntent(TerminalReason.CANCELLED))
    assert driver.port.closes == 1


@pytest.mark.asyncio
async def test_cancelled_preliminary_waiter_still_drains_its_captured_retirement():
    registry, session = preliminary(initial=True)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    class CapturedCleanup:
        def validate(self, current):
            assert current is session and current.live

        async def run(self):
            assert not session.live and session.termination_started.is_set()
            calls.append(session)
            entered.set()
            await release.wait()

    cleanup = CapturedCleanup()

    def capture(current, intent):
        assert current is session and current.live
        assert intent.reason is TerminalReason.FORWARDED
        return cleanup

    task = asyncio.create_task(
        prepare_preliminary_pickup(
            registry, session.call_id, prepare_termination=capture
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        assert calls == [session]
        assert registry.get_session(session.call_id) is None
        assert not session.tasks and not session.cleanup_tasks
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
