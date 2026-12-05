"""A provisional attachment uses the production topology contract and ports."""

import asyncio

import pytest

from tests.support.module_loader import load_voip_stack_module
from tests.support.reference_driver import Gate, connection_fixture, prepare_connection

early = load_voip_stack_module("pbx.bridge.early_media")


@pytest.mark.asyncio
async def test_provisional_media_does_not_answer_or_choose_the_winner():
    registry, session, _, left, right, _ = connection_fixture()
    operation = session.executor.admit("dial")
    prepared = await early.prepare_early_media(session, left, right, right.port, operation=operation)
    selection = prepared.commit()
    assert early.selected_early_media(session) is selection
    assert not session.answer_committed and left.answers == right.answers == 0
    assert not session.relations.bridge_dest_call_id
    left.port.dispatch(b"early", None)
    assert selection.relay.received == [b"early"]
    assert await early.prepare_early_media(session, left, right, right.port, operation=operation) is None
    await selection.close()
    assert early.selected_early_media(session) is None
    assert registry.resource_for(session.call_id, "relay") is None
    assert left.port.attachment is right.port.attachment is None
    await registry.shutdown()


@pytest.mark.asyncio
async def test_late_early_media_cleanup_keeps_the_final_connection():
    registry, session, _, left, right, _ = connection_fixture()
    operation = session.executor.admit("dial")
    provisional = await early.prepare_early_media(session, left, right, right.port, operation=operation)
    selection = provisional.commit()
    final = await prepare_connection(session, left, right)
    final.commit()
    assert final.relay is selection.relay
    await final.complete()
    operation.finish()
    await selection.close()
    assert final.receipt.current and session.answer_committed and left.answers == 1
    assert registry.resource_for(session.call_id, "relay") is final.relay
    left.port.dispatch(b"final", None)
    assert final.relay.received == [b"final"]
    assert selection.adopted
    await registry.shutdown()


@pytest.mark.asyncio
async def test_revoked_provisional_prepare_cannot_attach_after_the_wait():
    registry, session, _, left, right, factory = connection_fixture()
    operation = session.executor.admit("dial")
    factory.gate = Gate()
    pending = asyncio.create_task(early.prepare_early_media(session, left, right,
        right.port, operation=operation))
    await factory.gate.entered.wait()
    operation.finish()
    factory.gate.release.set()
    with pytest.raises(RuntimeError):
        await pending
    assert left.port.attachment is right.port.attachment is None
    assert not session.answer_committed and early.selected_early_media(session) is None
    assert factory.prepared[0].rollbacks == 1
    await registry.shutdown()
