"""Accepted media uses real Call admission, snapshots and captured retirement.

Only the physical revision boundary is controlled. It owns a reference port's
media generation and drain gates; it makes no Call, winner or hold decisions.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
import pytest_asyncio

from custom_components.voip_stack.pbx.call.media import MediaLeg
from custom_components.voip_stack.pbx.call.media import (
    AcceptedLegMedia, AcceptedMediaFlow, MediaDirection,
)
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase, SessionPhase
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.hold import (
    PreparedHold, adopt_installed_media, commit_hold_updates,
)
from custom_components.voip_stack.pbx.call.operations import OperationRevoked
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from tests.support.reference_driver import PortDriver, ReferencePort


def accepted(*, local=MediaDirection.SEND_RECEIVE, remote=MediaDirection.SEND_RECEIVE):
    return AcceptedLegMedia(AcceptedMediaFlow(local, remote),
        audio_send_format="pcm/16000/1/20", audio_receive_format="pcm/16000/1/20")


class MemoryRevision:
    """One exact physical port revision, with no PBX lifecycle behavior."""

    def __init__(self, port, facts, *, installed=False):
        self.port = port
        self.accepted = facts
        self.generation = port.media_generation
        self.applied = installed
        self.installed = installed
        self.discards = self.retirements = 0
        self.discard_error = self.retire_error = None
        self.discard_entered = asyncio.Event()
        self.discard_release = None
        self.retire_entered = asyncio.Event()
        self.retire_release = None

    @property
    def applied_current(self):
        return (self.applied and not self.port.closed
            and self.port.media_generation == self.generation + (0 if self.installed else 1))

    def validate(self):
        if self.port.closed or self.port.media_generation != self.generation:
            raise OperationRevoked("The memory port revision changed")

    def publish(self):
        self.port.media_generation += 1
        self.applied = True

    def discard(self):
        self.discards += 1
        if self.discard_error is not None:
            raise self.discard_error
        if self.discard_release is not None:
            async def close():
                self.discard_entered.set()
                await self.discard_release.wait()
            return close()
        return None

    async def retire(self):
        self.retirements += 1
        self.retire_entered.set()
        if self.retire_release is not None:
            await self.retire_release.wait()
        if self.retire_error is not None:
            raise self.retire_error


def participant(registry, session, leg_id):
    leg = registry.add_leg(session.call_id, leg_id, kind=LegKind.SIP, role="caller", state="in_call")
    driver = leg.bind_driver(PortDriver(registry, session, leg))
    registry.attach_leg_media(session.call_id, leg_id, "audio", driver.port)
    return driver


@pytest_asyncio.fixture
async def call():
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("hold-call", state="in_call", owner="bridge")
    driver = participant(registry, session, "hold-leg")
    records = []
    registry.subscribe_committed(records.append)
    try:
        yield registry, session, driver, records
    finally:
        await registry.shutdown()


def prepare(driver, facts):
    revision = MemoryRevision(driver.port, facts)
    operation = PreparedHold(driver, lambda: revision)
    operation.apply(revision.publish)
    operation.finish()
    return operation, revision


@pytest.mark.asyncio
async def test_hold_resume_is_per_leg_and_preserves_call_ports_and_media(call):
    registry, session, driver, records = call
    other = participant(registry, session, "other-leg")
    records.clear()
    owner, control, generation = driver.leg.media, session.control, session.generation
    received = []
    attachment = driver.port.prepare_consumer(object(),
        lambda value, _address: received.append(value)).commit()
    initial = adopt_installed_media(driver, MemoryRevision(driver.port, accepted(), installed=True))
    assert initial.current and len(records) == 1
    held, revision = prepare(driver, accepted(remote=MediaDirection.SEND))
    assert driver.leg.accepted_media is initial.accepted
    receipt, = commit_hold_updates((held,))
    assert receipt.current and receipt.previous is initial
    assert not initial.current and receipt.accepted.remotely_held
    assert not receipt.accepted.locally_held
    assert other.leg.accepted_media is None
    assert session.phase is SessionPhase.ESTABLISHED and driver.leg.phase is LegPhase.ANSWERED
    assert session.control is control and session.generation == generation
    assert driver.leg.media is owner and owner.audio is driver.port
    assert attachment.current and len(records) == 2
    assert next(leg for leg in records[-1].snapshot.legs
        if leg.leg_id == driver.leg_id).accepted_media is receipt.accepted
    driver.port.dispatch(b"unchanged physical owner", None)
    assert received == [b"unchanged physical owner"]
    publications = []
    assert commit_hold_updates((held,), publish=lambda: publications.append(True)) == (receipt,)
    assert not publications and len(records) == 2
    resumed, resumed_revision = prepare(driver, accepted())
    resumed_receipt, = commit_hold_updates((resumed,))
    assert resumed_receipt.current and not receipt.current
    assert not resumed_receipt.accepted.remotely_held and len(records) == 3
    await asyncio.gather(held.retire(), held.retire(), resumed.retire())
    assert revision.retirements == resumed_revision.retirements == 1
    assert attachment.current and not driver.port.closed


@pytest.mark.asyncio
async def test_initial_adoption_renews_equal_facts_after_control_change_without_event(call):
    _registry, session, driver, records = call
    first = adopt_installed_media(driver, MemoryRevision(driver.port, accepted(), installed=True))
    repeated = adopt_installed_media(driver, MemoryRevision(driver.port, accepted(), installed=True))
    assert repeated is first and len(records) == 1
    session.install_conversation_control("bridge")
    assert not first.current and first.revision.applied_current
    before = len(records)
    next_receipt = adopt_installed_media(driver,
        MemoryRevision(driver.port, accepted(), installed=True))
    assert next_receipt is not first and next_receipt.current
    assert next_receipt.previous is first and next_receipt.control is session.control
    assert len(records) == before


@pytest.mark.asyncio
async def test_equal_facts_after_real_reparent_capture_the_new_session(call):
    registry, session, driver, records = call
    first = adopt_installed_media(driver, MemoryRevision(driver.port, accepted(), installed=True))
    target = registry.upsert("retained-call", state="in_call", owner="bridge")
    owner = driver.leg.media
    registry.move_participation(session, target, driver.leg)
    assert driver.current() and not first.current and first.revision.applied_current
    before = len(records)
    moved = adopt_installed_media(driver, MemoryRevision(driver.port, accepted(), installed=True))
    assert moved is not first and moved.current and moved.session is target
    assert moved.control is target.control and driver.leg.media is owner
    assert len(records) == before


@pytest.mark.asyncio
async def test_equal_facts_cannot_reuse_receipt_of_replaced_media_owner(call):
    registry, session, driver, records = call
    first = adopt_installed_media(driver, MemoryRevision(driver.port, accepted(), installed=True))
    old_media, old_port = driver.leg.media, driver.port
    new_media = MediaLeg(old_media.identity)
    new_port = ReferencePort()
    new_media.attach_stream("audio", new_port)
    # Deliberately inject replacement at the declared physical resource boundary:
    # an open predecessor and equal facts must never make its receipt current.
    with SessionHandoff(registry, session):
        driver.leg.media = new_media
        driver.port = new_port
        registry.media_legs[new_media.identity] = new_media
    try:
        assert first.revision.applied_current and not first.current
        before = len(records)
        next_receipt = adopt_installed_media(driver,
            MemoryRevision(new_port, accepted(), installed=True))
        assert next_receipt.current and next_receipt is not first
        assert not first.resources.current and next_receipt.resources.current
        assert len(records) == before and not old_port.closed
    finally:
        await old_media.close()


@pytest.mark.asyncio
async def test_failed_publication_restores_facts_and_receipt_not_accepted_physical_revision(call):
    registry, session, driver, records = call
    first = adopt_installed_media(driver, MemoryRevision(driver.port, accepted(), installed=True))
    baseline = session.committed_state
    operation, revision = prepare(driver, accepted(remote=MediaDirection.INACTIVE))
    before = len(records)

    def reject():
        raise ValueError("required publication failed")

    with pytest.raises(ValueError, match="required publication"):
        commit_hold_updates((operation,), publish=reject)
    assert driver.leg.accepted_media_receipt is first
    assert driver.leg.accepted_media is first.accepted
    assert session.committed_state is baseline and len(records) == before
    assert operation.receipt is None and operation.operation.current
    assert revision.applied_current and not first.current
    await operation.discard()
    assert revision.discards == 1 and not operation.operation.current
    await asyncio.gather(*tuple(session.cleanup_tasks))
    assert not driver.port.closed and not session.cleanup_tasks


@pytest.mark.asyncio
async def test_outer_flush_failure_rolls_back_both_legs_and_no_retirement(call):
    registry, session, driver, records = call
    other = participant(registry, session, "other-leg")
    records.clear()
    left, first = prepare(driver, accepted(remote=MediaDirection.SEND))
    right, second = prepare(other, accepted(local=MediaDirection.INACTIVE))
    snapshot = session.committed_state
    with pytest.raises(RuntimeError, match="outer"):
        with SessionHandoff(registry, session):
            receipts = commit_hold_updates((left, right))
            assert all(receipt.current for receipt in receipts)
            raise RuntimeError("outer publication failed")
    assert not records and session.committed_state is snapshot
    assert driver.leg.accepted_media is other.leg.accepted_media is None
    assert left.receipt is right.receipt is None
    assert first.retirements == second.retirements == 0
    await asyncio.gather(left.discard(), right.discard())


@pytest.mark.asyncio
async def test_two_preparations_cannot_commit_over_the_same_previous_revision(call):
    _registry, _session, driver, records = call
    first = MemoryRevision(driver.port, accepted(remote=MediaDirection.SEND))
    second = MemoryRevision(driver.port, accepted(remote=MediaDirection.INACTIVE))
    winner = PreparedHold(driver, lambda: first)
    loser = PreparedHold(driver, lambda: second)
    winner.apply(first.publish)
    winner.finish()
    receipt, = commit_hold_updates((winner,))
    with pytest.raises(OperationRevoked):
        loser.apply(second.publish)
    await loser.discard()
    assert receipt.current and not second.applied and second.discards == 1
    assert len(records) == 1


@pytest.mark.asyncio
async def test_revoked_control_before_apply_preserves_port_and_committed_facts(call):
    _registry, session, driver, records = call
    revision = MemoryRevision(driver.port, accepted(remote=MediaDirection.SEND))
    operation = PreparedHold(driver, lambda: revision)
    session.install_conversation_control("bridge")
    with pytest.raises(OperationRevoked):
        operation.apply(revision.publish)
    await operation.discard()
    assert driver.port.media_generation == 0 and not revision.applied
    assert driver.leg.accepted_media is None and not records


@pytest.mark.asyncio
async def test_reentrant_successor_does_not_redirect_predecessor_drain(call):
    registry, session, driver, records = call
    older, first = prepare(driver, accepted(remote=MediaDirection.SEND))
    first.retire_release = asyncio.Event()
    successor = []

    def replace_in_observer(record):
        if successor:
            return
        newer, second = prepare(driver, accepted())
        successor.append((newer, second))
        commit_hold_updates((newer,))

    unsubscribe = registry.subscribe_committed(replace_in_observer)
    try:
        old_receipt, = commit_hold_updates((older,))
        newer, second = successor[0]
        assert not old_receipt.current and newer.receipt.current
        assert len(records) == 2 and records[0].sequence < records[1].sequence
        await first.retire_entered.wait()
        await newer.retire()
        assert second.retirements == 1 and not driver.port.closed
        first.retire_release.set()
        await older.retire()
        assert first.retirements == 1 and newer.receipt.current
    finally:
        unsubscribe()
        first.retire_release.set()


@pytest.mark.asyncio
async def test_cancelled_retirement_waiter_cannot_cancel_accepted_drain(call):
    _registry, session, driver, _records = call
    operation, revision = prepare(driver, accepted(remote=MediaDirection.SEND))
    revision.retire_release = asyncio.Event()
    receipt, = commit_hold_updates((operation,))
    waiter = asyncio.create_task(operation.retire())
    try:
        await revision.retire_entered.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert receipt.current and len(session.cleanup_tasks) == 1
        assert revision.retirements == 1
        revision.retire_release.set()
        await operation.retire()
        assert receipt.current and revision.retirements == 1
    finally:
        revision.retire_release.set()


@pytest.mark.asyncio
async def test_discard_is_exact_and_cancelled_waiter_shares_the_drain(call):
    _registry, session, driver, _records = call
    revision = MemoryRevision(driver.port, accepted())
    revision.discard_release = asyncio.Event()
    operation = PreparedHold(driver, lambda: revision)
    waiter = asyncio.create_task(operation.discard())
    try:
        await revision.discard_entered.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not operation.operation.current and len(session.cleanup_tasks) == 1
        assert revision.discards == 1
        revision.discard_release.set()
        await operation.discard()
        assert revision.discards == 1 and driver.port.media_generation == 0
    finally:
        revision.discard_release.set()


@pytest.mark.asyncio
async def test_synchronous_cleanup_error_is_retained_for_every_waiter(call):
    _registry, _session, driver, _records = call
    revision = MemoryRevision(driver.port, accepted())
    operation = PreparedHold(driver, lambda: revision)
    revision.discard_error = OSError("captured discard failed")
    for _ in range(2):
        with pytest.raises(OSError, match="captured discard failed") as failure:
            await operation.discard()
        assert failure.value is revision.discard_error
    assert revision.discards == 1 and not operation.operation.current


@pytest.mark.asyncio
async def test_retirement_failure_is_observable_without_revoking_a_successor(call):
    _registry, _session, driver, _records = call
    operation, revision = prepare(driver, accepted(remote=MediaDirection.SEND))
    revision.retire_error = OSError("captured retirement failed")
    commit_hold_updates((operation,))
    successor, _ = prepare(driver, accepted())
    next_receipt, = commit_hold_updates((successor,))
    for _ in range(2):
        with pytest.raises(OSError, match="captured retirement failed") as failure:
            await operation.retire()
        assert failure.value is revision.retire_error
        assert next_receipt.current and not driver.port.closed
    assert revision.retirements == 1


@pytest.mark.asyncio
async def test_async_publication_is_rejected_without_a_success_record(call):
    _registry, _session, driver, records = call
    operation, _revision = prepare(driver, accepted())

    async def invalid():
        raise AssertionError("This coroutine must never execute")

    with pytest.raises(TypeError, match="synchronous"):
        commit_hold_updates((operation,), publish=invalid)
    assert not records and driver.leg.accepted_media is None
    assert operation.receipt is None
    await operation.discard()


def test_directions_are_closed_facts_and_intent_is_not_inferred():
    with pytest.raises(TypeError, match="MediaDirection"):
        AcceptedMediaFlow("sendonly", MediaDirection.RECEIVE)
    remote = accepted(remote=MediaDirection.SEND)
    assert remote.remotely_held and remote.local_hold_requested is None
    local = replace(remote, audio=AcceptedMediaFlow(MediaDirection.SEND, MediaDirection.RECEIVE),
        local_hold_requested=True)
    assert local.locally_held and not local.remotely_held
    assert local.local_hold_requested is True
