"""Paging policy completes only its captured Call attachment."""

import asyncio

import pytest

from custom_components.voip_stack.apps.paging import Paging, PagingSettings, PagingStatus
from custom_components.voip_stack.core.task_cleanup import async_wait_for_cleanup
from tests.support.reference_applications import application_fixture, ReferenceApplicationHost


class PagingInputs:
    identity = "page"
    live_source = False
    source_error = ""
    has_outputs = True

    def __init__(self, session, driver, status, replace_at):
        self.session, self.driver, self.status = session, driver, status
        self.replace_at = replace_at
        self.admitted, self.released, self.finished_count = [], 0, 0
        self.successor = None

    def replace(self):
        self.successor = ReferenceApplicationHost(self.session, self.driver, kind="successor")

    async def prepare(self, _timeout):
        if self.replace_at == "prepare":
            self.replace()

    async def admit(self, identity):
        self.admitted.append(identity)
        self.status.clients[identity] = {"document": {"id": "document", "transport": "ha", "status": "completed"}}
        return True

    async def drain_outputs(self):
        pass

    async def cancel_outputs(self, admissions, operation):
        for task in (*admissions, operation):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*admissions, *([operation] if operation is not None else []),
            return_exceptions=True)

    async def release_outputs(self):
        self.released += 1
        if self.replace_at == "cleanup":
            self.replace()

    def begin_parent_cleanup(self):
        pass

    async def cleanup(self, operation):
        await async_wait_for_cleanup(self.session.create_cleanup_task(operation, name="page-cleanup"))

    def finished(self):
        self.finished_count += 1


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_at", [None, "prepare", "cleanup"])
async def test_page_completion_cannot_terminate_successor_in_same_call(replace_at):
    registry, session, driver, host = application_fixture(kind="paging")
    generation = session.generation
    status = PagingStatus()
    inputs = PagingInputs(session, driver, status, replace_at)
    page = Paging(host.call, inputs, PagingSettings(1, ("account",)), status)
    try:
        result = await asyncio.wait_for(page.run(), 2)
        assert inputs.released == inputs.finished_count == 1
        assert not session.cleanup_tasks
        assert all(not hasattr(page, name) for name in ("hass", "session", "registry", "driver"))
        if replace_at is None:
            assert session.terminated.is_set() and not registry.sessions
            assert driver.port.closes == 1 and result["state"] == "completed"
        else:
            assert session.live and session.generation == generation
            assert inputs.successor.call.current and not host.call.current
            assert not session.termination_started.is_set() and driver.port.closes == 0
            assert inputs.admitted == ([] if replace_at == "prepare" else ["account"])
            assert result["state"] == ("stopped" if replace_at == "prepare" else "completed")
    finally:
        await registry.shutdown()
