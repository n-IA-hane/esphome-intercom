# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""The active Dial's offers and its committed participation result.

A document response and a pickup are inputs to the existing Dial attempt.
They never infer a winner from a projected state or a dictionary. Selection
only reserves an offer; the topology owner subsequently reports the exact leg
which was adopted, after its media/signaling commit has succeeded.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Protocol, TypedDict, Unpack
import inspect
import logging

from .participations import OfferInventory, OfferedContact
from .dial_fork import DialForkController
from .live import LiveOffers
from .answer_gate import ForkAnswerGate, ExternalForkAnswer
from .offers import (
    RetireFork,
    DialCandidate,
    DialDisposition,
    DialOutcome,
    ForkAllResult,
    ForkResult,
    ForkRetirement,
    LegCloseMode,
)
from ..plan.ring_settings import ForkStrategy
from ..call.route_selection import DestinationSelection, RouteChoice
from ..call.phases import LegPhase
from ..call.activity import CallActivityKind
from ..call.causes import TerminalReason as TerminalReason
from ..call.session import CallLeg, CallSession, SessionHandoff
from ..call.claims import EndpointClaimReceipt
from ..call.operations import CallOperation, OperationRevoked
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.clock import Clock, EventLoopClock, wait_until

if TYPE_CHECKING:
    from .offers import IncomingPresentation
    from .forward_plan import ForwardPlan
    from ..call.media_capabilities import SourceMediaCapabilities
    from ..call.application_receipt import ApplicationCommitReceipt
    from ..call.control import CallControl
    from ..call.media import MediaLeg, MediaStreamOwner


_LOGGER = logging.getLogger(__name__)


class _RetirementOwner(Protocol):
    _retirement_request: DialRetirementRequest | None


@dataclass(frozen=True, slots=True, eq=False)
class DialRetirementRequest:
    """One exact Dial's permission to retire after its offer rights are revoked."""

    owner: _RetirementOwner
    operation: CallOperation

    @property
    def current(self) -> bool:
        """A revoked offer retains only this admitted retirement permission."""
        owner, session = self.owner, self.operation.session
        return (owner._retirement_request is self
            and session.live and not session.absorbed_into_call_id
            and session.state_runtime is not None
            and session.state_runtime.get_session(session.call_id,
                generation=session.generation) is session
            and session.control is self.operation.control
            and session.artifacts.dial_operation is self.operation
            and session.artifacts.dial_attempt is owner)


@dataclass(frozen=True, slots=True)
class DialAdoption:
    """A committed Dial winner remains valid only for the same membership and consumer."""

    session: CallSession
    payload: object
    leg: CallLeg
    control: CallControl = field(init=False)
    media: MediaLeg | None = field(init=False)
    audio: MediaStreamOwner | None = field(init=False)
    attachment: object | None = field(init=False)

    def __post_init__(self) -> None:
        media = self.leg.media
        object.__setattr__(self, "control", self.session.control)
        object.__setattr__(self, "media", media)
        object.__setattr__(self, "audio", media.audio if media is not None else None)
        object.__setattr__(self, "attachment", media.audio_attachment if media is not None else None)

    @property
    def current(self) -> bool:
        """Check the exact Call, control, participation and physical media owners."""
        session, leg, media = self.session, self.leg, self.leg.media
        registry = session.state_runtime
        return (registry is not None and session.live
                and registry.get_session(session.call_id, generation=session.generation) is session
                and session.control is self.control and session.legs.get(leg.leg_id) is leg
                and not leg.closed and media is self.media
                and (media is None or (media.audio is self.audio and media.audio_attachment is self.attachment)))

    def require_current(self) -> None:
        """Refuse publication for a replaced or retired winner."""
        if not self.current:
            raise OperationRevoked("The adopted participation has ended or changed")


class ForkLaunchOptions(TypedDict, total=False):
    strategy: ForkStrategy
    tier_strategies: Mapping[int, ForkStrategy | str] | None
    overall_timeout: float
    step_timeout: float | None
    clock: Clock | None
    before_timeout: Callable[[TerminalReason], Awaitable[None]] | None
    retire: RetireFork | None
    live: LiveOffers | None


class DialAttempt[OfferSet: OfferInventory = OfferInventory,
                  Contact: OfferedContact = OfferedContact](ForkAnswerGate):
    """Arbitrate candidate offers, pickup and committed adoptions for one Call."""

    def __init__(
        self, session: CallSession, *, offers: OfferSet, acceptance_limit: int | None = 1,
        on_adopt: Callable[[DialAdoption], None] | None = None,
        route_future: asyncio.Future[RouteChoice] | None = None,
        claims: tuple[EndpointClaimReceipt, ...] = (), attempts: list[Contact] | None = None,
        invite: object | None = None, on_leg_state: Callable[[Contact, str], None] | None = None,
        source_capabilities: SourceMediaCapabilities | None = None,
    ) -> None:
        super().__init__()
        self.attempts = attempts if attempts is not None else []
        self.invite = invite
        self.source_capabilities = source_capabilities
        self.on_leg_state = on_leg_state
        if acceptance_limit is not None and (isinstance(acceptance_limit, bool)
                or not isinstance(acceptance_limit, int) or acceptance_limit < 1):
            raise ValueError("Dial acceptance limit must be positive or unlimited")
        if any(claim.session is not session or not claim.current for claim in claims):
            raise RuntimeError("An offered account claim changed before Dial admission")
        self.session = session
        self.acceptance_limit = acceptance_limit
        self.on_adopt = on_adopt
        self.route_future = route_future
        self.expired = False
        self.operation = session.executor.admit("dial", scope="dial", replace=True)
        self.offers = offers
        offers.bind(self)
        self.commit_slot = asyncio.Lock()
        self.routing_request: ForwardPlan | None = None
        self.incoming_presentation: IncomingPresentation | None = None
        self.selected_payload: object | None = None
        self.selected_candidate: DialCandidate | None = None
        self.adoption: asyncio.Future[DialAdoption | None] = asyncio.get_running_loop().create_future()
        self.adoptions: dict[int, DialAdoption] = {}
        self._dynamic: set[asyncio.Task[DialOutcome]] = set()
        self._route_retirement: ForkRetirement | None = None
        self._retirement_request: DialRetirementRequest | None = None
        self._offered_accounts: set[str] = set()
        self._claims: dict[str, EndpointClaimReceipt] = {claim.endpoint_id: claim for claim in claims}
        self._resource = f"dial_attempt:{self.operation.operation_id}"
        session.artifacts.dial_attempt = self
        session.artifacts.dial_operation = self.operation
        session.add_resource(self._resource, self, self.close)

    @property
    def routing_current(self) -> bool:
        return (not self.closed and self.operation.current
            and self.session.artifacts.dial_attempt is self)

    def source_cancellation_admitted(self) -> bool:
        """A committed source cancellation reserves this Dial's remaining terminal inventory."""
        future = self.route_future
        return (self.session.artifacts.dial_operation is self.operation
            and self.session.control is self.operation.control
            and future is not None and future.done() and not future.cancelled()
            and future.exception() is None and future.result().action == "cancel")

    @property
    def accepting(self) -> bool:
        return (self.routing_current and not self.expired and (self.acceptance_limit is None
            or len(self.adoptions) < self.acceptance_limit))

    def expire(self) -> None:
        """Close answer admission while the retained route prepares its continuation."""
        self.expired = True

    @property
    def route_retirement(self) -> ForkRetirement | None:
        """Return this Dial's accepted route revocation and exact drain."""
        return self._route_retirement

    @property
    def retirement_requested(self) -> bool:
        """Report an exact retirement admission without reopening offer rights."""
        return self._retirement_request is not None and self._retirement_request.current

    def request_route_retirement(self) -> DialRetirementRequest:
        """Capture retirement permission before revoking this offer window."""
        from ...core.transactions import preserve

        if self._retirement_request is not None:
            if not self._retirement_request.current:
                raise OperationRevoked("The Dial retirement admission was replaced")
            return self._retirement_request
        self.operation.require_current()
        if not self.routing_current or self.adoptions:
            raise OperationRevoked("The Dial no longer owns an unaccepted route")
        preserve(self, "_retirement_request", "expired")
        request = DialRetirementRequest(self, self.operation)
        self._retirement_request = request
        self.expired = True
        self.operation.revoke()
        return request

    def owns_route_retirement(self, retirement: ForkRetirement) -> bool:
        """Recognize this receipt after close, unless any new Dial was admitted."""
        session = self.session
        return (self._route_retirement is retirement
            and session.live and not session.absorbed_into_call_id
            and session.state_runtime is not None
            and session.state_runtime.get_session(session.call_id,
                generation=session.generation) is session
            and session.control is self.operation.control
            and session.artifacts.dial_operation is self.operation
            and (session.artifacts.dial_attempt is self
                or session.artifacts.dial_attempt is None))

    def has_claim(self, endpoint_id: str) -> bool:
        return endpoint_id in self._claims

    def retain_claim(self, receipt: EndpointClaimReceipt) -> None:
        """Retain an exact admission in the enclosing publication transaction."""
        from ...core.transactions import preserve

        self.require_accepting()
        if receipt.session is not self.session or not receipt.current:
            raise RuntimeError("The offered account claim changed before Dial admission")
        preserve(self, "_claims")
        self._claims = {**self._claims, receipt.endpoint_id: receipt}

    def account_offered(self, endpoint_id: str) -> bool:
        """Publish the first launch to a claimed account and fence the branch before I/O."""
        from ...core.transactions import preserve

        if not self.accepting:
            return False
        claim = self._claims.get(endpoint_id)
        if claim is None:
            # Raw destinations have no receiving PBX account.
            return True
        if not claim.current:
            return False
        if claim.role == "source" or endpoint_id == self.session.participants.source_endpoint_id:
            return True
        if endpoint_id not in self._offered_accounts:
            preserve(self, "_offered_accounts")
            self._offered_accounts = self._offered_accounts | {endpoint_id}
            plan = self.routing_request
            group = plan.decision.entry if plan is not None and plan.decision.account is None else None
            self.session.record_activity(CallActivityKind.ACCOUNT_OFFERED, endpoint_id=endpoint_id,
                destination=group.display_name if group is not None and group.group is not None else "",
                called_extension=group.extension if group is not None and group.group is not None else "")
        return self.accepting and claim.current

    def offer_claim_replaced(self, endpoint_id: str) -> bool:
        """A newer positive admission cannot inherit an old offer's observation."""
        registry = self.session.state_runtime
        if registry is None:
            return False
        current = registry.endpoint_claim_receipt(self.session.call_id, endpoint_id)
        return current is not None and current is not self._claims.get(endpoint_id)

    def release_offered_claim(self, endpoint_id: str, *, retain_participant: bool = False) -> bool:
        """Release membership only for an account receipt admitted by this Dial."""
        claim = self._claims.get(endpoint_id)
        return claim is not None and claim.release_if_current(retain_participant=retain_participant)

    def retire_for_route(
        self, drain_workers: Callable[[], Awaitable[None]],
    ) -> ForkRetirement:
        """Revoke one offer window, then drain its captured owners separately.

        Account reservations remain held until their exact physical cleanup
        completes. A later claim admission replaces its receipt even before
        publishing a participant, so this drain cannot release that successor.
        """
        from ...core.transactions import preserve
        from ..call.participation import commit_leg_retirement

        if self._route_retirement is not None:
            return self._route_retirement
        if not self.retirement_requested:
            self.operation.require_current()
        if self.adoptions:
            raise RuntimeError("An adopted Dial cannot retire as an unaccepted route")
        session: CallSession = self.session
        registry = session.state_runtime
        if registry is None:
            raise OperationRevoked("The retiring Dial is detached from its Call runtime")
        participants: dict[int, CallLeg] = {}
        for attempt in self.attempts:
            leg = attempt.retirement.participant
            if leg is not None and session.legs.get(leg.leg_id) is leg:
                participants[id(leg)] = leg
        for controlled in self.offers.captured(session):
            participants[id(controlled)] = controlled
        claims = tuple(receipt for endpoint_id, receipt in self._claims.items()
            if receipt.current
            and not any(leg.endpoint_id == endpoint_id and id(leg) not in participants
                for leg in session.legs.values()))
        resources: list[tuple[str, CallLeg]] = []
        with SessionHandoff(registry, session):
            self.request_route_retirement()
            preserve(self, "expired", "closed")
            self.expired = True
            self.closed = True
            for leg in participants.values():
                name = f"retired_destination:{leg.leg_id}:{self.operation.operation_id}"
                registry.retire_leg(session.call_id, leg,
                    endpoint_id=leg.endpoint_id, generation=session.generation)
                commit_leg_retirement(registry, session, leg, leg,
                    name=name, closer=leg.close)
                resources.append((name, leg))
            for receipt in claims:
                if not registry.retire_endpoint_claim(receipt):
                    raise RuntimeError("The retiring Dial no longer owns its account claim")
            # Revocation is reversible with this synchronous publication. No
            # worker is cancelled and no physical cleanup starts before commit.

        self.fail_adoption()

        async def drain() -> None:
            errors: list[BaseException] = []
            dynamic = tuple(self._dynamic)
            for task in dynamic:
                if not task.done():
                    task.cancel()
            try:
                await drain_workers()
            except BaseException as error:
                errors.append(error)
            results = await asyncio.gather(*dynamic, return_exceptions=True)
            errors.extend(error for error in results
                if isinstance(error, BaseException) and not isinstance(error, asyncio.CancelledError))
            try:
                await self.close_offers()
            except BaseException as error:
                errors.append(error)
            for _name, leg in resources:
                try:
                    await leg.close(LegCloseMode.CANCEL_OR_BYE.value)
                except BaseException as error:
                    if not any(previous is error for previous in errors):
                        errors.append(error)
            if session.live and registry.get_session(session.call_id,
                    generation=session.generation) is session:
                with SessionHandoff(registry, session):
                    if not errors:
                        for name, leg in resources:
                            session.release_resource(name, value=leg)
                    for receipt in claims:
                        registry.release_endpoint_claim(session.call_id,
                            receipt.endpoint_id, receipt=receipt)
            if len(errors) == 1:
                raise errors[0]
            if errors:
                raise BaseExceptionGroup("Retired Dial cleanup failed", errors)

        self._route_retirement = ForkRetirement(session.create_cleanup_task(drain(),
            name=f"dial-retirement:{self.operation.operation_id}"))
        return self._route_retirement

    def require_accepting(self) -> None:
        if not self.accepting:
            raise RuntimeError("The Dial no longer accepts offers")

    def retire_for_application(self, receipt: ApplicationCommitReceipt, previous_control: CallControl, destination_id: str) -> bool:
        """Retire this exact offer window after replacement media commits.

        Signaling remains owned by the running fork; its CANCEL/BYE barrier
        must not delay the application's already committed answer or media.
        """
        from ...core.transactions import after_commit
        from ..call.session import SessionHandoff

        session = self.session
        route = session.artifacts.pending_route
        future = self.route_future
        if (receipt.session is not session or not receipt.current or receipt.media is None
                or self.operation.control is not previous_control
                or session.artifacts.dial_attempt is not self or future is None
                or route is None or route.future is not future):
            return False
        registry = session.state_runtime
        if registry is None:
            return False
        with SessionHandoff(registry, session):
            ended = {LegPhase.CLOSING, LegPhase.CLOSED}
            retired_endpoints = set()
            captured = (
                leg for attempt in self.attempts
                if (leg := attempt.retirement.participant) is not None
                and session.legs.get(leg.leg_id) is leg
            )
            for leg in (*captured, *self.offers.captured(session)):
                if self.offer_claim_replaced(leg.endpoint_id):
                    continue
                retired_endpoints.add(leg.endpoint_id)
                if leg.phase not in ended:
                    registry.retire_leg(session.call_id, leg,
                        endpoint_id=leg.endpoint_id, generation=session.generation)
            for endpoint_id in retired_endpoints:
                if not any(leg.endpoint_id == endpoint_id and leg.phase not in ended
                        for leg in session.legs.values()):
                    self.release_offered_claim(endpoint_id, retain_participant=True)
            route.withdraw()
            def retired() -> None:
                self.operation.revoke()
                if not future.done():
                    future.set_result(RouteChoice(action="forward",
                        selection=DestinationSelection(destination_id)))
            after_commit(retired)
        return True

    def bind_candidates[Payload](
        self, candidates: Iterable[DialCandidate], payloads: Mapping[str, Payload],
        commit: Callable[[Payload], bool | Awaitable[bool]] | None,
        owns: Callable[[Payload], bool],
    ) -> list[DialCandidate]:
        """Bind each concrete payload once to the shared adoption authority."""
        async def adopt_prepared(payload: Payload, action: Callable[[], Awaitable[bool]]) -> bool:
            return await self.commit_offer(payload, lambda _payload: action())

        admitted = []
        for candidate in candidates:
            payload = payloads.get(candidate.candidate_id)
            if payload is None:
                admitted.append(candidate)
                continue
            if commit is None:
                if candidate.adopt is None:
                    raise ValueError("A Dial offer requires a bound adoption operation")
                adopt = partial(adopt_prepared, payload, candidate.adopt)
            else:
                adopt = partial(self.commit_offer, payload, commit)
            admitted.append(replace(candidate, adopt=adopt, transferred=partial(owns, payload)))
        return admitted

    async def run_candidates[Payload](
        self, candidates: Iterable[DialCandidate], payloads: Mapping[str, Payload],
        commit: Callable[[Payload], bool | Awaitable[bool]] | None = None, *, strategy: ForkStrategy,
        tier_strategies: Mapping[int, ForkStrategy | str] | None, step_timeout: float | None,
        overall_timeout: float, transferred: Callable[[Payload], bool] | None = None,
    ) -> ForkResult | ForkAllResult:
        """Commit first-answer and multiple-answer forks through the same adoption gate."""
        admitted = self.bind_candidates(
            candidates, payloads, commit, self.owns_adoption if transferred is None else transferred,
        )
        self.session.state_changed()
        fork = DialForkController(self.session, admitted, strategy=strategy,
            tier_strategies=tier_strategies, step_timeout=step_timeout, overall_timeout=overall_timeout)

        def committed(candidate: DialCandidate, _outcome: DialOutcome) -> bool:
            return self.owns_adoption(payloads.get(candidate.candidate_id))

        if self.acceptance_limit == 1:
            return await fork.run(committed)
        return await fork.run_all(committed, limit=self.acceptance_limit)

    async def commit_offer[Payload](self, payload: Payload, commit: Callable[[Payload], bool | Awaitable[bool]]) -> bool:
        """One current ready offer may commit; all other offers remain owned."""
        async with self.commit_slot:
            if not self.accepting or self.owns_adoption(payload):
                return False
            self.operation.require_current()
            try:
                result = commit(payload)
                if inspect.isawaitable(result):
                    await result
            except BaseException as error:
                if not self.owns_adoption(payload):
                    raise
                # A cancelled waiter leaves an accepted connection's answer
                # with its Call. Only failures returned by the work belong here.
                waiter = asyncio.current_task()
                if not (isinstance(error, asyncio.CancelledError) and waiter is not None and waiter.cancelling()):
                    _LOGGER.exception("Dial postcommit work failed after its participation was adopted")
            return self.owns_adoption(payload)

    def owns_adoption(self, payload: object) -> bool:
        receipt = self.adoptions.get(id(payload))
        return receipt is not None and receipt.payload is payload

    def select(self, candidate: DialCandidate, payload: object) -> None:
        """Record arbitration, without claiming that media has connected yet."""
        self.require_accepting()
        self.selected_candidate = candidate
        self.selected_payload = payload

    def adopt(self, payload: object, leg: CallLeg, *, complete: bool = True, adoption: DialAdoption | None = None) -> DialAdoption:
        """Record ownership in the commit; notify waiters only after publication."""
        from ...core.transactions import after_commit, on_rollback, preserve

        with self.session.mutation_transaction():
            if (self.expired or self.owns_adoption(payload)
                    or (self.acceptance_limit is not None and len(self.adoptions) >= self.acceptance_limit)
                    or not self.session.live or self.session.artifacts.dial_attempt is not self
                    or leg is None or self.session.legs.get(leg.leg_id) is not leg or leg.closed
                    or getattr(payload, "endpoint_id", "") != leg.endpoint_id):
                raise RuntimeError("The selected Dial participation was not committed")
            receipt = adoption or DialAdoption(self.session, payload, leg)
            receipt.require_current()
            if receipt.session is not self.session or receipt.payload is not payload or receipt.leg is not leg:
                raise ValueError("The Dial receipt belongs to a different participation")
            preserve(self, "selected_payload", "selected_candidate")
            if self.acceptance_limit != 1:
                from ..call.phases import ParticipantExitScope
                self.session.set_leg_exit_scope(leg, ParticipantExitScope.PARTICIPANT)
            self.adoptions[id(payload)] = receipt
            def undo() -> None:
                if self.adoptions.get(id(payload)) is receipt:
                    self.adoptions.pop(id(payload))
            on_rollback(undo)
            if not self.adoption.done():
                self.selected_payload = payload
            offer = self.offers.for_payload(payload)
            ticket = self.current if self.current is not None and self.current.payload is payload else None

            def published() -> None:
                if self.adoptions.get(id(payload)) is not receipt:
                    return
                if not self.adoption.done():
                    self.adoption.set_result(receipt)
                if offer is not None:
                    offer.release_slot()
                if ticket is not None and ticket.settled is not None and not ticket.settled.done():
                    ticket.settled.set_result(True)
                if self.acceptance_limit is not None and len(self.adoptions) >= self.acceptance_limit:
                    self.operation.finish()
                if complete:
                    self.complete_adoption(payload)

            if self.on_adopt is not None:
                self.on_adopt(receipt)
            after_commit(published)
            return receipt

    def complete_adoption(self, payload: object) -> None:
        """Publish the command result after the adopted driver answered."""
        from ...core.transactions import after_commit
        receipt = self.adoptions.get(id(payload))
        if receipt is None:
            raise RuntimeError("The document was never adopted")
        receipt.require_current()
        offer = self.offers.for_payload(payload)
        if offer is not None:
            def completed() -> None:
                if not offer.completion.done():
                    offer.completion.set_result(receipt if receipt.current else None)
            after_commit(completed)

    def fail_adoption(self) -> None:
        if not self.adoption.done():
            self.adoption.set_result(None)
        self.operation.finish()

    def accept_committed(self, adoption: object) -> DialAdoption:
        """An incoming picker supplies the receipt of its own answer commit."""
        if not isinstance(adoption, DialAdoption):
            raise RuntimeError("The external Dial answer has no current commit receipt")
        if self.adoptions.get(id(adoption.payload)) is adoption:
            # The ingress published this exact adoption before answering. Its
            # later completion acknowledges that commit; it acquires no new
            # authority, even when a successor already owns the conversation.
            return adoption
        if self.adoption.done():
            raise RuntimeError("The external Dial answer has no current commit receipt")
        return self.adopt(adoption.payload, adoption.leg, adoption=adoption)

    async def offer(
        self,
        candidate: DialCandidate,
        payload: object,
        *,
        timeout: float | None = None,
    ) -> DialAdoption | None:
        """Admit a prepared picker through this Dial's existing arbiter.

        Both signaling drivers provide only prepare/dial/close. This one owner
        handles deadline, competing answers, cancellation and adopted cleanup.
        """
        ticket = None
        adopted = None
        task = None

        async def run() -> DialOutcome:
            outcome = await candidate.dial()
            if outcome.answered and candidate.confirm is not None:
                if not await candidate.confirm():
                    return DialOutcome(DialDisposition.CANCELLED)
            return outcome

        runtime = self.session.state_runtime
        clock = runtime.clock if runtime is not None else EventLoopClock()
        deadline = float("inf") if timeout is None else clock.time() + timeout

        async def wait(*waiters: asyncio.Task[DialOutcome] | asyncio.Future[bool] | asyncio.Future[DialAdoption | None]
                       ) -> set[asyncio.Task[DialOutcome] | asyncio.Future[bool] | asyncio.Future[DialAdoption | None]]:
            done, _ = await wait_until(waiters, deadline, clock=clock)
            if not done:
                raise TimeoutError
            return {waiter for waiter in waiters if waiter in done}

        try:
            self.require_accepting()
            task = self.operation.spawn(run(), name=candidate.candidate_id)
            self._dynamic.add(task)
            completed = await wait(task, self.adoption)
            if self.adoption in completed or not task.result().answered:
                return None
            self.require_accepting()
            ticket = self.submit(candidate.endpoint_id)
            ticket.payload = payload
            ticket.finish(True)
            await wait(ticket.selected)
            if not ticket.selected.result():
                return None
            if ticket.settled is not None:
                completed = await wait(ticket.settled, self.adoption)
                if ticket.settled in completed and not ticket.settled.result():
                    return None
            await wait(self.adoption)
            adopted = self.adoption.result()
            return adopted if adopted is not None and adopted.payload is payload and adopted.current else None
        finally:
            # Withdraw a queued answer before yielding to a potentially slow
            # transport drain. An already selected answer belongs to its arbiter.
            if ticket is not None and not ticket.accepted:
                ticket.finish(False)
            retirement = self.session.create_cleanup_task(
                self._retire_offer(candidate, payload, ticket, task),
                name=f"dial-offer-retirement:{candidate.candidate_id}",
            )
            await async_wait_for_cleanup(retirement)

    async def _retire_offer(
        self,
        candidate: DialCandidate,
        payload: object,
        ticket: ExternalForkAnswer | None,
        task: asyncio.Task[DialOutcome] | None,
    ) -> None:
        """Keep a selected participant with its arbiter until exact settlement."""
        if task is not None:
            self._dynamic.discard(task)
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if (ticket is not None and ticket.accepted and ticket.settled is not None
                and not ticket.settled.done() and not self.adoption.done() and self.session.live):
            # Selection transfers disposal to Dial while topology publication
            # is pending. Cancelling an individual command cannot withdraw
            # this accepted answer. Terminal revocation must still unblock the
            # drain before the Call waits for its ordinary operation tasks.
            termination = self.session.create_cleanup_task(
                self.session.termination_started.wait(),
                name=f"dial-offer-terminal:{candidate.candidate_id}",
            )
            try:
                await asyncio.wait(
                    (ticket.settled, self.adoption, termination),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                termination.cancel()
                await async_wait_for_cleanup(asyncio.gather(termination, return_exceptions=True))
        current = self.adoption.result() if self.adoption.done() and not self.adoption.cancelled() else None
        if current is None or current.payload is not payload:
            if ticket is not None:
                ticket.finish(False)
            await candidate.close(LegCloseMode.CANCEL_OR_BYE)

    def extension_candidate(self, candidate: DialCandidate, payload: object) -> DialCandidate:
        """Route each initial or late redirect answer through this Dial's commit slot."""
        async def dial() -> DialOutcome:
            outcome: DialOutcome | None = None

            async def observe_outcome() -> DialOutcome:
                nonlocal outcome
                outcome = await candidate.dial()
                return outcome

            receipt = await self.offer(replace(candidate, dial=observe_outcome), payload)
            if outcome is not None and not outcome.answered:
                return outcome
            return DialOutcome(DialDisposition.ANSWERED if receipt is not None
                               else DialDisposition.CANCELLED)

        return replace(candidate, dial=dial, confirm=None, adopt=None,
                       transferred=partial(self.owns_adoption, payload))

    async def extend[Payload](self, candidates: Iterable[DialCandidate], payloads: Mapping[str, Payload],
                              **launch_policy: Unpack[ForkLaunchOptions]) -> ForkResult:
        """Schedule redirected offers under this Dial's existing adoption gate.

        A redirect keeps the original routing authority. Its candidates can
        use additional Contact tiers, but their answers enter the same commit
        slot as the original contacts and a pickup; they never replace a
        transport by copying fields into an old candidate container.
        """
        admitted = []
        for candidate in candidates:
            payload = payloads.get(candidate.candidate_id)
            admitted.append(candidate if payload is None else self.extension_candidate(candidate, payload))
        return await DialForkController(self.session, admitted, **launch_policy).run(
            lambda candidate, _outcome: self.owns_adoption(payloads.get(candidate.candidate_id)))

    async def close_offers(self) -> None:
        """Stop accepting answers while keeping a selected topology receipt live."""
        await super().close()
        for offer in self.offers.active_offers():
            if not self.owns_adoption(offer.leg):
                await offer.close(LegCloseMode.ANSWERED_ELSEWHERE)

    async def close(self, _reason: str = "") -> None:
        if self._route_retirement is not None:
            await async_wait_for_cleanup(self._route_retirement.drain)
            if self.session.artifacts.dial_attempt is self:
                self.session.artifacts.dial_attempt = None
            return
        self.fail_adoption()
        await self.close_offers()
        # A committed answer can fail while its call-owned signaling task is
        # finishing. Termination still completes that document's command; it
        # must not leave the HA service waiting on an abandoned future.
        for offer in self.offers.active_offers():
            receipt = self.adoptions.get(id(offer.leg))
            if (not offer.completion.done() and receipt is not None
                    and not receipt.current):
                offer.completion.set_result(None)
        tasks = tuple(self._dynamic)
        for task in tasks:
            task.cancel()
        if tasks:
            await async_wait_for_cleanup(asyncio.gather(*tasks, return_exceptions=True))
        if self.session.artifacts.dial_attempt is self:
            self.session.artifacts.dial_attempt = None

