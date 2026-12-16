# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Paging admission, completion and result policy over restricted operations."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterable
from typing import NotRequired, Protocol, TypedDict
from dataclasses import dataclass, field
from enum import StrEnum

from ...pbx.application import ApplicationCall
from ...pbx.call.causes import TerminalReason
from ...pbx.call.observations import CallState
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.operations import OperationRevoked


class PagingState(StrEnum):
    PREPARING = "preparing"
    PLAYING = "playing"
    STOPPED = "stopped"
    TIMEOUT = "timeout"
    FAILED = "failed"
    PARTIAL = "partial"
    COMPLETED = "completed"
    NO_RECIPIENTS = "no_recipients"


class PagingClientResult(TypedDict):
    id: str
    transport: str
    status: str
    reason: NotRequired[str]


class PagingTargetResult(TypedDict):
    status: str
    reason: NotRequired[str]
    clients: NotRequired[list[PagingClientResult]]


class PagingTargetReport(PagingTargetResult):
    endpoint_id: str


class PagingReport(TypedDict):
    announcement_id: str
    state: PagingState
    error: NotRequired[str]
    targets: list[PagingTargetReport]


class PagingUnavailable(Exception):
    """A selected recipient is unavailable before starting its account Dial."""


class PagingServices(Protocol):
    """The actual host's admitted output lifetimes and finite source I/O."""

    @property
    def identity(self) -> str: ...
    @property
    def source_error(self) -> str: ...
    @property
    def has_outputs(self) -> bool: ...
    @property
    def live_source(self) -> bool: ...
    async def prepare(self, timeout: float) -> None: ...
    async def admit(self, identity: str) -> bool: ...
    async def drain_outputs(self) -> None: ...
    async def cancel_outputs(self, admissions: Iterable[asyncio.Task[None]],
                             operation: asyncio.Task[None] | None) -> None: ...
    async def release_outputs(self) -> None: ...
    def begin_parent_cleanup(self) -> None: ...
    async def cleanup(self, operation: Coroutine[object, object, None]) -> None: ...
    def finished(self) -> None: ...


@dataclass(slots=True)
class PagingStatus:
    state: PagingState = PagingState.PREPARING
    error: str = ""
    finishing: bool = False
    deadline_expired: bool = False
    results: dict[str, PagingTargetResult] = field(default_factory=dict)
    clients: dict[str, dict[str, PagingClientResult]] = field(default_factory=dict)

    def offer(self, identity: str, candidate_id: str, transport: str) -> None:
        self.clients.setdefault(identity, {}).setdefault(candidate_id,
            {"id": candidate_id, "transport": transport, "status": "pending"})

    def skip(self, identity: str, candidate_id: str, reason: str) -> None:
        client = self.clients[identity][candidate_id]
        if client["status"] == "pending":
            client["status"] = "skipped"
            client["reason"] = reason

    def fail_target(self, identity: str, status: str, reason: str) -> None:
        self.results[identity] = {"status": status, "reason": reason}
        for client in self.clients.get(identity, {}).values():
            if client["status"] == "pending":
                client["status"] = status
                client["reason"] = reason

    def no_output(self, identity: str) -> None:
        if identity not in self.results:
            clients = self.clients.get(identity, {}).values()
            reasons = {client["reason"] for client in clients if client.get("reason")}
            self.results[identity] = {"status": "skipped",
                "reason": next(iter(reasons)) if len(reasons) == 1 else "no_ready_output"}


@dataclass(frozen=True, slots=True)
class PagingSettings:
    timeout: float
    targets: tuple[str, ...]


@dataclass(slots=True)
class Paging:
    call: ApplicationCall
    services: PagingServices
    settings: PagingSettings
    status: PagingStatus

    def report(self) -> PagingReport:
        """Return target results in their configured order, including pending targets."""
        targets: list[PagingTargetReport] = []
        for identity in self.settings.targets:
            result = self.status.results.get(identity)
            row: PagingTargetReport = {"endpoint_id": identity,
                "status": result["status"] if result is not None else "pending"}
            if result is not None:
                if "reason" in result:
                    row["reason"] = result["reason"]
                if "clients" in result:
                    row["clients"] = result["clients"]
            targets.append(row)
        report: PagingReport = {"announcement_id": self.services.identity,
            "state": self.status.state, "targets": targets}
        if self.status.error:
            report["error"] = self.status.error
        return report

    def finish_results(self) -> None:
        """Reduce client outcomes per target, retaining partial delivery and source failures."""
        completed = partial = False
        for identity in self.settings.targets:
            clients = list(self.status.clients.get(identity, {}).values())
            if not clients and identity in self.status.results:
                partial = True
                continue
            for client in clients:
                if client["status"] in {"pending", "playing"}:
                    client["status"] = "timeout" if self.status.deadline_expired else "stopped"
            successes = sum(client["status"] == "completed" for client in clients)
            completed |= bool(successes)
            status = ("completed" if clients and successes == len(clients) else "partial" if successes
                else "skipped" if clients and all(client["status"] == "skipped" for client in clients)
                else "failed" if any(client["status"] == "failed" for client in clients)
                else "no_recipients")
            partial |= status != "completed"
            reasons = {client.get("reason", "") for client in clients if client.get("reason")}
            reason = (next(iter(reasons)) if len(reasons) == 1 else
                "no_answer" if reasons.intersection({"no_answer", "timeout"}) else "no_ready_output")
            result: PagingTargetResult = {"status": status}
            if len(clients) > 1:
                result["clients"] = clients
            if not successes:
                result["reason"] = reason
            self.status.results[identity] = result
        if self.services.source_error:
            self.status.state, self.status.error = PagingState.FAILED, self.services.source_error
        elif completed and self.status.state is not PagingState.STOPPED:
            self.status.state = PagingState.PARTIAL if partial else PagingState.COMPLETED
        elif self.status.state not in {PagingState.STOPPED, PagingState.TIMEOUT, PagingState.FAILED}:
            self.status.state = PagingState.FAILED if self.services.has_outputs else PagingState.NO_RECIPIENTS

    async def _admit(self, identity: str) -> None:
        """A leaving listener fails only its own delivery; the speaker owns the page."""
        self.call.require_current()
        try:
            admitted = await self.services.admit(identity)
        except asyncio.CancelledError:
            worker = asyncio.current_task()
            if (worker is not None and worker.cancelling()) or not self.call.current:
                raise
            self.status.fail_target(identity, "failed", "recipient_ended")
        except PagingUnavailable as error:
            self.status.fail_target(identity, "skipped", str(error))
        except Exception as error:
            self.status.fail_target(identity, "failed", str(error))
        else:
            if not admitted:
                self.status.no_output(identity)

    async def run(self) -> PagingReport:
        """Admit outputs, drain delivery, and release the parent after its captured children."""
        admissions: list[asyncio.Task[None]] = []
        operation: asyncio.Task[None] | None = None

        async def deliver() -> None:
            await self.services.prepare(self.settings.timeout)
            self.call.require_current()
            admissions.extend(self.call.spawn(self._admit(identity),
                name=f"paging-admit-{identity}") for identity in self.settings.targets)
            await asyncio.gather(*admissions)
            self.call.require_current()
            await self.services.drain_outputs()
            self.call.require_current()

        try:
            operation = self.call.spawn(deliver(), name="paging-delivery")
            await self.call.wait_operation(operation, timeout=self.settings.timeout)
        except (asyncio.CancelledError, OperationRevoked):
            self.status.state = PagingState.STOPPED
        except TimeoutError:
            self.status.deadline_expired = True
            self.status.state = PagingState.TIMEOUT
        except Exception as error:
            self.status.state, self.status.error = PagingState.FAILED, str(error)
        finally:
            self.status.finishing = True
            async def cleanup() -> None:
                try:
                    try:
                        await self.services.cancel_outputs(admissions, operation)
                    finally:
                        await self.services.release_outputs()
                finally:
                    if self.call.current:
                        self.services.begin_parent_cleanup()
                        intent = (TerminationIntent(TerminalReason.UNAVAILABLE, detail="paging_ended")
                            if self.services.live_source and not self.call.answered else
                            TerminationIntent(TerminalReason.COMPLETED,
                                observation=CallState.IDLE, detail="paging_complete"))
                        await self.call.terminate(intent)

            try:
                await self.services.cleanup(cleanup())
                self.finish_results()
            except Exception as error:
                self.status.state, self.status.error = PagingState.FAILED, str(error)
                raise
            finally:
                self.services.finished()
        return self.report()
