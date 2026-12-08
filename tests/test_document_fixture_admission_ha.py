"""Document test adapters own their admission waits and report real failures.

The controlled boundary is ``connected_document``. No Call, grant, socket or
media decision is simulated here: native lanes cover that collaborator itself.
These cases exercise the adapters used by those lanes, including an abandoned
waiter and a separate command that must remain alive.
"""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from . import document_media_test_inputs as document_inputs
from . import native_document_test_inputs as native_inputs
from . import test_retained_browser_video_handoff_ha as retained_inputs


pytestmark = pytest.mark.ha


@pytest.mark.parametrize("adapter", ["native", "retained"])
@pytest.mark.parametrize("completion", [
    "accepted",
    "waiter_cancel",
    "worker_cancel",
    "timeout",
    "admission_error",
    "cancel_cleanup_error",
    "timeout_cleanup_error",
])
async def test_document_fixture_admission_owns_wait_and_cleanup(
    monkeypatch, adapter, completion,
):
    loop = asyncio.get_running_loop()
    original_handler = loop.get_exception_handler()
    unexpected = []
    loop.set_exception_handler(lambda _loop, event: unexpected.append(event))
    entered = asyncio.Event()
    release = asyncio.Event()
    finish_media = asyncio.Event()
    finish_command = asyncio.Event()
    command = asyncio.create_task(finish_command.wait())
    tasks = []
    internal_workers = []
    visited = []
    cleanup = []
    admission_error = OSError("document admission failed")
    cleanup_error = OSError("document cleanup failed")
    marker = object()

    @asynccontextmanager
    async def controlled_document(lab, endpoint_id, document_id, **options):
        visited.append((lab, endpoint_id, document_id, options))
        entered.set()
        worker = None
        try:
            await release.wait()
            if completion == "admission_error":
                raise admission_error
            worker = asyncio.create_task(finish_media.wait())
            internal_workers.append(worker)
            await options["boundary"].send_json({"type": "fixture_descriptor"})
            yield SimpleNamespace(media=marker, worker=worker)
        finally:
            cleanup.append(document_id)
            if worker is not None:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            if completion in {"cancel_cleanup_error", "timeout_cleanup_error"}:
                raise cleanup_error

    module = native_inputs if adapter == "native" else document_inputs
    monkeypatch.setattr(module, "connected_document", controlled_document)
    lab = SimpleNamespace()
    if adapter == "native":
        operation = native_inputs.ready_audio(
            lab, "account", "document", tasks,
            call_id="call", command=command,
        )
    else:
        operation = retained_inputs.attach_recipient_audio(
            SimpleNamespace(lab=lab, call_id="call", tasks=tasks),
            SimpleNamespace(endpoint_id="account"),
            client_id="document", command=command,
        )
    waiter = asyncio.create_task(operation)
    try:
        await entered.wait()
        assert len(tasks) == 1
        assert visited[0][:3] == (lab, "account", "document")
        assert visited[0][3]["call_id"] == "call"
        assert visited[0][3]["command"] is command
        assert visited[0][3]["ready"] is True
        if completion in {"accepted", "admission_error"}:
            release.set()
        elif completion in {"waiter_cancel", "cancel_cleanup_error"}:
            waiter.cancel()
        elif completion == "worker_cancel":
            tasks[0].cancel()
        # The timeout cases exercise the adapters' unchanged three-second
        # deadline. No patched clock, smaller deadline or relaxed limit.
        outcome, = await asyncio.gather(waiter, return_exceptions=True)
        if completion == "accepted":
            result = outcome if adapter == "native" else outcome[0]
            assert result.media is marker if adapter == "native" else result is marker
            assert cleanup == []
            assert not tasks[0].done()
            finish_media.set()
            await tasks[0]
        elif completion == "admission_error":
            assert outcome is admission_error
        elif completion in {"cancel_cleanup_error", "timeout_cleanup_error"}:
            assert outcome is cleanup_error
            expected = asyncio.CancelledError if completion == "cancel_cleanup_error" else TimeoutError
            assert isinstance(outcome.__cause__, expected)
        elif completion == "timeout":
            assert isinstance(outcome, TimeoutError)
        else:
            assert isinstance(outcome, asyncio.CancelledError)
        assert cleanup == ["document"]
        assert all(task.done() for task in (*tasks, *internal_workers))
        assert not command.done()
        # Let already-scheduled shield callbacks report before checking the
        # observed boundary. Capturing them makes a regression fail this test
        # without poisoning later HA fixtures with a synthetic BaseException.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert unexpected == []
    finally:
        release.set()
        finish_media.set()
        finish_command.set()
        for task in (waiter, *tasks, *internal_workers):
            if not task.done():
                task.cancel()
        await asyncio.gather(waiter, command, *tasks, *internal_workers,
                             return_exceptions=True)
        loop.set_exception_handler(original_handler)
