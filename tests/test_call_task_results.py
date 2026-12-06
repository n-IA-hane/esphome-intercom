"""Owned task results survive waiter cancellation and Call reparenting."""

import asyncio
import gc
import inspect

import pytest

from tests.support.module_loader import load_voip_stack_module


registry_module = load_voip_stack_module("pbx.runtime.registry")
cleanup = load_voip_stack_module("core.task_cleanup")
results = load_voip_stack_module("pbx.call.task_results")

pytestmark = pytest.mark.unit


def owned_call(identity="call"):
    registry = registry_module.CallRegistry(allow_dark_sessions=True)
    return registry, registry.upsert(identity, state="in_call")


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", ["duplicate", "terminated"])
@pytest.mark.parametrize("eager", [False, True])
async def test_rejected_task_is_never_scheduled_and_its_coroutine_is_closed(rejection, eager):
    registry, session = owned_call()
    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    incumbent = None
    entered = []

    async def rejected():
        entered.append(True)
        raise AssertionError("Rejected work must never acquire execution")

    if rejection == "duplicate":
        incumbent = session.create_task(asyncio.Event().wait(), name="document-answer")
    else:
        await registry.shutdown()
    coroutine = rejected()
    existing = asyncio.all_tasks()
    try:
        if eager:
            loop.set_task_factory(asyncio.eager_task_factory)
        with pytest.raises(ValueError if rejection == "duplicate" else RuntimeError):
            session.create_task(coroutine, name=" document-answer ")
        assert inspect.getcoroutinestate(coroutine) == inspect.CORO_CLOSED
        assert asyncio.all_tasks() == existing
        assert not entered
        if incumbent is not None:
            assert session.named_tasks["document-answer"] is incumbent
            assert session.tasks == {incumbent}
            assert not incumbent.cancelled()
    finally:
        loop.set_task_factory(previous_factory)
        # Also drain a failed implementation's escaped task, so this regression
        # reports its admission failure rather than an unrelated loop warning.
        escaped = asyncio.all_tasks() - existing
        for task in escaped:
            task.cancel()
        await asyncio.gather(*escaped, return_exceptions=True)
        coroutine.close()
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_at_completion", [False, True])
async def test_cancelled_waiter_never_cancels_owned_work_or_loses_its_failure(cancel_at_completion):
    registry, session = owned_call()
    loop = asyncio.get_running_loop()
    unhandled = []
    previous_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, context: unhandled.append(context))
    release = asyncio.Event()
    started = asyncio.Event()

    async def work():
        started.set()
        await release.wait()
        raise ValueError("accepted answer failed after command disconnected")

    task = session.create_task(work(), name="accepted-answer")
    waiter = asyncio.create_task(cleanup.async_wait_for_owned_task(task))
    try:
        await started.wait()
        await asyncio.sleep(0)
        if cancel_at_completion:
            # The local future has received the exception, then cancellation
            # wins before its waiting command resumes.
            task.add_done_callback(lambda _task, owned_waiter=waiter: owned_waiter.cancel())
            release.set()
        else:
            waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not task.cancelled()
        release.set()
        with pytest.raises(ValueError, match="accepted answer failed"):
            await task
        await asyncio.sleep(0)
        assert session.live
        assert session.task_failure_count == 1
        failure, = session.task_failures
        assert failure.scope is results.CallTaskScope.OPERATION
        assert failure.task_name == "accepted-answer"
        assert failure.exception_type == "ValueError"
        del waiter
        gc.collect()
        await asyncio.sleep(0)
        assert not unhandled
    finally:
        release.set()
        loop.set_exception_handler(previous_handler)
        await registry.shutdown()


@pytest.mark.asyncio
async def test_live_waiter_receives_the_original_error_without_another_owner():
    registry, session = owned_call()
    error = OSError("response send failed")

    async def work():
        raise error

    task = session.create_task(work(), name="answer")
    with pytest.raises(OSError) as caught:
        await cleanup.async_wait_for_owned_task(task)
    assert caught.value is error
    assert session.task_failure_count == 1
    assert not session.tasks and not session.named_tasks
    assert session.live
    await registry.shutdown()


@pytest.mark.asyncio
async def test_reparented_task_is_observed_only_by_the_successor_call():
    registry, original = owned_call("original")
    successor = registry.upsert("successor", state="in_call")
    release = asyncio.Event()

    async def work():
        await release.wait()
        raise RuntimeError("moved participation failed")

    task = original.create_task(work(), name="participation")
    await asyncio.sleep(0)
    assert original.release_task(task)
    successor.own_task(task, name="participation")
    release.set()
    with pytest.raises(RuntimeError, match="moved participation"):
        await task
    await asyncio.sleep(0)
    assert original.task_failure_count == 0
    assert successor.task_failure_count == 1
    assert not original.tasks and not successor.tasks
    assert original.live and successor.live
    await registry.shutdown()


@pytest.mark.asyncio
async def test_task_diagnostics_are_bounded_and_do_not_terminate_healthy_call():
    registry, session = owned_call()

    async def fail(number):
        raise ValueError(f"failure {number}")

    for number in range(40):
        task = session.create_task(fail(number), name=f"observer-{number}")
        with pytest.raises(ValueError):
            await task
    await asyncio.sleep(0)
    assert session.task_failure_count == 40
    assert len(session.task_failures) == 32
    assert [failure.sequence for failure in session.task_failures] == list(range(9, 41))
    assert session.live and session.termination_intent is None
    await registry.shutdown()


@pytest.mark.asyncio
async def test_cleanup_error_is_observed_after_terminal_drain_without_reviving_authority():
    registry, session = owned_call()
    release = asyncio.Event()
    started = asyncio.Event()

    async def retire():
        started.set()
        await release.wait()
        raise OSError("captured resource failed to retire")

    task = session.create_cleanup_task(retire(), name="captured-retirement")
    await started.wait()
    shutdown = asyncio.create_task(registry.shutdown())
    await asyncio.sleep(0)
    assert not shutdown.done()
    release.set()
    await shutdown
    assert task.done() and not task.cancelled()
    assert session.task_failure_count == 1
    assert session.task_failures[0].scope is results.CallTaskScope.TEARDOWN
    assert not session.live and not session.cleanup_tasks
