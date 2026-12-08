"""Request deduplication retains results without claiming Call authority."""

import asyncio

import pytest

from custom_components.voip_stack.core.task_runtime import create_deferred_task
from custom_components.voip_stack.ha.runtime.command_receipts import (
    CommandReceiptError,
    CommandReceipts,
    CommandScope,
)


def spawn(coroutine):
    return create_deferred_task(coroutine, name="document-command-test")


SCOPE = CommandScope("user", "document", "account")


@pytest.mark.asyncio
async def test_duplicate_waiters_share_accepted_work_and_cancellation_does_not_cancel_it():
    receipts = CommandReceipts[str]()
    started, complete = asyncio.Event(), asyncio.Event()
    launches = []

    async def work():
        launches.append("accepted")
        started.set()
        await complete.wait()
        return "server-call"

    accepted = receipts.admit(SCOPE, "1:first", "call:A", work, spawn)
    duplicate = receipts.admit(SCOPE, "1:first", "call:A", work, spawn)
    assert duplicate is accepted

    async def wait():
        return await asyncio.shield(accepted)

    waiter = asyncio.create_task(wait())
    await started.wait()
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not accepted.done()
    complete.set()
    assert await duplicate == "server-call"
    assert launches == ["accepted"]
    assert receipts.admit(SCOPE, "1:first", "call:A", work, spawn) is accepted


@pytest.mark.asyncio
async def test_failed_result_is_observed_and_replayed_without_reexecution():
    receipts = CommandReceipts[str]()
    error = RuntimeError("rejected by real command boundary")

    async def work():
        raise error

    accepted = receipts.admit(SCOPE, "1:first", "call:A", work, spawn)
    with pytest.raises(RuntimeError) as first:
        await accepted
    with pytest.raises(RuntimeError) as second:
        await receipts.admit(SCOPE, "1:first", "call:A", work, spawn)
    assert first.value is second.value is error


@pytest.mark.asyncio
async def test_evicted_or_out_of_order_request_is_rejected_never_started_again():
    receipts = CommandReceipts[str](capacity=1)
    launches = []

    async def work():
        launches.append("accepted")
        return "receipt"

    await receipts.admit(SCOPE, "1:first", "call:A", work, spawn)
    await receipts.admit(SCOPE, "3:next", "call:B", work, spawn)
    for request in ("1:first", "2:delayed"):
        with pytest.raises(CommandReceiptError, match="expired"):
            receipts.admit(SCOPE, request, "call:A", work, spawn)
    assert launches == ["accepted", "accepted"]


@pytest.mark.asyncio
async def test_same_sequence_cannot_change_nonce_or_intention():
    receipts = CommandReceipts[str]()

    async def work():
        return "receipt"

    accepted = receipts.admit(SCOPE, "1:first", "call:A", work, spawn)
    for request, intention in (("1:other", "call:A"), ("1:first", "call:B")):
        with pytest.raises(CommandReceiptError, match="another intention"):
            receipts.admit(SCOPE, request, intention, work, spawn)
    await accepted


@pytest.mark.asyncio
async def test_pending_capacity_is_backpressure_and_does_not_cancel_accepted_work():
    receipts = CommandReceipts[str](capacity=1, scope_capacity=1)
    complete = asyncio.Event()

    async def work():
        await complete.wait()
        return "receipt"

    accepted = receipts.admit(SCOPE, "1:first", "call:A", work, spawn)
    with pytest.raises(CommandReceiptError, match="pending"):
        receipts.admit(SCOPE, "2:next", "call:B", work, spawn)
    with pytest.raises(CommandReceiptError, match="history is full"):
        receipts.admit(CommandScope("user", "new-document", "account"),
            "1:new", "call:B", work, spawn)
    assert not accepted.cancelled()
    complete.set()
    assert await accepted == "receipt"
    assert await receipts.admit(SCOPE, "2:next", "call:B", work, spawn) == "receipt"


@pytest.mark.asyncio
async def test_user_document_and_account_are_independent_scopes():
    receipts = CommandReceipts[str]()
    launches = []

    async def work():
        launches.append("accepted")
        return "receipt"

    for scope in (SCOPE, CommandScope("other-user", "document", "account"),
                  CommandScope("user", "other-document", "account"),
                  CommandScope("user", "document", "other-account")):
        await receipts.admit(scope, "1:first", "call:A", work, spawn)
    assert launches == ["accepted"] * 4
