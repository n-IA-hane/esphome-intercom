# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind one waiting call and its ticket to the shared queue coordinator."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

from ...core.transactions import preserve

from ...pbx.application import ApplicationCall
from .coordinator import QueueCoordinator, QueueExit, QueueTicket
from .policy import QueuePolicy


@dataclass(slots=True)
class QueueOffer:
    identity: str
    rang: bool
    settled: bool = False


@dataclass(slots=True)
class QueueOfferObserver:
    """Bind offer progress and a committed winner to one exact reserved ticket."""

    coordinator: QueueCoordinator
    ticket: QueueTicket
    _attempts: dict[str, QueueOffer] = field(default_factory=dict, init=False)

    @property
    def queue_id(self) -> str:
        return self.ticket.queue_id

    @property
    def endpoints(self) -> tuple[str, ...]:
        """Return the logical agents observed during this Dial attempt."""
        return tuple(self._attempts)

    def owns_reservation(self, endpoint_id: str) -> bool:
        return not self.ticket.closed and self.coordinator.reservations.get(endpoint_id) is self.ticket

    def started(self, endpoint_id: str, *, rang: bool) -> None:
        """Coalesce ringing updates from the contacts of one logical agent."""
        offer = self._attempts.get(endpoint_id)
        if offer is not None:
            offer.rang |= rang
            return
        identity = self.coordinator.begin_offer(self.ticket, endpoint_id)
        if identity:
            self._attempts[endpoint_id] = QueueOffer(identity, rang)

    def ended(self, endpoint_id: str, outcome: str) -> None:
        """Finish only the offer opened by this attempt."""
        offer = self._attempts.get(endpoint_id)
        if offer is not None and not offer.settled:
            self.coordinator.finish_offer(self.ticket, endpoint_id, outcome, offer.rang, offer.identity)
            offer.settled = True

    def adopted(self, endpoint_id: str) -> None:
        """Capture the winner in the same journal as its media adoption."""
        if self.coordinator.reservations.get(endpoint_id) is self.ticket and not self.ticket.closed:
            preserve(self.ticket, "adopted_agent")
            self.ticket.adopted_agent = endpoint_id


@dataclass(frozen=True, slots=True)
class QueueSnapshot:
    """The policy inputs captured for one waiting iteration."""

    policy: QueuePolicy
    name: str
    exists: bool
    closed: bool
    now: float
    deadline: float | None
    online_agents: bool
    join_allowed: bool = True
    join_deadline: float | None = None
    next_escalation: float | None = None
    position: int = 0
    queue_id: str = ""


@dataclass(slots=True)
class QueuePresence:
    """Keep the same absence deadline across ringing, cancellation and retries."""

    missing_since: float | None = None

    def deadline(self, state: QueueSnapshot) -> float | None:
        if state.online_agents:
            self.missing_since = None
            return None
        if self.missing_since is None:
            self.missing_since = state.now
        return self.missing_since + state.policy.no_agent_wait

    def ran_out_first(self, state: QueueSnapshot) -> bool:
        """An absence that ended before the total wait keeps its own destination."""
        return (self.missing_since is not None and state.deadline is not None
                and self.missing_since + state.policy.no_agent_wait < state.deadline)


@dataclass(frozen=True, slots=True)
class QueueDeparture:
    """The control and chosen agent captured before policy cleanup awaits."""

    agent: str
    destination: str
    observe_end: Callable[[Callable[[str], None]], None]


class QueueTicketLifecycle:
    """Own the admitted ticket, attempted agents, departure and post-call wrap-up."""

    def __init__(self, call: ApplicationCall, manager: QueueCoordinator, ticket: QueueTicket,
                 departure: Callable[[], QueueDeparture]) -> None:
        self.call = call
        self._capture = departure
        self.manager = manager
        self.ticket = ticket
        self._departure: QueueDeparture | None = None

    def position(self) -> int:
        """Read the current FIFO position without evaluating an offer."""
        waiting = self.manager.waiting_tickets(self.ticket.queue_id)
        return next((index for index, row in enumerate(waiting, 1) if row is self.ticket), 0)

    def snapshot(self) -> QueueSnapshot:
        manager, ticket = self.manager, self.ticket
        definition = manager.resolve(ticket.queue_id)
        policy = manager.policy(ticket.queue_id) if definition is not None else ticket.policy
        source = ticket.source_endpoint_id or self.call.facts.source_endpoint_id
        return QueueSnapshot(policy, definition.name if definition is not None else "",
            definition is not None, manager.closed, manager.clock(), ticket.deadline,
            manager.has_matching_agents(ticket.queue_id, policy.stay_when, policy.stay_exclude,
                                        exclude_endpoint_id=source, ticket=ticket),
            manager.has_matching_agents(ticket.queue_id, policy.join_when, policy.join_exclude,
                                        exclude_endpoint_id=source, ticket=ticket),
            ticket.enqueued + policy.join_wait, manager.next_escalation(ticket), self.position(), ticket.queue_id)

    def claim_turn(self) -> tuple[str, ...]:
        self.call.require_current()
        return self.manager.claim_turn(self.ticket)

    def release_attempt(self) -> None:
        self.manager.release_attempt(self.ticket)

    def notify(self) -> None:
        self.ticket.changed.set()

    async def wait_changed(self, timeout: float) -> None:
        self.call.require_current()
        changed = self.ticket.changed
        changed.clear()
        waiting = self.call.spawn(changed.wait(), name=f"queue-change:{self.ticket.entry_id}")
        try:
            await self.call.wait_operation(waiting, timeout=timeout)
        except TimeoutError:
            pass
        finally:
            if not waiting.done():
                waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)

    def record_exit(self, reason: str, destination: str) -> None:
        self.call.require_current()
        self.manager.record_exit(self.ticket, QueueExit(reason, destination=destination))

    def finish(self, reason: str | None = None) -> None:
        self.manager.finish(self.ticket, reason="abandoned" if reason is None else reason)

    def capture_departure(self) -> None:
        """Freeze the adopted agent and control before any retirement suspends."""
        if self._departure is None:
            self._departure = self._capture()

    def settle_departure(self) -> None:
        """Consume the exact handoff once and observe only its winning conversation."""
        departure, self._departure = self._departure, None
        if departure is None or self.ticket.closed:
            return
        if departure.agent:
            self.manager.connected(self.ticket, departure.agent)
            departure.observe_end(
                lambda reason: self.manager.complete_conversation(self.ticket, departure.agent, reason))
        else:
            cause = self.ticket.exit or QueueExit("transferred", destination=departure.destination)
            self.manager.finish(self.ticket, queue_exit=QueueExit(cause.cause, "forwarded", cause.destination))
