# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Own parking admission, slot claims, attachment commit and exact retirement.

The lot reserves an existing Call; it never owns that Call's physical media.
Composition supplies a prepared attachment and application policy. No protocol,
configuration dictionary or HA event selects an operation in this module.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import math
from types import MappingProxyType
from typing import Generic, Protocol, TypeVar

from ..core.clock import Clock, EventLoopClock, sleep_until
from ..core.task_cleanup import async_wait_for_owned_task
from ..core.transactions import MutationJournal, after_commit, preserve
from .call.causes import TerminalReason
from .call.facts import CallParking
from .call.observations import CallState
from .call.phases import SessionPhase
from .call.queries import has_ringing_destination
from .call.application import ApplicationHost
from .call.session import CallSession, CleanupStage, SessionHandoff
from .call.termination import TerminationIntent
from .operations.deadline import CallDeadline
from .dial.pickup_recovery import RetainedPickupApplication
from .call.application_receipt import ApplicationCommitReceipt
from .call.operations import CallOperation, OperationRevoked
from .call.route_receipt import TransferResult
from .call.route_selection import DestinationSelection

PARKING_TIMEOUT_LIMITS = (0, 3600)


class ParkingError(ValueError):
    """An unavailable reservation or revoked parking operation."""


class ParkingSelectionError(ParkingError):
    """The selected slot or call occurrence is unavailable."""


@dataclass(slots=True, eq=False)
class ParkedCall:
    """One exact reservation; a later occupant cannot inherit its callbacks."""

    slot: str
    session: CallSession
    parker: str = ""
    return_destination: str = ""
    deadline: float | None = None
    timer: asyncio.Task[None] | None = None
    claim: PickupClaim | None = None
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    facts: CallParking | None = None
    application: ParkingApplication | None = None
    selection: DestinationSelection | None = None

    def retained_for_pickup(self, preparation_pending: bool) -> bool:
        """Keep the old attachment while the exact pickup claim prepares."""
        return bool(preparation_pending and self.claim is not None and self.claim.current)


@dataclass(slots=True, eq=False)
class PickupClaim:
    """Provisional exclusion of competitors, separate from media adoption."""

    lot: ParkingLot
    parked: ParkedCall
    call_id: str
    browser_endpoint_id: str = ""

    @property
    def current(self) -> bool:
        """Check the exact reservation and claim, never a slot label alone."""
        return (
            self.lot.calls.get(self.parked.slot) is self.parked
            and self.parked.claim is self
            and self.parked.session.live
        )

    def authorizes_browser_answer(
        self, session: CallSession | None, endpoint_id: str
    ) -> bool:
        """Authorize only the document endpoint admitted by this claim."""
        return (
            self.current
            and self.parked.session is session
            and bool(self.browser_endpoint_id)
            and self.browser_endpoint_id == endpoint_id
        )

    def rollback(self) -> None:
        """Withdraw only this unadopted claim and wake the same slot deadline."""
        if not self.current:
            return
        parked = self.parked
        with SessionHandoff(parked.session.state_runtime, parked.session):
            preserve(parked, "claim")
            parked.claim = None
            self.lot._observe(parked)
            after_commit(parked.changed.set)

    def commit(self) -> None:
        """Release the captured reservation after its connection is adopted."""
        if not self.current:
            raise ParkingError("The parked call has ended or another pickup won")
        self.lot.release(self.parked)


class ParkingLot:
    """The single slot arbiter, participating in the Call's commit journal."""

    def __init__(self, slots: tuple[str, ...], *, clock: Clock | None = None) -> None:
        self._slots = self._validate_slots(slots)
        self._calls: dict[str, ParkedCall] = {}
        self.clock = clock

    @staticmethod
    def _validate_slots(slots: tuple[str, ...]) -> tuple[str, ...]:
        if (
            not slots
            or any(not value or value.strip() != value for value in slots)
            or len(set(slots)) != len(slots)
        ):
            raise ParkingError("Choose unique, non-empty parking slots")
        return tuple(slots)

    @property
    def slots(self) -> tuple[str, ...]:
        """Return the admitted slot names without exporting the owner map."""
        return self._slots

    @property
    def calls(self) -> Mapping[str, ParkedCall]:
        """Read existing reservations; consumers cannot insert another owner."""
        return MappingProxyType(self._calls)

    def configure_slots(self, slots: tuple[str, ...]) -> None:
        """Change future admissions while retaining every occupied slot."""
        selected = self._validate_slots(slots)
        if any(slot not in selected for slot in self._calls):
            raise ParkingError("An occupied parking slot cannot be removed")
        self._slots = selected

    def _observe(self, parked: ParkedCall) -> None:
        claim = parked.claim
        facts = CallParking(
            parked.slot,
            parked.parker,
            claim.call_id if claim is not None else "",
            claim.browser_endpoint_id if claim is not None else "",
            parked.deadline,
        )
        if parked.facts == facts:
            return
        if not parked.session.replace_parking(parked.facts, facts):
            raise ParkingError("The parking observation belongs to a successor")
        preserve(parked, "facts")
        parked.facts = facts

    def reserve(
        self,
        session: CallSession,
        *,
        slot: str = "",
        parker: str = "",
        return_destination: str = "",
    ) -> ParkedCall:
        """Reserve and publish atomically, restoring exact objects on failure."""
        session.ensure_live()
        current = next(
            (item for item in self._calls.values() if item.session is session), None
        )
        if current is not None:
            if slot and slot != current.slot:
                raise ParkingError(f"This call already occupies slot {current.slot}")
            return current
        if slot and slot not in self.slots:
            raise ParkingError("Unknown parking slot")
        selected = slot or next(
            (value for value in self.slots if value not in self._calls), ""
        )
        if not selected or selected in self._calls:
            raise ParkingError(
                "The parking slot is occupied" if slot else "The parking lot is full"
            )
        parked = ParkedCall(selected, session, parker, return_destination)

        async def cleanup(_reason: str) -> None:
            self.release(parked)

        with SessionHandoff(session.state_runtime, session):
            preserve(self, "_calls")
            self._calls = {**self._calls, selected: parked}
            session.add_resource(
                f"parking_slot:{selected}", parked, cleanup,
                stage=CleanupStage.RESERVATION,
            )
            self._observe(parked)
        return parked

    def claim(
        self, slot: str, call_id: str, *, browser_endpoint_id: str = "",
        expected_call_id: str = "", expected_generation: int | None = None,
    ) -> PickupClaim:
        """Claim the exact current reservation without releasing its media."""
        parked = self._calls.get(slot)
        if parked is None or not parked.session.live:
            raise ParkingSelectionError("No call is parked in that slot")
        if expected_call_id and parked.session.call_id != expected_call_id:
            raise ParkingSelectionError("The parked call changed before pickup")
        if expected_generation is not None and parked.session.generation != expected_generation:
            raise ParkingSelectionError("The parked call generation changed before pickup")
        if not call_id:
            raise ParkingError("Pickup needs its own call identity")
        if parked.claim is not None:
            if (
                parked.claim.call_id == call_id
                and parked.claim.browser_endpoint_id == browser_endpoint_id
            ):
                return parked.claim
            raise ParkingError("Another phone is already picking up this call")
        claim = PickupClaim(self, parked, call_id, browser_endpoint_id)
        with SessionHandoff(parked.session.state_runtime, parked.session):
            preserve(parked, "claim")
            parked.claim = claim
            self._observe(parked)
            after_commit(parked.changed.set)
        return claim

    def release(self, parked: ParkedCall) -> None:
        """Retire only the captured occupant and its captured timer."""
        if self._calls.get(parked.slot) is not parked:
            return
        session = parked.session
        # Teardown already owns the physical resource. Clearing its observation
        # is retirement, not permission to transfer resources during cleanup.
        transaction = (
            SessionHandoff(session.state_runtime, session)
            if session.live else MutationJournal()
        )
        with transaction:
            preserve(self, "_calls")
            self._calls = {
                slot: item for slot, item in self._calls.items() if item is not parked
            }
            session.replace_parking(parked.facts, None)
            if session.live:
                session.release_resource(f"parking_slot:{parked.slot}", value=parked)
            timer = parked.timer

            def notify() -> None:
                parked.changed.set()
                if timer is not None and timer is not asyncio.current_task():
                    timer.cancel()

            after_commit(notify)

    def arm_return(
        self, parked: ParkedCall, timeout: float,
        callback: Callable[[PickupClaim], Awaitable[None]],
    ) -> None:
        """Arm the Call clock once; pickup and expiry share the same claim."""
        if self._calls.get(parked.slot) is not parked or not parked.session.live:
            raise ParkingError("The parked call has ended")
        if parked.timer is not None:
            return
        minimum, maximum = PARKING_TIMEOUT_LIMITS
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not minimum <= timeout <= maximum
            or not math.isfinite(timeout)
        ):
            raise ParkingError(
                f"Parking timeout must be between {minimum} and {maximum} seconds"
            )
        registry = parked.session.state_runtime
        clock = self.clock or (registry.clock if registry is not None else EventLoopClock())
        with SessionHandoff(registry, parked.session):
            preserve(parked, "deadline", "timer")
            parked.deadline = None if timeout == 0 else clock.time() + timeout
            self._observe(parked)
            if parked.deadline is not None:
                parked.timer = parked.session.create_task(
                    self._return_after(parked, parked.deadline, clock, callback),
                    name=f"voip-parking-return-{parked.slot}-{id(parked):x}",
                )

    async def _return_after(
        self, parked: ParkedCall, deadline: float, clock: Clock,
        callback: Callable[[PickupClaim], Awaitable[None]],
    ) -> None:
        await sleep_until(deadline, clock=clock)
        while self._calls.get(parked.slot) is parked and parked.session.live:
            parked.changed.clear()
            if parked.claim is None:
                break
            await parked.changed.wait()
        else:
            return
        session = parked.session
        control = session.control
        route = session.artifacts.route_token
        receipt = parked.application.commit_receipt if parked.application is not None else None
        claim = self.claim(parked.slot, f"timeout:{session.call_id}:{session.generation}")
        try:
            if claim.current:
                await callback(claim)
        except asyncio.CancelledError:
            raise
        except Exception:
            # The slot can remain reserved while a successor already owns the Call.
            if claim.current and session.control is control:
                if receipt is not None:
                    receipt.terminate_if_current(TerminationIntent(
                        TerminalReason.ROUTE_FAILED, detail="parking_return_failed"
                    ))
                elif session.artifacts.route_token is route:
                    await session.terminate(TerminationIntent(
                        TerminalReason.ROUTE_FAILED, detail="parking_return_failed"
                    ))
            raise
        finally:
            # A refused, superseded or cancelled return did not adopt the slot.
            claim.rollback()

    async def close(self) -> None:
        """Drain the captured Calls through their ordinary termination owner."""
        captured = tuple(self._calls.values())
        await asyncio.gather(*(
            item.session.terminate(TerminationIntent(
                TerminalReason.RUNTIME_SHUTDOWN, detail="parking_stopped"
            ))
            for item in captured
        ))


class ParkingApplication(ApplicationHost, Protocol):
    """The committed attachment consumed by parking, without a concrete host."""

    session: CallSession
    parked: ParkedCall
    commit_receipt: ApplicationCommitReceipt | None

    @property
    def display_name(self) -> str: ...

    @property
    def media_ready(self) -> bool: ...

    def capture_pickup_recovery(self) -> RetainedPickupApplication: ...

    async def run(self) -> None: ...


class PreviousParkingApplication(Protocol):
    """The exact predecessor whose managed attachment supplies its own drain."""

    @property
    def resource_name(self) -> str: ...


Application = TypeVar("Application", bound=ParkingApplication)
Binding = TypeVar("Binding")


@dataclass(frozen=True, slots=True)
class ParkConfiguration(Generic[Application, Binding]):
    """Resolved inputs and physical composition, captured before publication."""

    lot: ParkingLot
    attach: Callable[[ParkedCall, DestinationSelection | None, Binding | None], Application]
    return_destination: str = ""
    media_ready: bool = False
    previous: PreviousParkingApplication | None = None


Binding_co = TypeVar("Binding_co", covariant=True)


class PreparedParkHandoff(Protocol[Application, Binding_co]):
    """Existing membership transaction, supplied by a technical boundary."""

    committed: bool

    @property
    def operator_endpoint_id(self) -> str: ...

    @property
    def departing_selection(self) -> DestinationSelection | None: ...

    def commit(self, install: Callable[[Binding_co], Application]) -> Application: ...

    def owns_committed_application(self) -> bool: ...

    async def finish(self, connected_party: str) -> None: ...

    async def rollback(self) -> None: ...


def commit_parking(
    session: CallSession,
    configuration: ParkConfiguration[Application, Binding],
    *,
    slot: str = "",
    parker: str = "",
    selection: DestinationSelection | None = None,
    binding: Binding | None = None,
) -> Application:
    """Publish slot, control and application in the same rollback transaction."""
    registry = session.state_runtime
    if registry is None:
        raise ParkingError("The parking Call has no operational runtime")
    with SessionHandoff(registry, session):
        predecessor = next(
            (item for item in configuration.lot.calls.values() if item.session is session),
            None,
        )
        if predecessor is not None and predecessor.application is not None:
            if predecessor.application is not configuration.previous:
                raise ParkingError("The Call already owns another parking application")
            # A new application owns a new reservation even in the same slot.
            # The old application's deferred cleanup must remain bound to its
            # exact predecessor. Both changes roll back with this publication.
            configuration.lot.release(predecessor)
            if not slot:
                slot = predecessor.slot
        parked = configuration.lot.reserve(
            session, slot=slot, parker=parker,
            return_destination=configuration.return_destination or parker,
        )
        current = registry.transition(
            session.call_id, owner="parking", route_kind="parking",
            state=(CallState.IN_CALL if configuration.media_ready or binding is not None
                   else session.state),
            expected_generation=session.generation,
            expected_control=session.control,
            expected_revision=session.revision,
        )
        if current is None:
            raise ParkingError("The call changed before it could be parked")
        previous = configuration.previous
        retired = None
        if previous is not None:
            retired = session.release_resource(previous.resource_name, value=previous)
            if retired is None:
                raise ParkingError("The preceding application resource changed")
        application = configuration.attach(parked, selection, binding)
        receipt = application.commit_receipt
        if receipt is None:
            raise ParkingError("The parking attachment has no commit receipt")
        receipt.require_current()
        preserve(parked, "application", "selection")
        parked.application = application
        parked.selection = selection
        if retired is not None:
            # A predecessor may share the same application kind and media.
            # Its managed closer captures its own policy/deadline/playback;
            # postcommit drain cannot rediscover the successor by resource name.
            def retire_previous() -> None:
                session.create_cleanup_task(
                    retired.close("forwarded"),
                    name=f"park-application-retirement:{id(retired):x}",
                )
            after_commit(retire_previous)
        session.create_task(application.run(), name="parking-start")
        return application


async def park_call(
    session: CallSession,
    configuration: Callable[[], ParkConfiguration[Application, Binding]],
    prepare: Callable[[], Awaitable[PreparedParkHandoff[Application, Binding]]],
    *,
    slot: str = "",
) -> Application:
    """Prepare cancellably, adopt once, then supervise the captured retirement."""
    if not session.live or session.state is not CallState.IN_CALL:
        raise ParkingError("Select an established conversation to park")
    control = session.control
    initial = configuration()
    prepared: PreparedParkHandoff[Application, Binding] | None = None
    try:
        prepared = await prepare()
        control.require_current()
        accepted = configuration()
        if accepted.lot is not initial.lot:
            raise ParkingError("The parking configuration changed before commit")

        def install(binding: Binding) -> Application:
            return commit_parking(
                session, accepted, slot=slot,
                parker=prepared.operator_endpoint_id,
                selection=prepared.departing_selection, binding=binding,
            )

        application = prepared.commit(install)
    except BaseException:
        if prepared is not None and not prepared.committed:
            await prepared.rollback()
        raise

    async def retire() -> None:
        try:
            await prepared.finish(application.display_name)
        except BaseException:
            if prepared.owns_committed_application():
                with SessionHandoff(session.state_runtime, session):
                    accepted.lot.release(application.parked)
                    receipt = application.commit_receipt
                    if receipt is not None:
                        receipt.terminate_if_current(TerminationIntent(
                            TerminalReason.ROUTE_FAILED, detail="parking_failed"
                        ))
            raise

    retirement = session.create_cleanup_task(
        retire(), name=f"park-retirement:{id(application.parked):x}"
    )
    await async_wait_for_owned_task(retirement)
    return application


@dataclass(frozen=True, slots=True)
class ParkingPickupReservation:
    """Restricted exact slot capability supplied to the common pickup owner."""

    claim: PickupClaim
    session: CallSession
    selection: DestinationSelection | None
    application: ParkingApplication

    @property
    def current(self) -> bool:
        """The lot alone decides whether this provisional claim is current."""
        return self.claim.current

    def commit(self) -> None:
        """Release only this reservation after common connection adoption."""
        self.claim.commit()

    def rollback(self) -> None:
        """Restore availability only for the exact unadopted claim."""
        self.claim.rollback()


def pickup_reservation(
    claim: PickupClaim, *, require_answered: bool = False
) -> ParkingPickupReservation:
    """Bind pickup to the parked attachment captured by the park commit."""
    parked = claim.parked
    application = parked.application
    if application is None or parked.session.control.application is not application:
        raise ParkingError("The parking application changed before pickup")
    if require_answered and not application.media_ready:
        from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError, PickupRefusal

        raise PickupError("The parked source has not answered", PickupRefusal.BUSY)
    return ParkingPickupReservation(claim, parked.session, parked.selection, application)


@dataclass(frozen=True, slots=True)
class ParkReturnRequest:
    """An exact parked application requesting the ordinary Plan executor."""

    application: ApplicationCommitReceipt
    claim: PickupClaim
    selection: DestinationSelection
    timeout: float | None

    @property
    def session(self) -> CallSession:
        return self.application.session

    def require_current(self) -> None:
        self.application.require_current()
        parked = self.claim.parked
        if (
            not self.claim.current
            or parked.session is not self.session
            or parked.application is not self.application.application
        ):
            raise OperationRevoked("The parking return claim has changed")



@dataclass(frozen=True, slots=True)
class ParkReturnRouteReceipt:
    """The actual route and task accepted by the forwarding owner."""

    session: CallSession
    operation: CallOperation
    task: asyncio.Task[TransferResult]
    endpoint_id: str = ""

    @property
    def current(self) -> bool:
        """A later route or task cannot inherit this return's deadline."""
        session = self.session
        registry = session.state_runtime
        task = registry.task_for(session.call_id, "forward") if registry is not None else None
        return bool(
            session.live and registry is not None
            and registry.get_session(session.call_id, generation=session.generation) is session
            and session.artifacts.route_token is self.operation
            and (task is self.task or task is None and self.task.done())
        )


class ParkReturnRouting(Protocol):
    """Injected routing entry; parking cannot discover a hidden HA callback."""

    async def __call__(self, request: ParkReturnRequest) -> ParkReturnRouteReceipt | None: ...


class ParkingReturn:
    """Own one timer's claim, route admission and exact return deadline."""

    def __init__(
        self, claim: PickupClaim, receipt: ApplicationCommitReceipt,
        routing: ParkReturnRouting,
    ) -> None:
        self._claim = claim
        self._receipt = receipt
        self._routing = routing

    async def redirect(self, destination: str, timeout: float | None) -> None:
        """Admit a return through Plan, then release only the adopted slot."""
        claim = self._claim
        parked = claim.parked
        session = parked.session
        selection = (
            parked.selection.redirected(destination) if parked.selection is not None
            else DestinationSelection(destination)
        )
        request = ParkReturnRequest(self._receipt, claim, selection, timeout)
        request.require_current()
        accepted = await self._routing(request)
        if accepted is None or not accepted.current or not claim.current:
            return
        claim.commit()
        registry = session.state_runtime
        if registry is None or not accepted.current:
            return

        def expired() -> None:
            if (
                not accepted.current or not accepted.task.done()
                or registry.resource_for(session.call_id, "deadline:phone_policy") is not None
                or registry.resource_for(session.call_id, "deadline:phone_policy_decision") is not None
            ):
                return
            if accepted.endpoint_id and session.participants.dest_endpoint_id != accepted.endpoint_id:
                return
            if has_ringing_destination(session) or session.phase in {
                SessionPhase.CALLING, SessionPhase.CONNECTING,
            }:
                registry.request_termination(
                    session.call_id,
                    TerminationIntent(TerminalReason.TIMEOUT, detail="parking_return_timeout"),
                    generation=session.generation,
                )

        if timeout is not None:
            deadline = CallDeadline(
                registry, session, f"parking_return:{session.call_id}", expired
            )
            deadline.arm(registry.clock, timeout)
