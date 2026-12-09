"""One ordered record follows the outer transaction, including reentrancy."""

import asyncio

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.core import transactions
from custom_components.voip_stack.pbx.call import activity, session as sessions
from custom_components.voip_stack.pbx.runtime import registry as runtime


def fixture():
    registry = runtime.CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("journal", state="ringing")
    records, snapshots = [], []
    registry.subscribe_committed(records.append)
    registry.subscribe_state(snapshots.append)
    return registry, session, records, snapshots


def test_outer_journal_failure_exposes_no_record_snapshot_or_success():
    registry, session, records, snapshots = fixture()
    previous = session.committed_state
    successful = []
    with pytest.raises(RuntimeError, match="outer"):
        with transactions.MutationJournal():
            with sessions.SessionHandoff(registry, session):
                session.record_activity(activity.CallActivityKind.PARKED, slot="701")
                registry.transition(session.call_id, state="in_call")
                transactions.after_commit(lambda: successful.append(True))
            assert session.committed_state is not previous
            assert not records and not snapshots and not successful
            raise RuntimeError("outer publication rejected")
    assert session.committed_state is previous
    assert session.state == "ringing" and not session.call_activities
    assert not records and not snapshots and not successful
    # A subsequent commit must not flush a rolled-back success or occurrence.
    registry.transition(session.call_id, state="in_call")
    assert len(records) == len(snapshots) == 1
    assert records[0].snapshot is snapshots[0]
    assert records[0].activities == () and not session.call_activities
    assert not successful


def test_reentrant_observer_cannot_reorder_other_consumers():
    registry, session, records, snapshots = fixture()
    later = []

    def observe(record):
        if record.snapshot.state == "in_call":
            registry.transition(session.call_id, state="held")

    registry.subscribe_committed(observe)
    registry.subscribe_committed(later.append)
    registry.transition(session.call_id, state="in_call")
    assert [record.snapshot.state for record in records] == ["in_call", "held"]
    assert [record.sequence for record in later] == [record.sequence for record in records]
    assert [snapshot.state for snapshot in snapshots] == ["in_call", "held"]
    registry.upsert("following-call", state="ringing")
    assert [record.call_id for record in records] == ["journal", "journal", "following-call"]
    assert [record.sequence for record in later] == [record.sequence for record in records]
    assert [snapshot.call_id for snapshot in snapshots] == ["journal", "journal", "following-call"]
    assert records[-1].activities == ()


def test_record_precedes_accepted_callback_that_commits_the_next_state():
    registry, session, records, snapshots = fixture()
    with registry.state_operation():
        registry.transition(session.call_id, state="in_call")
        transactions.after_commit(lambda: registry.transition(session.call_id, state="held"))
    assert [record.snapshot.state for record in records] == ["in_call", "held"]
    assert [snapshot.state for snapshot in snapshots] == ["in_call", "held"]


def test_failed_observer_cannot_recall_commit_or_skip_another_consumer():
    registry, session, records, _ = fixture()
    def broken(_record):
        raise ValueError("observer failed")
    registry.subscribe_committed(broken)
    later = []
    registry.subscribe_committed(later.append)
    with registry.state_operation():
        session.record_activity(activity.CallActivityKind.PARKED, slot="701")
        session.record_activity(activity.CallActivityKind.PICKED_UP, slot="701")
    assert len(records) == len(later) == 1
    assert [item.kind for item in later[0].activities] == [
        activity.CallActivityKind.PARKED, activity.CallActivityKind.PICKED_UP]
    registry.transition(session.call_id, state="in_call")
    assert len(records) == len(later) == 2 and later[1].activities == ()
    assert session.committed_state.state == "in_call"


@pytest.mark.asyncio
async def test_terminal_record_keeps_cause_generation_and_releases_delivery_cursor():
    registry, session, records, _ = fixture()
    intent = sessions.TerminationIntent(sessions.TerminalReason.LOCAL_HANGUP)
    revision = session.revision
    await session.start_termination(intent)
    assert len(records) == 1
    terminal = records[0]
    assert (terminal.call_id, terminal.generation) == (session.call_id, session.generation)
    assert terminal.cause is intent.reason
    assert terminal.snapshot.phase is sessions.SessionPhase.TERMINATED
    assert terminal.snapshot.revision == session.revision == revision + 1
    # A fresh subscriber receives no replay, including after the public ID is
    # reused by another generation. An old cursor cannot deliver into it.
    later = []
    registry.subscribe_committed(later.append)
    assert not later
    successor = registry.upsert(session.call_id, state="ringing")
    assert successor is not session and successor.generation != session.generation
    assert len(records) == 2 and len(later) == 1
    assert later[0] is records[-1]
    assert later[0].generation == successor.generation
    assert later[0].cause is None and later[0].activities == ()
    assert successor.call_activities == ()


@pytest.mark.asyncio
async def test_task_admitted_in_handoff_delivers_its_terminal_record_without_another_call():
    """The ended Call's rollback guard cannot suppress an immutable occurrence."""
    registry, session, records, snapshots = fixture()
    intent = sessions.TerminationIntent(sessions.TerminalReason.TIMEOUT)
    later = []
    registry.subscribe_committed(later.append)

    async def complete():
        return await session.terminate(intent)

    with sessions.SessionHandoff(registry, session):
        worker = session.create_task(complete(), name="admitted-completion")
    result = await asyncio.wait_for(asyncio.shield(worker), 1)

    assert result.reason is intent.reason
    assert session.terminated.is_set()
    assert registry.get_session(session.call_id) is None
    assert len(records) == len(later) == len(snapshots) == 1
    assert records[0] is later[0]
    assert records[0].snapshot is snapshots[0]
    assert records[0].snapshot.phase is sessions.SessionPhase.TERMINATED
    assert records[0].snapshot.termination_intent is intent
    assert records[0].call_id == session.call_id
    assert records[0].generation == session.generation


def test_snapshot_retention_is_bounded_without_dropping_committed_occurrences():
    registry, session, records, _ = fixture()
    with registry.state_operation():
        for index in range(200):
            session.record_activity(activity.CallActivityKind.PARKED, slot=str(index))
    assert len(records) == 1 and len(records[0].activities) == 200
    assert len(session.call_activities) == len(session.committed_state.activities) == 64
    assert session.committed_state.new_activities == ()
    assert session.call_activities[-1].sequence == 200
    session.record_activity(activity.CallActivityKind.PICKED_UP, slot="199")
    assert len(records) == 2 and records[-1].activities[0].sequence == 201
    assert len(session.call_activities) == 64
    assert [item.sequence for item in records[0].activities] == list(range(1, 201))
    assert [item.sequence for item in records[1].activities] == [201]
    registry.transition(session.call_id, state="in_call")
    assert len(records) == 3 and records[-1].activities == ()
    assert len(session.call_activities) == 64


def test_offered_peer_is_committed_without_replacing_current_membership_and_rolls_back():
    registry, session, records, _ = fixture()
    with registry.state_operation():
        for endpoint in ("operator", "retained", "candidate"):
            registry.observe_leg(session.call_id, endpoint, kind=LegKind.SIP, role="callee",
                endpoint_id=endpoint, state="ringing" if endpoint == "candidate" else "in_call")
        session.update_participants(source_endpoint_id="operator", dest_endpoint_id="retained")
        registry.observe_leg(session.call_id, "candidate", kind=LegKind.SIP, role="callee", state="ringing",
            offer_peer_leg_id="retained")
    previous = session.committed_state
    assert next(leg for leg in previous.legs if leg.leg_id == "candidate").offer_peer_leg_id == "retained"
    assert dict(previous.topology)["source_endpoint_id"] == "operator"
    records.clear()
    with pytest.raises(RuntimeError, match="publication"):
        with sessions.SessionHandoff(registry, session):
            registry.observe_leg(session.call_id, "candidate", kind=LegKind.SIP, role="callee", state="ringing",
                offer_peer_leg_id="operator")
            raise RuntimeError("publication rejected")
    assert session.legs["candidate"].offer_peer_leg_id == "retained"
    assert session.committed_state is previous and not records
    with pytest.raises(ValueError, match="admitted peer"):
        registry.observe_leg(session.call_id, "unpublished", kind=LegKind.SIP, role="callee", state="ringing",
            offer_peer_leg_id="missing")
    assert "unpublished" not in session.legs and not records


@pytest.mark.asyncio
async def test_pbx_trace_publishes_only_committed_progress_and_operations(caplog):
    import logging

    from custom_components.voip_stack.ha.diagnostics.pbx_trace import CallStateTrace

    calls = runtime.CallRegistry(allow_dark_sessions=True)
    received = []
    trace = CallStateTrace(calls, publish=lambda record, message, accounts:
        received.append((record.call_id, record.generation, message, accounts)))
    with caplog.at_level(logging.INFO):
        session = calls.upsert("trace", state="ringing", caller="sip:alice@example.test", callee="Door")
        with pytest.raises(RuntimeError, match="rollback"):
            with calls.state_operation():
                session.record_activity(activity.CallActivityKind.FORWARDING, destination="Rejected")
                raise RuntimeError("rollback")
        with calls.state_operation():
            session.record_activity(activity.CallActivityKind.FORWARDING, destination="IVR")
            session.record_activity(activity.CallActivityKind.PARKED, slot="701")
        calls.transition(session.call_id, state="in_call")
        calls.transition(session.call_id, state="held")
        calls.transition(session.call_id, state="in_call")
        await session.start_termination(sessions.TerminationIntent(sessions.TerminalReason.LOCAL_HANGUP))
    assert [row[2] for row in received] == [
        "Call from alice to Door: ringing",
        "alice to Door: Forwarding call to IVR",
        "alice to Door: Call parked in slot 701",
        "Call from alice to Door: answered",
        "Call from alice to Door: on hold",
        "Call from alice to Door: resumed",
    ]
    assert [record.getMessage() for record in caplog.records
            if record.name.endswith(".pbx_trace")] == [
        f"PBX | {row[2]} [call_id=trace]" for row in received
    ]
    assert not trace.states
    trace.close()
