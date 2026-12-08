"""Exact provisional rollback through ordinary core imports and real owners."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.session import CallLeg
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.participation import (
    discard_staged_participation,
    stage_participation,
)
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from tests.support.reference_driver import Gate, PortDriver


def pending_participant(registry, session, identity="pending"):
    """Use the production admission and the protocol-free reference port."""
    leg = CallLeg(identity, LegKind.SIP)
    driver = stage_participation(session, leg)
    registry.attach_leg_media(session.call_id, leg.leg_id, "audio", driver.port)
    return leg, driver.port


@pytest.mark.asyncio
@pytest.mark.parametrize("termination_first", [False, True])
async def test_rollback_and_termination_join_the_exact_pending_owner(termination_first):
    registry = CallRegistry(allow_dark_sessions=True)
    registry.leg_driver_factory = lambda session, leg: PortDriver(registry, session, leg)
    session = registry.upsert("pending-call", state="ringing")
    leg, port = pending_participant(registry, session)
    gate = Gate()
    closed = []

    async def close(reason):
        closed.append(reason)
        await gate.wait()

    leg.closer = close
    marker = session.add_resource("pending-reservation", object(), None)
    intent = TerminationIntent(TerminalReason.CANCELLED)
    try:
        termination = session.start_termination(intent) if termination_first else None
        first = session.create_cleanup_task(discard_staged_participation(session, leg),
            name="pending-first-rollback")
        await asyncio.wait_for(gate.entered.wait(), 1)
        if termination is None:
            termination = session.start_termination(intent)
        second = session.create_cleanup_task(discard_staged_participation(session, leg),
            name="pending-second-rollback")
        first.cancel()
        with pytest.raises(RuntimeError, match="cleanup has started"):
            session.release_leg(leg.leg_id)
        with pytest.raises(RuntimeError, match="cleanup has started"):
            session.release_resource(marker.name)
        assert any(resource is marker for resource in session.resources)
        if termination_first:
            assert session.legs[leg.leg_id] is leg
        else:
            assert leg.leg_id not in session.legs
        assert not port.closed and len(closed) == 1
        gate.release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
        result = await termination
        assert result.closed_legs.count(leg.leg_id) == int(termination_first)
        assert result.closed_resources.count(marker.name) == 1
        assert leg.closed and port.closed and port.closes == 1
        assert len(closed) == 1
        # A cancelled rollback waiter is observable, while its owned physical
        # close still completed and was not cancelled with that waiter.
        assert all("CancelledError" in error for error in result.errors)
    finally:
        gate.release.set()
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("successor", ["adopted", "reparented", "replaced"])
async def test_old_rollback_cannot_withdraw_an_adopted_or_successor_participant(successor):
    registry = CallRegistry(allow_dark_sessions=True)
    registry.leg_driver_factory = lambda session, leg: PortDriver(registry, session, leg)
    original = registry.upsert("original", state="ringing")
    leg, port = pending_participant(registry, original)
    try:
        if successor == "adopted":
            registry.add_leg(original.call_id, leg.leg_id, kind=LegKind.SIP, role="callee", state="in_call")
            current, owner = leg, original
        elif successor == "reparented":
            owner = registry.upsert("new-owner", state="ringing")
            current = registry.move_participation(original, owner, leg)
        else:
            assert registry.remove_leg(original.call_id, leg.leg_id) is leg
            current = CallLeg(leg.leg_id, LegKind.SIP)
            stage_participation(original, current)
            owner = original
        before = owner.token, current.driver, current.media, current.phase
        await discard_staged_participation(original, leg)
        await discard_staged_participation(original, leg)
        assert owner.legs[current.leg_id] is current
        assert (owner.token, current.driver, current.media, current.phase) == before
        assert not current.closed and not port.closed
        if successor == "replaced":
            await leg.close("old-test-participant")
    finally:
        await registry.shutdown()
