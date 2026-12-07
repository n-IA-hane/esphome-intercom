"""One topology transaction works with a third, protocol-free participant.

The collaborators below implement only ports and driver I/O. Selection,
publication, admission, rollback and retirement remain production code.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind

from tests.support.module_loader import load_voip_stack_module
from tests.support.reference_driver import (
    BrokenDescriptor, Gate, MemoryRelay, connection_fixture, prepare_connection,
)

sessions = load_voip_stack_module('pbx.call.session')
media = load_voip_stack_module("pbx.bridge.media_leg")


@dataclass
class Application:
    session: object


@pytest.mark.asyncio
async def test_third_driver_joins_through_real_media_and_membership_contract():
    registry, session, _, left, right, factory = connection_fixture()
    previous_control = session.control
    prepared = await prepare_connection(session, left, right)
    assert session.control is previous_control
    previous_control.require_current()
    assert left.answers == right.answers == 0
    assert left.port.attachment is right.port.attachment is None
    prepared.commit(connected_party="recipient")
    assert session.control is not previous_control and session.control.application is None
    session.control.require_current()
    with pytest.raises(RuntimeError):
        previous_control.require_current()
    receipt = prepared.receipt
    assert receipt.current and receipt.source_driver is left and receipt.destination_driver is right
    assert session.relations.bridge_dest_call_id == right.leg_id
    assert not session.answer_committed and left.answers == 0
    await asyncio.gather(prepared.complete(), prepared.complete())
    assert session.answer_committed and left.answers == 1 and right.answers == 0
    assert left.activations == right.activations == 1
    left.port.dispatch(b"audio", None)
    assert prepared.relay.received == [b"audio"]
    assert factory.prepared == [prepared.backend]
    await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", ["source", "destination", "backend"])
async def test_preparation_does_not_recapture_authority_after_network_wait(wait):
    registry, session, _, left, right, factory = connection_fixture()
    gate = Gate()
    if wait == "backend":
        factory.gate = gate
    else:
        (left if wait == "source" else right).acquire_gate = gate
    preparing = asyncio.create_task(prepare_connection(session, left, right))
    await gate.entered.wait()
    session.control.bind_application(Application(session))
    gate.release.set()
    with pytest.raises(RuntimeError):
        await preparing
    assert left.port.attachment is right.port.attachment is None
    assert not session.answer_committed and left.answers == 0
    if wait == "backend":
        assert len(factory.prepared) == 1 and factory.prepared[0].rollbacks == 1
    else:
        assert factory.prepared == []
    await registry.shutdown()


@pytest.mark.asyncio
async def test_outer_publication_failure_restores_old_media_and_invalidates_failed_receipt():
    def capture_view_facts(session):
        # An injected observer may fail during outer publication, independently
        # of HA's descriptor format or any particular transport projection.
        for resource in session.resources:
            if isinstance(resource.value, BrokenDescriptor):
                resource.value.get("video_requested")
        return (), ()

    registry, session, _, left, right, _factory = connection_fixture(
        capture_view_facts=capture_view_facts,
    )
    old = MemoryRelay(left.port, right.port)
    old.media_connection.commit()
    registry.attach_relay(session.call_id, old)
    previous_control = session.control
    prepared = await prepare_connection(session, left, right)
    assert session.control is previous_control
    previous_control.require_current()
    failed_receipt = None
    optional_started = False

    async def optional(*_participants):
        nonlocal optional_started
        optional_started = True

    registry.optional_connection_video = optional
    with pytest.raises(ValueError, match="descriptor snapshot"):
        with registry.state_operation():
            prepared.commit()
            unpublished_video = prepared.relay.video_upgrade.task
            unpublished_acceptance = prepared._video_acceptance
            assert unpublished_video in session.tasks
            failed_control = session.control
            assert failed_control is not previous_control and failed_control.application is None
            with pytest.raises(RuntimeError):
                previous_control.require_current()
            failed_receipt = prepared.receipt
            assert failed_receipt.current and prepared.committed
            session.add_resource("softphone_media:C1", BrokenDescriptor(), lambda _reason: None)
    assert not prepared.committed and prepared.receipt is None and not prepared.backend.committed
    assert prepared.relay.video_upgrade.task is None
    assert prepared._video_acceptance is None
    await asyncio.gather(unpublished_video, return_exceptions=True)
    assert unpublished_video.cancelled() and unpublished_acceptance.cancelled()
    assert not optional_started
    with pytest.raises(RuntimeError, match="not committed"):
        await prepared.complete()
    assert session.control is previous_control
    previous_control.require_current()
    with pytest.raises(RuntimeError):
        failed_control.require_current()
    assert not failed_receipt.current and registry.resource_for(session.call_id, "relay") is old
    assert all(item.current for item in old.media_connection.attachments)
    assert prepared.relay.media_connection.attachments == ()
    assert left.answers == 0 and not session.answer_committed
    left.port.dispatch(b"continuous", None)
    assert old.received == [b"continuous"] and prepared.relay.received == []
    await prepared.rollback()
    await registry.shutdown()


@pytest.mark.asyncio
async def test_completion_requires_commit_and_answers_exactly_once():
    registry, session, _, left, right, _factory = connection_fixture()
    prepared = await prepare_connection(session, left, right)
    with pytest.raises(RuntimeError, match="not committed"):
        await prepared.complete()
    assert left.answers == 0
    prepared.commit()
    await prepared.complete()
    await prepared.complete()
    assert left.answers == 1 and left.activations == right.activations == 1
    await registry.shutdown()


@pytest.mark.asyncio
async def test_cancelling_command_waiter_preserves_accepted_answer_work():
    registry, session, _, left, right, _factory = connection_fixture()
    gate = left.answer_gate = Gate()
    prepared = await prepare_connection(session, left, right)
    prepared.commit()
    command = asyncio.create_task(prepared.complete())
    await gate.entered.wait()
    command.cancel()
    with pytest.raises(asyncio.CancelledError):
        await command
    assert prepared.receipt.current and session.live
    gate.release.set()
    await prepared.complete()
    assert left.answers == 1 and session.answer_committed and prepared.receipt.current
    await registry.shutdown()


@pytest.mark.asyncio
async def test_optional_task_is_captured_before_answer_and_starts_only_after_acceptance():
    registry, session, _, left, right, _factory = connection_fixture()
    previous = MemoryRelay(left.port, right.port)
    previous.media_connection.commit()
    registry.attach_relay(session.call_id, previous)
    answer, retire, video = Gate(), Gate(), Gate()
    left.answer_gate, previous.stop_gate = answer, retire
    prepared = await prepare_connection(session, left, right)
    relay = prepared.relay

    async def optional(owner, source, destination, connection, receipt):
        assert owner is session and source is left and destination is right
        assert connection is relay and receipt is prepared.receipt and receipt.current
        assert session.answer_committed and left.activations == right.activations == 1
        await video.wait()
        return receipt

    registry.optional_connection_video = optional
    prepared.commit()
    captured = relay.video_upgrade.task
    assert captured in session.tasks and not captured.done()
    assert not video.entered.is_set() and not session.answer_committed
    command = asyncio.create_task(prepared.complete())
    try:
        async with asyncio.timeout(1):
            await answer.entered.wait()
            assert relay.video_upgrade.task is captured and not captured.done()
            assert not video.entered.is_set() and not session.answer_committed
            command.cancel()
            with pytest.raises(asyncio.CancelledError):
                await command
            assert not captured.cancelled()
            answer.release.set()
            await retire.entered.wait()
            await video.entered.wait()
            assert session.answer_committed and not captured.done()
            left.port.dispatch(b"audio-before-video", None)
            assert relay.received == [b"audio-before-video"]
            retire.release.set()
            await prepared.complete()
            assert not captured.done() and previous.stops == 1
            video.release.set()
            assert await captured is prepared.receipt
    finally:
        answer.release.set()
        retire.release.set()
        video.release.set()
        await asyncio.gather(command, return_exceptions=True)
        await registry.shutdown()


@pytest.mark.asyncio
async def test_old_teardown_failure_drains_other_resources_and_cannot_end_successor():
    registry, session, other, left, right, _factory = connection_fixture(separate_calls=True)
    old_left = MemoryRelay(left.port, media.MediaPort())
    old_right = MemoryRelay(right.port, media.MediaPort())
    old_left.media_connection.commit()
    old_right.media_connection.commit()
    registry.attach_relay(session.call_id, old_left)
    registry.attach_relay(other.call_id, old_right)
    gate = old_left.stop_gate = Gate()
    old_left.stop_error = OSError("retired resource failed")
    prepared = await prepare_connection(session, left, right)
    prepared.commit(move_participants=lambda _handoff: registry.move_participation(other, session, right.leg))
    finishing = asyncio.create_task(prepared.complete())
    await gate.entered.wait()
    successor = MemoryRelay(left.port, right.port)
    with sessions.SessionHandoff(registry, session):
        successor.media_connection.commit()
        registry.release_resource(session.call_id, f"relay:{session.call_id}", value=prepared.relay)
        registry.attach_relay(session.call_id, successor)
        session.control.bind_application(Application(session))
    gate.release.set()
    await finishing
    assert old_left.stops == old_right.stops == 1
    assert session.live and session.termination_intent is None
    assert registry.resource_for(session.call_id, "relay") is successor
    assert all(item.current for item in successor.media_connection.attachments)
    assert not prepared.receipt.current and successor.stops == 0
    await registry.shutdown()

@pytest.mark.asyncio
@pytest.mark.parametrize(("source", "destination", "forwarded", "label"), [
    (LegKind.SIP, LegKind.SIP, False, "bridge"),
    (LegKind.SIP, LegKind.BROWSER, False, 'browser_phone'),
    (LegKind.BROWSER, LegKind.SIP, False, 'browser_phone'),
    (LegKind.BROWSER, LegKind.BROWSER, False, "local_bridge"),
    (LegKind.SIP, LegKind.SIP, True, "bridge"),
    (LegKind.SIP, LegKind.BROWSER, True, 'browser_phone'),
    (LegKind.BROWSER, LegKind.SIP, True, "bridge"),
    (LegKind.BROWSER, LegKind.BROWSER, True, "local_bridge"),
])
async def test_public_conversation_label_matches_the_members_adopted_and_survives_answer(
    source, destination, forwarded, label,
):
    registry, session, _, left, right, _factory = connection_fixture(
        source_kind=source, destination_kind=destination,
    )
    previous = session.control
    records = []
    registry.subscribe_committed(records.append)
    try:
        prepared = await prepare_connection(session, left, right)
        prepared.commit(route_kind="direct", connected_party="Recipient", forwarded=forwarded)
        receipt = prepared.receipt
        assert receipt.current and session.control is receipt.control and session.control is not previous
        await prepared.complete()
        assert session.answer_committed and (left.answers, right.answers) == (1, 0)
        assert session.owner == label and session.route_kind == "direct"
        committed = [record.snapshot for record in records if record.snapshot.route_kind == "direct"]
        assert committed and all(snapshot.owner == label for snapshot in committed)
        assert receipt.current and receipt.source_driver is left and receipt.destination_driver is right
        left.port.dispatch(b"caller media", None)
        right.port.dispatch(b"callee media", None)
        assert prepared.relay.received == [b"caller media", b"callee media"]
    finally:
        await registry.shutdown()
    assert not session.tasks and not session.cleanup_tasks
