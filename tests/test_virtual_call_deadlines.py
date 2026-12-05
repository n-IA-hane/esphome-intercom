"""Bounded race schedules use production Dial, Call and connection ownership."""

import asyncio
import itertools

import pytest

from tests.support.module_loader import load_voip_stack_module
from tests.support.reference_driver import Gate, connection_fixture, prepare_connection
from tests.support.virtual_clock import VirtualClock

fork = load_voip_stack_module("pbx.dial.dial_fork")
deadlines = load_voip_stack_module("pbx.operations.deadline")
sessions = load_voip_stack_module("pbx.call.session")


async def drain_until(predicate, *, turns=80):
    for _ in range(turns):
        if predicate():
            return
        await asyncio.sleep(0)
    raise AssertionError(f"Condition did not settle within {turns} event-loop turns")


@pytest.mark.asyncio
@pytest.mark.parametrize("order", list(itertools.permutations(("ready", "cancel", "timeout"))))
@pytest.mark.parametrize("same_turn", (False, True), ids=("settled-events", "one-turn"))
async def test_ready_cancel_and_deadline_have_one_adoption_and_no_late_authority(order, same_turn):
    registry, session, _, source, destination, factory = connection_fixture()
    clock = registry.clock = VirtualClock()
    gate = Gate()
    committed = []
    closed = []
    records = []
    registry.subscribe_committed(records.append)

    async def dial():
        return fork.DialOutcome(fork.DialDisposition.ANSWERED)

    async def confirm():
        await gate.wait()
        return True

    async def adopt():
        prepared = await prepare_connection(session, source, destination)
        prepared.commit(connected_party="recipient")
        await prepared.complete()
        committed.append(prepared.receipt)
        return True

    async def close(mode):
        closed.append(mode)
        await destination.port.close()

    candidate = fork.DialCandidate("prepared", dial, close, confirm=confirm, adopt=adopt)
    controller = fork.DialForkController(session, (candidate,), overall_timeout=10)
    running = asyncio.create_task(controller.run(lambda *_: True))
    await gate.entered.wait()
    terminating = None
    try:
        for event in order:
            if event == "ready":
                gate.release.set()
            elif event == "timeout":
                clock.advance(10)
            else:
                terminating = session.start_termination(
                    sessions.TerminationIntent(sessions.TerminalReason.LOCAL_HANGUP))
            if not same_turn:
                await drain_until(running.done)
        await drain_until(running.done)
        result = await running
        won = not same_turn and order[0] == "ready"
        assert bool(result.winner) is won
        assert len(committed) == source.answers == (1 if won else 0)
        assert all(not receipt.current for receipt in committed)
        if terminating is not None:
            await terminating
        assert not session.live and not session.tasks and not session.cleanup_tasks
        assert source.port.closes == destination.port.closes == 1
        assert not clock.pending
        assert not source.port.attachment and not destination.port.attachment
        assert [item.sequence for item in records] == sorted({item.sequence for item in records})
    finally:
        gate.release.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await registry.shutdown()


@pytest.mark.asyncio
async def test_virtual_sequential_deadline_closes_only_expired_offer_before_next_answer():
    registry, session, _, source, destination, _ = connection_fixture()
    clock = registry.clock = VirtualClock()
    first_entered = asyncio.Event()
    closed = []

    async def first():
        first_entered.set()
        await asyncio.Event().wait()

    async def second():
        return fork.DialOutcome(fork.DialDisposition.ANSWERED)

    async def close_first(_mode):
        closed.append("first")

    async def close_second(_mode):
        closed.append("second")

    first_candidate = fork.DialCandidate("first", first, close_first, order=0)
    second_candidate = fork.DialCandidate("second", second, close_second, order=1)
    runner = asyncio.create_task(fork.DialForkController(session,
        (first_candidate, second_candidate), strategy=fork.ForkStrategy.SEQUENTIAL,
        step_timeout=3, overall_timeout=10).run(lambda *_: True))
    await first_entered.wait()
    clock.advance(3)
    await drain_until(runner.done)
    result = await runner
    assert result.winner is second_candidate
    assert closed and set(closed) == {"first"}
    assert not clock.pending
    await registry.shutdown()
    assert source.port.closes == destination.port.closes == 1


@pytest.mark.asyncio
async def test_owned_virtual_deadline_cannot_fire_after_replacement_or_close_successor():
    registry, session, _, source, destination, _ = connection_fixture()
    clock = registry.clock = VirtualClock()
    fired = []
    old = deadlines.CallDeadline(registry, session, f"deadline:{session.call_id}", lambda: fired.append("old"))
    old.arm(clock, 5)
    old.cancel()
    replacement = deadlines.CallDeadline(registry, session, f"deadline:{session.call_id}", lambda: fired.append("new"))
    replacement.arm(clock, 10)
    old._expired()
    assert registry.resource_for(session.call_id, "deadline") is replacement
    clock.advance(5)
    assert fired == [] and not replacement.closed
    clock.advance(5)
    assert fired == ["new"] and replacement.closed
    assert registry.resource_for(session.call_id, "deadline") is None and not clock.pending
    await registry.shutdown()
    assert source.port.closes == destination.port.closes == 1
