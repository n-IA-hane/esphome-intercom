"""A pending SIP drain owns its captured Leg, never a later participation."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.sip.calls import attach_sip_client
from custom_components.voip_stack.drivers.sip.retirement import PreparedDestinationRetirement
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.operations import OperationRevoked
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from tests.support.reference_driver import Gate, PortDriver


class WatchedPortDriver(PortDriver):
    """An in-memory media participant with a controlled lifetime observer."""

    def __init__(self, registry, session, leg, watcher):
        super().__init__(registry, session, leg)
        self.observer = watcher

    @property
    def lifetime_task(self):
        return self.observer


def pending_call(*, watcher_factory=None):
    """Compose actual SIP client identity without opening network transports."""
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("pending-retirement", state="ringing", owner="bridge")
    source = registry.add_leg(session.call_id, "caller", kind=LegKind.SIP, role="caller", state="ringing")
    source_driver = source.bind_driver(PortDriver(registry, session, source))
    registry.attach_leg_media(session.call_id, source.leg_id, "audio", source_driver.port)
    client = SipCallClient(local_ip="127.0.0.1", local_name="pending",
        local_sip_port=0, local_rtp_port=0, call_id="destination")
    attach_sip_client(registry, session.call_id, "destination", client,
        role="callee", state="ringing")
    leg = session.legs["destination"]
    watcher = (session.create_task(watcher_factory(), name="captured-watcher")
        if watcher_factory is not None else None)
    driver = leg.bind_driver(WatchedPortDriver(registry, session, leg, watcher))
    registry.attach_leg_media(session.call_id, leg.leg_id, "audio", driver.port)
    retirement = PreparedDestinationRetirement.capture(
        registry, session, leg.leg_id, client, "")
    return registry, session, source_driver, driver, retirement


@pytest.mark.asyncio
async def test_pending_retirement_cannot_close_retained_or_same_id_successor_media():
    registry, session, source, old, retirement = pending_call()
    unrelated_closes = []

    async def close_staging(reason):
        unrelated_closes.append(reason)

    staging = session.add_resource("pending_bridge_media:caller", object(), close_staging)
    try:
        with SessionHandoff(registry, session):
            retirement.commit()
        successor_leg = registry.add_leg(session.call_id, old.leg_id,
            kind=LegKind.SIP, role="callee", state="ringing")
        successor = successor_leg.bind_driver(PortDriver(registry, session, successor_leg))
        registry.attach_leg_media(session.call_id, successor_leg.leg_id, "audio", successor.port)
        task = retirement.finalize()
        assert retirement.finalize() is task
        await task
        assert old.leg.closed and old.port.closes == 1
        assert session.legs[successor_leg.leg_id] is successor_leg
        assert registry.get_leg_media(session.call_id, successor_leg.leg_id).audio is successor.port
        assert successor.current() and not successor.port.closed
        assert source.current() and not source.port.closed
        assert staging in session.resources and not unrelated_closes
        await retirement.close("second waiter")
        assert old.port.closes == 1 and not session.cleanup_tasks
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_pending_retirement_rollback_restores_membership_without_starting_cleanup():
    registry, session, source, old, retirement = pending_call()
    before = session.control, session.routing_origin, session.routing_permissions
    try:
        with pytest.raises(RuntimeError, match="publication failed"):
            with SessionHandoff(registry, session):
                retirement.commit()
                raise RuntimeError("publication failed")
        assert not retirement.committed and retirement.cleanup_task is None
        assert session.legs[old.leg_id] is old.leg and old.current()
        assert registry.get_leg_media(session.call_id, old.leg_id).audio is old.port
        assert (session.control, session.routing_origin, session.routing_permissions) == before
        assert not source.port.closed and not old.port.closed
        assert not session.resources and not session.cleanup_tasks
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_replaced_pending_leg_revokes_retirement_before_any_mutation():
    registry, session, source, old, retirement = pending_call()
    try:
        assert registry.remove_leg(session.call_id, old.leg_id) is old.leg
        successor = registry.add_leg(session.call_id, old.leg_id, kind=LegKind.SIP, role="callee", state="ringing")
        successor.bind_driver(PortDriver(registry, session, successor))
        with pytest.raises(OperationRevoked):
            retirement.commit()
        assert session.legs[old.leg_id] is successor and source.current()
        assert not retirement.committed and not session.resources
        assert not old.leg.closed and not successor.closed
    finally:
        await old.leg.close("test cleanup")
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_first", [False, True])
async def test_pending_retirement_drains_observer_and_retains_its_failure(terminal_first):
    gate = Gate()

    async def observe():
        try:
            await gate.wait()
        finally:
            raise RuntimeError("observer drain failed")

    registry, session, source, old, retirement = pending_call(watcher_factory=observe)
    await gate.entered.wait()
    try:
        with SessionHandoff(registry, session):
            retirement.commit()
        if terminal_first:
            result = await session.terminate(TerminationIntent(TerminalReason.LOCAL_HANGUP))
            assert result.errors, "Terminal cleanup discarded the captured observer failure"
        else:
            with pytest.raises(BaseExceptionGroup) as failure:
                await retirement.finalize()
            assert [str(error) for error in failure.value.exceptions] == ["observer drain failed"]
            assert source.current() and not source.port.closed
        assert old.leg.closed and old.port.closes == 1
        assert retirement.watcher.done()
        assert not session.cleanup_tasks
    finally:
        gate.release.set()
        await registry.shutdown()


@pytest.mark.asyncio
async def test_pending_drain_runs_admitted_completions_once_after_physical_close():
    registry, session, source, old, retirement = pending_call()
    entered, release = asyncio.Event(), asyncio.Event()
    observations = []
    original = old.leg.closer

    async def gated(reason):
        entered.set()
        await release.wait()
        await original(reason)

    async def first():
        observations.append(("first", old.leg.closed, old.port.closes))
        raise ValueError("first completion failed")

    async def second():
        observations.append(("second", old.leg.closed, old.port.closes))

    old.leg.closer = gated
    try:
        with SessionHandoff(registry, session):
            retirement.commit()
        retirement.retire(after=first)
        task = retirement.finalize()
        await entered.wait()
        retirement.retire(after=first)
        retirement.retire(after=second)
        assert retirement.finalize() is task and not observations
        assert not old.leg.closed and source.current()
        release.set()
        with pytest.raises(ValueError, match="first completion failed"):
            await task
        assert observations == [("first", True, 1), ("second", True, 1)]
        assert source.current() and not source.port.closed and session.live
        assert not retirement._actions.pending
    finally:
        release.set()
        await registry.shutdown()
