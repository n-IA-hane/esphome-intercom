# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admitted PBX plan steps and their single execution boundary.

The plan has no transport or application implementations. Composition supplies
the directory resolver, the permission check, the application registry and the
source's Dial operation. A route is resolved once, then the same immutable step
is consumed by SIP ingress, a web command or a retained-call operation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from .directory import GroupKind
from ..call.causes import TerminalReason
from ..call.leg_driver import DriverCapability
from .routing import ParkingMode, RouteAction, RouteDecision
from ..call.origin import CallOrigin, CallPermissions
from ..call.route_selection import DestinationSelection
from ..call.route_receipt import TransferResult


if TYPE_CHECKING:
    from ..call.application import ApplicationHost
    from ..call.leg_driver import LegDriver
    from ..call.session import CallSession
    from ..call.operations import CallOperation
    from .roster import RosterEntry


# Direct mailbox access and queue controls answer locally. Other applications
# may still be waiting for a participant, device or automation.
IMMEDIATE_APPLICATIONS = frozenset({RouteAction.VOICEMAIL, RouteAction.QUEUE_AGENT, RouteAction.DIRECT_NUMBER,
                                     RouteAction.PARKING})


class StepKind(StrEnum):
    DIAL = "dial"
    APPLICATION = "application"
    PICKUP = "pickup"
    REFUSE = "refuse"


class ApplicationDisposition(StrEnum):
    ACCEPTED = "accepted"
    REFUSED = "refused"
    DEFERRED = "deferred"


@dataclass(frozen=True, slots=True)
class ApplicationResult:
    """Result of starting an application, distinct from its eventual lifetime."""

    disposition: ApplicationDisposition
    application: ApplicationHost | None = None
    cause: TerminalReason | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.disposition, ApplicationDisposition):
            raise TypeError("Application results require a closed disposition")
        if self.cause is not None and not isinstance(self.cause, TerminalReason):
            raise TypeError("Application refusal requires a canonical cause")
        if (self.disposition is ApplicationDisposition.REFUSED) != (self.cause is not None):
            raise ValueError("Only a refused application result carries a failure cause")

    @classmethod
    def accepted(cls, application: ApplicationHost) -> ApplicationResult:
        return cls(ApplicationDisposition.ACCEPTED, application)

    @classmethod
    def deferred(cls, application: ApplicationHost) -> ApplicationResult:
        return cls(ApplicationDisposition.DEFERRED, application)

    @classmethod
    def refused(cls, cause: TerminalReason, detail: str = "") -> ApplicationResult:
        return cls(ApplicationDisposition.REFUSED, cause=cause, detail=detail)


@dataclass(frozen=True, slots=True)
class PlanStep:
    kind: StepKind
    decision: RouteDecision
    application: str = ""

    @classmethod
    def from_decision(cls, decision: RouteDecision) -> PlanStep:
        if not isinstance(decision, RouteDecision):
            raise TypeError("A plan step requires an admitted RouteDecision")
        if decision.action in {RouteAction.REJECT, RouteAction.BUSY}:
            return cls(StepKind.REFUSE, decision)
        if (decision.action is RouteAction.PARKING and decision.parking is not None
                and decision.parking.mode in {ParkingMode.PICKUP, ParkingMode.DIRECTED_PICKUP}):
            return cls(StepKind.PICKUP, decision)
        if decision.action.is_local_application:
            return cls(StepKind.APPLICATION, decision, decision.action.value)
        if (decision.action is RouteAction.GROUP and decision.entry is not None
                and decision.entry.group is not None and decision.entry.group.kind is GroupKind.CONFERENCE):
            return cls(StepKind.APPLICATION, decision, "conference")
        return cls(StepKind.DIAL, decision)


@dataclass(frozen=True, slots=True)
class ResolvedExecution:
    step: PlanStep
    origin: CallOrigin
    permissions: CallPermissions
    selection: DestinationSelection
    dialed: str


@dataclass(frozen=True, slots=True)
class ApplicationContinuation:
    """An application's configured next target, before it acquires the Call."""

    selection: DestinationSelection

    def __post_init__(self) -> None:
        if not isinstance(self.selection, DestinationSelection) or not self.selection.destination:
            raise TypeError("An application continuation needs an explicit destination selection")


@dataclass(frozen=True, slots=True)
class RouteLaunch:
    """An offered route has started; connection is a later committed fact."""

    session: CallSession
    task: asyncio.Task[TransferResult]


@dataclass(frozen=True, slots=True)
class ApplicationRequest[Source = object, Participant = object, Previous = object, Membership = object]:
    """One existing participation offered to a registered application.

    ``source`` is the participation's negotiated application input. It never
    requires the caller to manufacture a SIP request or a local network leg.
    ``participant`` is the permanent media/signaling adapter, when one is
    required to attach the application to that existing participation.
    """

    session: CallSession | None
    source: Source
    decision: RouteDecision
    participant: Participant | None = None
    previous: Previous | None = None
    source_endpoint_id: str = ""
    receiver_endpoint_id: str = ""
    already_answered: bool = False
    selection: DestinationSelection | None = None
    operation: CallOperation | None = None
    source_driver: LegDriver | None = None
    membership_change: Membership | None = None
    entry_task: asyncio.Task[TransferResult] | None = None


ApplicationStart = Callable[[ApplicationRequest], Awaitable[ApplicationResult]]


class ApplicationRegistry:
    """Composition-owned application entry points; no discovery or service locator."""

    def __init__(self, applications: Mapping[str, ApplicationStart], *,
                 bind_source: Callable[[ApplicationRequest], ApplicationRequest] | None = None,
                 admissions: Mapping[str, Callable[[ApplicationRequest], ApplicationContinuation | None]] | None = None,
                 preflights: Mapping[str, Callable[[ApplicationRequest], Awaitable[None]]] | None = None) -> None:
        self._applications = dict(applications)
        self._bind_source = bind_source
        self._admissions = dict(admissions or {})
        self._preflights = dict(preflights or {})
        if any(not name or not callable(start) for name, start in self._applications.items()):
            raise ValueError("Applications require a name and a start operation")
        if any(name not in self._applications or not callable(admit)
                for entries in (self._admissions, self._preflights)
                for name, admit in entries.items()):
            raise ValueError("Admission belongs to a registered application")

    def prepare(self, name: str, request: ApplicationRequest) -> ApplicationContinuation | None:
        admit = self._admissions.get(name)
        continuation = admit(request) if admit is not None else None
        if continuation is not None and not isinstance(continuation, ApplicationContinuation):
            raise TypeError("Application admission requires a typed continuation")
        return continuation

    async def preflight(self, name: str, request: ApplicationRequest) -> None:
        """Prepare external inputs while the current participation still owns the Call."""
        prepare = self._preflights.get(name)
        if prepare is not None:
            await prepare(request)

    async def start(self, name: str, request: ApplicationRequest) -> ApplicationResult:
        start = self._applications.get(name)
        if start is None:
            return ApplicationResult.refused(TerminalReason.NOT_FOUND, "application_not_registered")
        await self.preflight(name, request)
        session = request.session
        if session is None:
            raise ValueError("An application requires an existing call")
        session.ensure_live()
        if request.operation is not None:
            request.operation.require_current()
        if self._bind_source is not None:
            bound = self._bind_source(request)
            if (bound.session is not request.session or bound.operation is not request.operation
                    or bound.decision is not request.decision):
                raise ValueError("Source binding cannot replace the admitted application request")
            request = bound
        if request.source_driver is not None:
            # A document uses this progress update to project its pending call.
            if name not in IMMEDIATE_APPLICATIONS or DriverCapability.DOCUMENT_CONTROL in request.source_driver.capabilities:
                await request.source_driver.indicate("ringing")
            session.ensure_live()
            request.source_driver.require_current()
            if request.operation is not None:
                request.operation.require_current()
        result = await start(request)
        if not isinstance(result, ApplicationResult):
            raise TypeError("Application entry points must return ApplicationResult")
        return result


type RouteHandler[Result] = Callable[[ResolvedExecution, ApplicationRequest], Awaitable[Result]]


class Plan[DialResult = RouteLaunch]:
    """Resolve and execute admitted destinations without choosing a transport."""

    def __init__(self, *, resolve: Callable[[str, Sequence[RosterEntry], str | None, str | None], RouteDecision],
                 admit: Callable[[RouteDecision, CallOrigin, CallPermissions, DestinationSelection], RouteDecision],
                 applications: ApplicationRegistry, dial: RouteHandler[DialResult] | None = None) -> None:
        self._resolve = resolve
        self._admit = admit
        self.applications = applications
        self._dial = dial

    def lookup(
        self, target: str, entries: Sequence[RosterEntry], *,
        source_endpoint_id: str | None = None, trunk_id: str | None = None,
    ) -> RouteDecision:
        """Resolve the target in its selected account and trunk context."""
        return self._resolve(target, entries, source_endpoint_id, trunk_id)

    def resolve(self, origin: CallOrigin, permissions: CallPermissions,
                selection: DestinationSelection, dialed: str, *, entries: Sequence[RosterEntry] = (),
                decision: RouteDecision | None = None) -> ResolvedExecution:
        if not isinstance(origin, CallOrigin) or not isinstance(permissions, CallPermissions):
            raise TypeError("Plan resolution requires canonical routing facts")
        selection = selection.require_destination(dialed)
        decision = decision if decision is not None else self.lookup(dialed, entries)
        decision = self._admit(decision, origin, permissions, selection)
        return ResolvedExecution(PlanStep.from_decision(decision), origin, permissions, selection, dialed)

    def prepare(self, execution: ResolvedExecution, request: ApplicationRequest, *,
                entries: Sequence[RosterEntry] = (), max_redirects: int = 8) -> ResolvedExecution:
        """Follow configured application choices without acquiring source media.

        Every continuation goes through the same resolver and permission
        admission. The retained Call/control stays unchanged throughout; an
        application can refuse or select content, never install an owner here.
        """
        from .errors import PlanAdmissionError

        if request.decision is not execution.step.decision:
            raise ValueError("Preparation must consume its exact admitted route")
        session = request.session
        if session is None:
            raise ValueError("Application preparation requires an existing call")
        control = session.control
        seen, redirects = set(), 0
        while execution.step.kind is StepKind.APPLICATION:
            session.ensure_live()
            control.require_current()
            step = execution.step
            key = (step.application,
                step.decision.entry.id if step.decision.entry is not None else execution.dialed)
            if key in seen:
                raise PlanAdmissionError(TerminalReason.ROUTE_FAILED,
                    "Configured application routing contains a cycle", code="route_hop_limit_exceeded")
            seen.add(key)
            continuation = self.applications.prepare(step.application, request)
            control.require_current()
            if continuation is None:
                return execution
            if redirects >= max_redirects:
                raise PlanAdmissionError(TerminalReason.ROUTE_FAILED,
                    "Configured application routing exceeded its hop budget", code="route_hop_limit_exceeded")
            redirects += 1
            selected = continuation.selection
            execution = self.resolve(execution.origin, execution.permissions,
                selected, selected.destination, entries=entries)
            request = replace(request, decision=execution.step.decision, selection=selected)
        return execution

    async def execute[Override, Pickup](self, execution: ResolvedExecution, request: ApplicationRequest, *,
                                        dial: RouteHandler[Override] | None = None,
                                        pickup: RouteHandler[Pickup] | None = None,
    ) -> ApplicationResult | DialResult | Override | Pickup:
        if request.decision is not execution.step.decision:
            raise ValueError("Execution must consume its exact admitted route")
        step = execution.step
        # A pickup command joins a retained call that its own admission selects.
        # An incoming picker has no separate call to fabricate before that
        # atomic selection. Every other operation requires its existing call.
        session = request.session
        if session is not None:
            session.ensure_live()
        elif step.kind is not StepKind.PICKUP:
            raise ValueError("The admitted step requires an existing call")
        if step.kind is StepKind.APPLICATION:
            # Admission is synchronous; application I/O runs outside the
            # executor and a returned result is re-admitted by exact ownership.
            # Installing an application intentionally replaces CallControl, so
            # its captured commit receipt is the successor authority.
            if session is None:
                raise ValueError("An application requires an existing call")
            operation = request.operation or session.executor.admit(
                f"application:{step.application}", scope="plan", replace=True)
            try:
                result = await self.applications.start(step.application,
                    replace(request, operation=operation))
                receipt = result.application.commit_receipt if result.application is not None else None
                if receipt is not None:
                    receipt.require_current()
                else:
                    operation.require_current()
                return result
            finally:
                operation.finish()
        if step.kind is StepKind.PICKUP:
            if pickup is None:
                return ApplicationResult.refused(TerminalReason.INVALID_INPUT,
                    "pickup_requires_a_destination_participation")
            return await pickup(execution, request)
        if step.kind is StepKind.REFUSE:
            from .targets import route_rejection_cause
            cause = route_rejection_cause(step.decision)
            return ApplicationResult.refused(cause, step.decision.reason.value)
        handler = dial or self._dial
        if handler is None:
            raise RuntimeError("The admitted source has no Dial operation")
        return await handler(execution, request)
