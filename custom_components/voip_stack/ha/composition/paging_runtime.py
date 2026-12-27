# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Own Home Assistant's active paging jobs and their captured account calls."""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from ...apps.paging import Paging, PagingReport, PagingSettings, PagingState, PagingStatus, PagingUnavailable
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.trace import call_progress
from ...core.task_runtime import create_deferred_task
from ...pbx.application import ApplicationCall, ApplicationRejected
from ...pbx.call.causes import TerminalReason
from ...pbx.call.observations import CallState
from ...pbx.call.session import CallSession, CleanupStage
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.application_receipt import ApplicationCommitReceipt
from ...pbx.plan.durations import validate_duration
from ..runtime.entry import call_runtime_artifacts, integration_services, require_runtime_data
from ..directory.application_targets import ApplicationCallPreparation, async_prepare_application_calls
from .paging_dial import PagingAccountDial
from ..configuration.paging_config import PagingTarget, paging_group_configs, resolve_paging_targets
from ..media.paging_delivery import PAGING_OUTPUT_ENDED, PagingDelivery

if TYPE_CHECKING:
    from ...pbx.call.application import ApplicationHost

_LOGGER = logging.getLogger(__name__)

MAX_PAGING_JOBS = 4
_FINISHED_JOBS = 32


@dataclass(slots=True)
class PagingJob:
    manager: PagingRuntime
    identity: str
    data: dict
    targets: dict[str, PagingTarget]
    session: CallSession
    display_name: str
    live_application: ApplicationHost | None = None
    task: asyncio.Task[PagingReport] | None = None
    calls: dict[str, PagingAccountDial] = field(default_factory=dict)
    status: PagingStatus = field(default_factory=PagingStatus)
    policy: Paging = field(init=False)
    delivery: PagingDelivery = field(init=False)
    commit_receipt: ApplicationCommitReceipt | None = None
    terminating_parent: bool = False
    preparation: ApplicationCallPreparation = field(init=False)

    owner = "paging"
    media = None
    application_media = None
    outgoing = False
    playback = None
    answered = True

    @property
    def resource_name(self):
        return f"paging_job:{self.session.call_id}"

    async def answer(self) -> None:
        raise ApplicationRejected("A paging parent has no participant to answer")

    @property
    def deadline_expired(self):
        return self.status.deadline_expired

    @property
    def results(self):
        return self.status.results

    @property
    def clients(self):
        return self.status.clients

    @property
    def source_error(self) -> str:
        return self.delivery.source_error

    @property
    def has_outputs(self) -> bool:
        return self.delivery.has_outputs

    @property
    def live_source(self) -> bool:
        return self.live_application is not None

    def report(self):
        return self.policy.report()

    def start(self) -> None:
        """Register the job runner before a stop can cancel its delivery."""
        if self.task is not None:
            raise RuntimeError("The paging job already has a runner")
        self.task = create_deferred_task(self.policy.run(), name=f"voip-paging-{self.identity}")

    async def stop(self, _reason: str = "stopped") -> None:
        task = self.task
        if task is not None and not task.done():
            def cancel_delivery() -> None:
                if not self.status.finishing:
                    task.cancel()

            # A stop in the announcing turn must still enter run() and its cleanup.
            self.manager.hass.loop.call_soon(cancel_delivery)
            if task is not asyncio.current_task():
                await async_wait_for_cleanup(task)

    async def close_from_session(self, reason):
        if not self.terminating_parent:
            await self.stop(reason)

    async def prepare(self, timeout: float) -> None:
        self.policy.call.require_current()
        self.delivery.deadline = self.policy.call.time() + timeout
        preparation = await async_prepare_application_calls(self.manager.hass)
        self.policy.call.require_current()
        self.preparation = preparation
        mode = "Two-way" if self.delivery.two_way else "One-way"
        names = ", ".join(target.endpoint.name for target in self.targets.values())
        call_progress(_LOGGER, self.session.generation, 'Paging: %s -> "%s" -> %s | %s',
                      self.session.caller, self.display_name, names, mode)

    async def admit(self, identity: str) -> bool:
        account = None
        try:
            target = self.targets[identity]
            account = PagingAccountDial(self.manager.hass, self.identity, target.endpoint,
                self.preparation, self.delivery, self.status, self.data.get("answer_timeout"), self.display_name,
                physical_phones=target.physical_phones,
                speaker_id=self.session.participants.source_endpoint_id if self.live_source else "")
            self.calls[identity] = account
            await account.run()
            return self.delivery.has_account_output(identity)
        except ServiceValidationError as error:
            raise PagingUnavailable(str(error)) from error
        finally:
            if account is not None and not self.delivery.has_account_output(identity):
                try:
                    await account.close(TerminationIntent(TerminalReason.UNAVAILABLE, detail="paging_no_ready_output"))
                finally:
                    await account.release_unadopted()
                    self.calls.pop(identity, None)

    async def drain_outputs(self) -> None:
        await self.delivery.drain()

    async def cancel_outputs(self, admissions: Iterable[asyncio.Task[None]], operation: asyncio.Task[None] | None) -> None:
        tasks = [*admissions, *self.delivery.workers]
        if operation is not None:
            tasks.append(operation)
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def release_outputs(self) -> None:
        try:
            await self.delivery.stop_source()
        except Exception as error:
            if self.status.state not in {PagingState.STOPPED, PagingState.TIMEOUT}:
                self.delivery.source_error = self.delivery.source_error or str(error)
        accounts, self.calls = self.calls, {}
        intent = TerminationIntent(TerminalReason.COMPLETED, observation=CallState.IDLE, detail="paging_complete")
        results = await asyncio.gather(*(account.close(intent) for account in accounts.values()),
            return_exceptions=True)
        errors = [result for result in results if isinstance(result, BaseException)]
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Paging account retirement failed", errors)

    def begin_parent_cleanup(self) -> None:
        self.terminating_parent = True

    async def cleanup(self, operation: Coroutine[object, object, None]) -> None:
        task = self.session.create_cleanup_task(operation, name=f"voip-page-cleanup-{self.identity}")
        await async_wait_for_cleanup(task)

    def finished(self) -> None:
        self.manager.finished(self)


class PagingRuntime:
    def __init__(self, hass, entry):
        self.hass, self.entry = hass, entry
        self.jobs = {}
        self.completed = OrderedDict()

    def finished(self, job):
        self.jobs.pop(job.identity, None)
        self.completed[job.identity] = job.report()
        outcome = str(job.status.state).replace("_", " ").capitalize()
        if job.live_source and job.status.state is PagingState.FAILED and not job.source_error:
            reasons = {row.get("reason") for clients in job.status.clients.values() for row in clients.values()}
            if reasons == {PAGING_OUTPUT_ENDED}:
                outcome = "Recipients disconnected"
        call_progress(_LOGGER, job.session.generation, 'Paging ended: "%s" | %s', job.display_name, outcome)
        while len(self.completed) > _FINISHED_JOBS:
            self.completed.popitem(last=False)

    async def announce(self, data: dict) -> PagingReport:
        job = self.start(data)
        if not data.get("wait", True):
            return job.report()
        try:
            return await asyncio.shield(job.task)
        except asyncio.CancelledError:
            await job.stop("cancelled")
            raise

    async def stop_announcement(self, identity: str) -> PagingReport:
        job = self.jobs.get(identity)
        if job is not None:
            await job.stop()
            return job.report()
        return self.completed.get(identity, {"announcement_id": identity, "state": "stopped", "targets": []})

    async def close(self):
        await asyncio.gather(*(job.stop("unload") for job in tuple(self.jobs.values())))

    def start(self, data, *, application=None):
        try:
            data = {**data, "timeout": validate_duration(data.get("timeout"), "announcement_timeout")}
        except ValueError as error:
            raise ServiceValidationError(str(error)) from error
        if len(self.jobs) >= MAX_PAGING_JOBS:
            raise ServiceValidationError("All paging slots are in use")
        runtime = require_runtime_data(self.hass)
        targets = resolve_paging_targets(runtime, paging_group_configs(self.entry), data["targets"], hass=self.hass)
        if application is not None:
            driver = application.source_driver
            caller = (driver.endpoint_id if driver is not None
                else application.session.participants.source_endpoint_id)
            targets = tuple(target for target in targets if target.endpoint.endpoint_id != caller)
            if not targets:
                raise ServiceValidationError("The paging group has no recipients other than its caller")
        two_way = application is not None and data.get("two_way") is True
        identity = uuid4().hex
        registry = call_runtime_artifacts(self.hass)
        session = application.session if application is not None else registry.upsert(
            f"paging:{identity}", state="calling", owner="paging", route_kind="paging",
            caller="Announcement", callee="Paging", announcement_id=identity)
        display_name = application.contact.display_name if application is not None else session.caller
        job = PagingJob(self, identity, data, {target.endpoint.endpoint_id: target for target in targets}, session,
            display_name, live_application=application)
        self.jobs[identity] = job
        if application is not None:
            application.job = job
        registry.own_resource(session.call_id, job.resource_name, job, job.close_from_session,
                              stage=CleanupStage.OBSERVER, generation=session.generation)
        if application is None:
            session.control.bind_application(job)
            job.commit_receipt = ApplicationCommitReceipt.capture(session, job)
        call_capability = ApplicationCall(application or job)
        job.delivery = PagingDelivery(self.hass, call_capability, job.status, data,
            live_media=(lambda: application.media) if application is not None else None,
            live_input=(lambda: application.media.input_pcm_stream()) if application is not None else None,
            live_output=(lambda chunks: application.media.play_pcm_stream(chunks)) if two_way else None)
        job.policy = Paging(call_capability, job,
            PagingSettings(data["timeout"], tuple(job.targets)), job.status)
        job.start()
        return job


async def async_setup_paging(hass, entry):
    runtime = require_runtime_data(hass)
    manager = runtime.services.get("paging")
    if manager is None:
        manager = PagingRuntime(hass, entry)
        runtime.services.adopt("paging", manager, closer=manager.close)
    return manager


def paging_runtime(hass: HomeAssistant) -> PagingRuntime:
    manager = integration_services(hass).get("paging")
    if manager is None:
        raise ServiceValidationError("Paging is not available")
    return manager
