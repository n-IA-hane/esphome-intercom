"""A selected offer belongs to Dial while its command waiter is cancelled."""

from __future__ import annotations

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

import asyncio
from dataclasses import dataclass

import pytest

from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
from custom_components.voip_stack.pbx.dial.dial_fork import DialCandidate, DialDisposition, DialOutcome
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.dial.pickup_fork import run_pickup_fork
from tests.support.reference_driver import Gate, connection_fixture, prepare_connection


@dataclass(frozen=True)
class OfferedPort:
    """The reference transport's identity, without arbitration or Call policy."""

    candidate_id: str
    endpoint_id: str


@pytest.mark.asyncio
@pytest.mark.parametrize("resolution", ["commit", "publication_error", "hangup"])
async def test_selected_offer_outlives_cancelled_waiter_until_owner_settles(monkeypatch, resolution):
    registry, session, _, source, picker, factory = connection_fixture()
    dial = DialAttempt(session, offers=DocumentOffers(current=lambda _: False))
    payload = OfferedPort("reference-picker", picker.leg.endpoint_id)
    selected, close_started = Gate(), asyncio.Event()
    closes, receipts = [], []

    async def answer():
        return DialOutcome(DialDisposition.ANSWERED)

    async def close(mode):
        closes.append(mode)
        close_started.set()
        await picker.leg.close(mode.value)

    candidate = DialCandidate(payload.candidate_id, answer, close,
                              endpoint_id=payload.endpoint_id)

    async def adopt(value):
        assert value is payload
        await selected.wait()
        prepared = await prepare_connection(session, source, picker)
        if resolution == "publication_error":
            def reject_publication(_session):
                raise ValueError("controlled publication failure")
            registry.capture_view_facts = reject_publication
        try:
            with session.mutation_transaction():
                prepared.commit()
                receipt = dial.adopt(value, picker.leg)
            receipts.append((prepared.receipt, receipt))
        except BaseException:
            await prepared.rollback()
            raise
        finally:
            registry.capture_view_facts = None
        await prepared.retire_previous()

    waiter = None
    original_confirm = dial.confirm

    async def confirm_and_cancel_waiter():
        accepted = await original_confirm()
        assert accepted
        assert waiter is not None
        waiter.cancel()
        # Give the cancelled command its turn before the arbiter can enter the
        # gated topology operation. The gate controls completion, not a timer.
        await asyncio.sleep(0)
        return accepted

    monkeypatch.setattr(dial, "confirm", confirm_and_cancel_waiter)
    owner = session.create_task(run_pickup_fork(
        session, [], {}, invite=None,
        commit_winner=lambda *_: True, adopt_winner=adopt,
    ), name="reference-dial-owner")
    waiter = asyncio.create_task(dial.offer(candidate, payload))
    termination = None
    try:
        await asyncio.wait_for(selected.entered.wait(), 1)
        # The command has been cancelled, but the selected physical participant
        # must remain available to its admitted topology owner.
        assert not close_started.is_set()
        assert not picker.leg.closed and not picker.port.closed
        waiter.cancel()
        if resolution == "hangup":
            termination = session.start_termination(TerminationIntent(TerminalReason.CANCELLED))
        selected.release.set()
        outcome = None
        if resolution != "publication_error":
            outcome = await asyncio.wait_for(asyncio.gather(owner, return_exceptions=True), 1)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(waiter, 1)
        if resolution == "commit":
            result, _ = outcome[0]
            assert result.outcome.answered and len(receipts) == 1
            connection, adoption = receipts[0]
            assert connection.current and adoption.current
            assert adoption.leg is picker.leg and adoption.payload is payload
            assert not closes and not picker.port.closed
            assert source.port.attachment.current and picker.port.attachment.current
        else:
            assert not receipts and not dial.adoptions
            assert len(closes) == 1 and picker.port.closed and picker.port.closes == 1
            if resolution == "publication_error":
                assert session.live and not owner.done()
                assert not source.port.closed
                assert registry.resource_for(session.call_id, "relay") is None
                assert len(factory.prepared) == 1 and not factory.prepared[0].committed
        if termination is not None:
            await asyncio.wait_for(termination, 1)
    finally:
        selected.release.set()
        owner.cancel()
        waiter.cancel()
        await asyncio.gather(owner, waiter, return_exceptions=True)
        await registry.shutdown()
    assert picker.port.closes == 1 and source.port.closes == 1
    assert not session.tasks and not session.cleanup_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("cleanup_error", [False, True])
async def test_offer_cancelled_before_selection_retires_only_unadopted_participant(cleanup_error):
    registry, session, _, source, picker, _ = connection_fixture()
    dial = DialAttempt(session, offers=DocumentOffers(current=lambda _: False))
    payload = OfferedPort("unselected-picker", picker.leg.endpoint_id)
    answering = Gate()
    closes = []

    async def answer():
        await answering.wait()
        return DialOutcome(DialDisposition.ANSWERED)

    async def close(mode):
        closes.append(mode)
        await picker.leg.close(mode.value)
        if cleanup_error:
            raise RuntimeError("reference participant cleanup failed")

    candidate = DialCandidate(payload.candidate_id, answer, close,
                              endpoint_id=payload.endpoint_id)
    waiter = asyncio.create_task(dial.offer(candidate, payload))
    try:
        await asyncio.wait_for(answering.entered.wait(), 1)
        waiter.cancel()
        expected = RuntimeError if cleanup_error else asyncio.CancelledError
        with pytest.raises(expected):
            await asyncio.wait_for(waiter, 1)
        assert len(closes) == 1 and picker.port.closed and picker.port.closes == 1
        assert not source.port.closed and not dial.adoptions
        assert session.task_failure_count == int(cleanup_error)
        if cleanup_error:
            assert session.task_failures[0].detail == "reference participant cleanup failed"
    finally:
        answering.release.set()
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        await registry.shutdown()
    assert picker.port.closes == 1 and source.port.closes == 1
    assert not session.tasks and not session.cleanup_tasks
