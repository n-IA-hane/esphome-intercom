# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Queue admission, FIFO and agent reservations without host or transport owners.

One coordinator arbitrates tickets across queues. The host supplies immutable
endpoint facts, time and observations; Call/Plan own the actual call attempts.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from enum import StrEnum
from dataclasses import dataclass, field, replace
from typing import Protocol, TypedDict
from uuid import uuid4

from ...core.clock import Timer
from ...core.transactions import after_commit, current_journal, on_rollback
from .policy import QUEUE_EXCLUSIONS, QueuePolicy

AGENT_STATES = frozenset({"available", "paused", "logged_out"})


class QueueAgentStatistics(TypedDict):
    """Validated operational intent and timestamps, independent of persistence."""

    consecutive_misses: int
    pause_reason: str
    last_answered: float | None
    last_ended: float | None


class QueueExitFields(TypedDict):
    reason: str
    outcome: str
    disposition: str
    destination: str


@dataclass(frozen=True, slots=True)
class QueueEndpoint:
    """The eligibility facts needed by the scheduler, without a driver handle."""

    online: bool
    dnd: bool
    active_call_id: str
    ringing: bool = False


class QueueEventKind(StrEnum):
    """The queue occurrences exposed through the existing HA event schema."""

    ENTERED = "entered"
    OFFER_STARTED = "offer_started"
    OFFER_ENDED = "offer_ended"
    ANSWERED = "answered"
    EXITED = "exited"
    AGENT_STATE_CHANGED = "agent_state_changed"
    POLICY_CHANGED = "policy_changed"


@dataclass(frozen=True, slots=True)
class QueueEvent:
    """An immutable application observation; the host renders public payloads."""

    event_type: QueueEventKind
    queue_id: str
    queue_name: str
    entry_id: str | None = None
    call_id: str | None = None
    generation: int | None = None
    endpoint_id: str | None = None
    attempt_id: str | None = None
    state: str | None = None
    previous_state: str | None = None
    reason: str | None = None
    outcome: str | None = None
    disposition: str | None = None
    destination: str | None = None
    wait_seconds: float | None = None
    talk_seconds: float | None = None


class QueuePorts(Protocol):
    """Only data, timers and observations cross the queue policy boundary."""

    def endpoint(self, endpoint_id: str) -> QueueEndpoint | None:
        """Capture current presence/DND/busy facts for one declared agent."""
        ...

    def normalize_identity(self, reference: str) -> str:
        """Normalize a configured alias using the host's catalog convention."""
        ...

    def time(self) -> float:
        """Read the monotonic clock used for queue residence and wrap-up."""
        ...

    def wall_time(self) -> float:
        """Read the timestamp used only for persisted operational history."""
        ...

    def schedule(self, delay: float, callback: Callable[[], None]) -> Timer | None:
        """Arrange a host timer when a running host loop is attached."""
        ...

    def emit(self, event: QueueEvent) -> None:
        """Deliver one immutable queue activity to the host observer."""
        ...

    def changed(self, *, persist: bool) -> None:
        """Notify projections and optionally persist the current intent."""
        ...


@dataclass(frozen=True, slots=True)
class QueueDefinition:
    queue_id: str
    name: str
    members: tuple[str, ...]
    extension: str = ""


@dataclass(frozen=True, slots=True)
class QueueExit:
    """Why an admission ends, independently of its destination's outcome."""

    cause: str
    disposition: str = "ended"
    destination: str = ""

    def event_fields(self) -> QueueExitFields:
        """Project the committed queue departure into its public activity fields."""
        return {"reason": self.cause,
                "outcome": "transferred" if self.cause == "queue_transfer" else self.cause.removeprefix("queue_"),
                "disposition": self.disposition, "destination": self.destination}


class QueueAdmissionRefused(ValueError):
    """Capacity or policy refused this admission with its exact fallback."""

    def __init__(self, rejection: QueueExit) -> None:
        super().__init__({"queue_disabled": "The queue is disabled",
                          "queue_join_empty": "The queue has no matching operators"}.get(
                              rejection.cause, "The queue is full"))
        self.rejection = rejection


@dataclass(slots=True, eq=False)
class QueueTicket:
    queue_id: str
    call_id: str
    generation: int
    enqueued: float
    deadline: float | None
    policy: QueuePolicy
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    reserved: tuple[str, ...] = ()
    closed: bool = False
    entry_id: str = field(default_factory=lambda: uuid4().hex)
    admitted: bool = True
    tried: set[str] = field(default_factory=set)
    offers: dict[str, tuple[str, float]] = field(default_factory=dict)
    connected_at: float | None = None
    completed: bool = False
    adopted_agent: str = ""
    forward_destination: str = ""
    exit: QueueExit | None = None
    exit_started: float | None = None
    source_endpoint_id: str = ""
    previous_queues: frozenset[str] = frozenset()
    open_level: int = 0

    def continue_to(self, destination: str) -> None:
        self.forward_destination = destination
        if self.exit is not None:
            self.exit = replace(self.exit, destination=destination)

    def wait_seconds(self, now: float) -> float:
        """Stop the wait before an exit announcement or a fallback rings."""
        end = self.exit_started if self.exit_started is not None else now
        return max(0, end - self.enqueued)


class QueueCoordinator:
    """The sole admission and shared agent-reservation authority."""

    def __init__(self, ports: QueuePorts) -> None:
        self._ports = ports
        self.clock = ports.time
        self.definitions: dict[str, QueueDefinition] = {}
        self.policies: dict[str, QueuePolicy] = {}
        self.agent_states: dict[str, dict[str, str]] = {}
        self.waiting: dict[str, deque[QueueTicket]] = {}
        self.staged_admissions: dict[str, QueueTicket] = {}
        self.reservations: dict[str, QueueTicket] = {}
        self.wrap_until: dict[str, float] = {}
        self.agent_stats: dict[str, dict[str, QueueAgentStatistics]] = {}
        self.round_robin: dict[str, str] = {}
        self.last_ended: dict[str, float] = {}
        self.conversations: dict[str, QueueTicket] = {}
        self._wrap_timer: Timer | None = None
        self.closed = False

    def replace_catalog(
        self, definitions: Mapping[str, QueueDefinition], policies: Mapping[str, QueuePolicy],
    ) -> None:
        """Apply resolved declarations while preserving each surviving agent's intent."""
        wanted, wanted_policies = dict(definitions), dict(policies)
        if wanted.keys() != wanted_policies.keys():
            raise ValueError("Every configured queue requires one explicit policy")
        previous, previous_policies = self.definitions, self.policies
        if wanted == previous and wanted_policies == previous_policies:
            return
        self.definitions, self.policies = wanted, wanted_policies
        self.agent_states = {
            key: {member: self.agent_states.get(key, {}).get(member, "available")
                  for member in definition.members}
            for key, definition in wanted.items()
        }
        affected = {key for key in previous.keys() | wanted.keys()
                    if previous.get(key) != wanted.get(key)
                    or previous_policies.get(key) != wanted_policies.get(key)}
        self._changed(queue_ids=affected, persist=True)

    def forget_accounts(self, endpoint_ids: set[str]) -> None:
        """Do not transfer an old agent's history or rotation to a reused login."""
        for identity in endpoint_ids:
            for rows in self.agent_stats.values():
                rows.pop(identity, None)
            self.last_ended.pop(identity, None)
            self.wrap_until.pop(identity, None)
        self.round_robin = {queue: agent for queue, agent in self.round_robin.items()
                            if agent not in endpoint_ids}
        self._schedule_wrap_expiry()
        self._changed(persist=True)

    def prepare_policy(self, reference: str, policy: QueuePolicy) -> tuple[QueueDefinition, QueuePolicy]:
        """Validate one catalog policy and resolve its complete agent order."""
        queue = self.resolve(reference)
        if queue is None:
            raise ValueError("Unknown queue; declare it on at least one phone first")
        if any(member not in queue.members for member in policy.agent_order):
            raise ValueError("Agent order must contain only configured queue members")
        if any(row.phone not in queue.members for row in policy.agent_levels):
            raise ValueError("Levels must contain only configured queue members")
        ordered = tuple(dict.fromkeys((*policy.agent_order, *queue.members)))
        return replace(queue, members=ordered), replace(policy, agent_order=ordered)

    def install_policy(self, queue: QueueDefinition, policy: QueuePolicy) -> None:
        """Publish the policy after the host has stored its declaration."""
        self.definitions[queue.queue_id] = queue
        self.policies[queue.queue_id] = policy
        self._event(QueueEventKind.POLICY_CHANGED, queue_id=queue.queue_id)
        self._changed(queue_ids={queue.queue_id}, persist=True)

    def resolve(self, ref: str) -> QueueDefinition | None:
        """Resolve one configured identity or alias without consulting presence."""
        key = str(ref or "").strip()
        for prefix in ("service:queue:", "queue:"):
            if key.startswith(prefix):
                key = key[len(prefix):]
                break
        direct = self.definitions.get(key)
        if direct is not None:
            return direct
        normalized = self._ports.normalize_identity(key)
        return next((queue for queue in self.definitions.values()
                     if normalized in {self._ports.normalize_identity(queue.name), self._ports.normalize_identity(queue.extension)}), None)

    def policy(self, ref: str) -> QueuePolicy:
        """Read the configured duration and fallback policy for a known queue."""
        queue = self.resolve(ref)
        if queue is None:
            raise ValueError("Unknown queue; declare it on at least one phone first")
        return self.policies[queue.queue_id]

    def set_agent_state(self, ref: str, endpoint_id: str, state: str, reason: str = "") -> None:
        """Set persistent operator intent and publish the resulting eligibility."""
        queue = self.resolve(ref)
        if queue is None or endpoint_id not in queue.members:
            raise ValueError("The phone does not declare this queue")
        if state not in AGENT_STATES:
            raise ValueError("Agent state must be available, paused or logged_out")
        if not isinstance(reason, str) or len(reason) > 256:
            raise ValueError("Pause reason must be at most 256 characters")
        previous = self.agent_states[queue.queue_id][endpoint_id]
        stats = self._stats(queue.queue_id, endpoint_id)
        if state == "available":
            stats["consecutive_misses"] = 0
        stats["pause_reason"] = reason if state == "paused" else ""
        self.agent_states[queue.queue_id][endpoint_id] = state
        self._event(QueueEventKind.AGENT_STATE_CHANGED, queue_id=queue.queue_id, endpoint_id=endpoint_id,
                    state=state, previous_state=previous, reason=stats["pause_reason"] or "manual")
        self._changed(queue_ids={queue.queue_id}, persist=True)

    def _queues_for_endpoints(self, *endpoint_ids: str) -> set[str]:
        """Project affected membership from the existing queue declarations."""
        identities = frozenset(identity for identity in endpoint_ids if identity)
        return {key for key, queue in self.definitions.items() if identities.intersection(queue.members)}

    def has_matching_agents(self, ref: str, mode: str, exclusions: tuple[str, ...], *,
                            exclude_endpoint_id: str = "", ticket: QueueTicket | None = None) -> bool:
        """Evaluate presence independently of who can receive this particular offer."""
        queue = self.resolve(ref)
        if queue is None:
            return False
        if mode == "always":
            return True
        ignored = {"logged_in": (), "online": ("paused", "offline"),
                   "ready": QUEUE_EXCLUSIONS}.get(mode, exclusions)
        return next(self._matching_members(queue, ignored, exclude_endpoint_id, ticket), None) is not None

    def _matching_members(self, queue: QueueDefinition, ignored: tuple[str, ...],
                          exclude_endpoint_id: str = "", ticket: QueueTicket | None = None) -> Iterator[str]:
        """Admission, continued waiting and offers differ only in which states exclude an agent."""
        now = self.clock()
        states = self.agent_states.get(queue.queue_id, {})
        for member in queue.members:
            state = states.get(member, "logged_out")
            if member == exclude_endpoint_id or state == "logged_out":
                continue
            if state == "paused" and "paused" in ignored:
                continue
            endpoint = self._ports.endpoint(member)
            if endpoint is None or ("offline" in ignored and not endpoint.online):
                continue
            if "dnd" in ignored and endpoint.dnd:
                continue
            if "wrap_up" in ignored and self.wrap_until.get(member, 0) > now:
                continue
            reserved = self.reservations.get(member)
            if reserved is not None and reserved is not ticket and "reserved" in ignored:
                continue
            # A waiting caller must not fail the test by ringing its own agent.
            if endpoint.active_call_id and (ticket is None or endpoint.active_call_id != ticket.call_id):
                ringing = endpoint.ringing or (reserved is not None and
                    any(agent == member for agent, _ in reserved.offers.values()))
                if ("ringing" if ringing else "busy") in ignored:
                    continue
            yield member

    def eligible(self, ref: str, *, call_id: str = "") -> tuple[str, ...]:
        """Return agents free of presence, intent, reservation, DND and wrap-up exclusions."""
        queue = self.resolve(ref)
        if queue is None or not self.policies[queue.queue_id].enabled:
            return ()
        return tuple(self._matching_members(queue, QUEUE_EXCLUSIONS))

    def waiting_tickets(self, queue_id: str) -> Iterator[QueueTicket]:
        """An exiting ticket still owns its handoff, but no longer occupies a place."""
        return (ticket for ticket in self.waiting.get(queue_id, ()) if ticket.exit is None)

    def record_exit(self, ticket: QueueTicket, cause: QueueExit) -> None:
        if ticket.closed or ticket.exit is not None:
            return
        ticket.exit = cause
        ticket.exit_started = self.clock()
        self._changed(queue_ids={ticket.queue_id})

    def admission_rejection(self, ref: str, *, retained_queue: str = "",
                            source_endpoint_id: str = "") -> QueueExit | None:
        """Return the same admission policy before routing and at commit."""
        queue = self.resolve(ref)
        if queue is None:
            raise ValueError("Unknown queue")
        if queue.queue_id == retained_queue:
            return None
        policy = self.policy(ref)
        if self.closed or not policy.enabled:
            return QueueExit("queue_disabled", "rejected", "" if self.closed else policy.fallback_for("queue_disabled"))
        pending = sum(1 for _ in self.waiting_tickets(queue.queue_id))
        held = sum(ticket.queue_id == queue.queue_id for ticket in self.staged_admissions.values())
        if pending + held >= policy.max_waiting:
            return QueueExit("queue_full", "rejected", policy.fallback_for("queue_full"))
        if not policy.join_wait and not self.has_matching_agents(
                ref, policy.join_when, policy.join_exclude, exclude_endpoint_id=source_endpoint_id):
            return QueueExit("queue_join_empty", "rejected", policy.fallback_for("queue_join_empty"))
        return None

    def enqueue(self, ref: str, call_id: str, generation: int, *, replacing: QueueTicket | None = None,
                source_endpoint_id: str = "") -> QueueTicket:
        """Admit one bounded waiting ticket or stage an exact queue-to-queue transfer."""
        queue = self.resolve(ref)
        if queue is None:
            raise ValueError("Unknown queue")
        policy = self.policy(ref)
        visited: frozenset[str] = frozenset()
        if replacing is not None:
            source_endpoint_id = replacing.source_endpoint_id
            if replacing.exit is not None:
                visited = replacing.previous_queues | {replacing.queue_id}
                if queue.queue_id in visited:
                    raise ValueError("A queue fallback cannot return to a previous queue")
        if rejection := self.admission_rejection(ref, source_endpoint_id=source_endpoint_id):
            raise QueueAdmissionRefused(rejection)
        existing = [ticket for rows in self.waiting.values() for ticket in rows if ticket.call_id == call_id]
        if replacing is not None and (replacing.closed or replacing not in existing
                or replacing.call_id != call_id or replacing.generation != generation
                or replacing.queue_id == queue.queue_id):
            raise ValueError("The queue transfer source changed")
        if any(ticket is not replacing for ticket in existing) or any(
                ticket.call_id == call_id for ticket in self.staged_admissions.values()):
            raise ValueError("The call already has a queue ticket")
        now = self.clock()
        ticket = QueueTicket(queue.queue_id, call_id, generation, now, now + policy.max_wait if policy.max_wait else None,
                             policy=policy, source_endpoint_id=source_endpoint_id, previous_queues=visited)
        if replacing is not None:
            ticket.admitted = False
            self.staged_admissions[ticket.entry_id] = ticket
            return ticket
        self.waiting.setdefault(queue.queue_id, deque()).append(ticket)
        def rollback_admission() -> None:
            waiting = self.waiting.get(ticket.queue_id)
            if waiting is not None and ticket in waiting:
                waiting.remove(ticket)
                if not waiting:
                    self.waiting.pop(ticket.queue_id)
            for member in ticket.reserved:
                if self.reservations.get(member) is ticket:
                    self.reservations.pop(member)
            ticket.reserved = ()
            ticket.closed = True
        on_rollback(rollback_admission)
        self._event(QueueEventKind.ENTERED, ticket)
        self._changed(queue_ids={queue.queue_id})
        return ticket

    def record_rejection(self, ref: str, call_id: str, generation: int, departure: QueueExit) -> None:
        """Observe a refused admission without creating a live ticket."""
        queue = self.resolve(ref)
        if queue is None:
            return
        now = self.clock()
        ticket = QueueTicket(queue.queue_id, call_id, generation, now, now,
                             policy=self.policy(queue.queue_id), closed=True, admitted=False)
        self._event(QueueEventKind.EXITED, ticket, **departure.event_fields(), wait_seconds=0)

    @contextmanager
    def transferring(self, previous: QueueTicket, target: str) -> Iterator[QueueTicket]:
        """Reserve capacity until the attachment commits, including staging failures."""
        ticket = self.prepare_transfer(previous, target)
        try:
            yield ticket
        finally:
            self.rollback_transfer(ticket)

    def prepare_transfer(self, replacing: QueueTicket, ref: str) -> QueueTicket:
        """Hold target capacity without changing the source admission."""
        return self.enqueue(ref, replacing.call_id, replacing.generation, replacing=replacing)

    def commit_transfer(self, previous: QueueTicket, prepared: QueueTicket, *, notify: bool = True) -> None:
        """Swap the admission in one synchronous section, before publishing it."""
        if (previous.closed or previous not in self.waiting.get(previous.queue_id, ())
                or self.staged_admissions.get(prepared.entry_id) is not prepared
                or prepared.closed or prepared.admitted or prepared.call_id != previous.call_id
                or prepared.generation != previous.generation or self.resolve(prepared.queue_id) is None
                or not self.policy(prepared.queue_id).enabled):
            raise ValueError("The queue transfer changed before commit")
        old = self.waiting[previous.queue_id]
        old_index, old_count = old.index(previous), len(old)
        reserved = previous.reserved
        target = self.waiting.get(prepared.queue_id)
        target_existed = target is not None
        if target is None:
            target = deque()
        initial = prepared.admitted, prepared.enqueued, prepared.deadline
        enqueued = self.clock()

        def restore() -> None:
            # Undo only this cutover. A reentrant successor may already own the
            # target ticket, queue slot or an agent reservation of its own.
            current_source = self.waiting.get(previous.queue_id)
            if (self.waiting.get(prepared.queue_id) is not target
                    or prepared not in target or prepared.closed or not prepared.admitted
                    or not previous.closed or previous in old
                    or self.staged_admissions.get(prepared.entry_id) is not None
                    or not (current_source is old
                        or current_source is None and old_count == 1 and not old)):
                return
            target.remove(prepared)
            if not target and not target_existed:
                self.waiting.pop(prepared.queue_id)
            old.insert(min(old_index, len(old)), previous)
            if current_source is None:
                self.waiting[previous.queue_id] = old
            for member in reserved:
                if self.reservations.get(member) is None:
                    self.reservations[member] = previous
            previous.reserved = tuple(member for member in reserved
                if self.reservations.get(member) is previous)
            previous.closed = False
            prepared.admitted, prepared.enqueued, prepared.deadline = initial
            self.staged_admissions[prepared.entry_id] = prepared

        on_rollback(restore)
        old.remove(previous)
        if not old:
            self.waiting.pop(previous.queue_id, None)
        for member in previous.reserved:
            if self.reservations.get(member) is previous:
                self.reservations.pop(member)
        previous.reserved = ()
        previous.closed = True
        prepared.admitted = True
        prepared.enqueued = enqueued
        prepared.deadline = prepared.enqueued + prepared.policy.max_wait if prepared.policy.max_wait else None
        self.staged_admissions.pop(prepared.entry_id)
        self.waiting[prepared.queue_id] = target
        target.append(prepared)
        if notify:
            after_commit(lambda: self.publish_transfer(previous, prepared))

    def publish_transfer(self, previous: QueueTicket, prepared: QueueTicket) -> None:
        """Observe the already committed admission replacement."""
        self.release_attempt(previous, notify=False)
        previous.changed.set()
        departure = previous.exit or QueueExit("queue_transfer", destination=f"queue:{prepared.queue_id}")
        previous.exit = QueueExit(departure.cause, "forwarded", departure.destination)
        self._event(QueueEventKind.EXITED, previous, **previous.exit.event_fields(),
                    wait_seconds=previous.wait_seconds(self.clock()))
        self._event(QueueEventKind.ENTERED, prepared)
        members = tuple(member for key in (previous.queue_id, prepared.queue_id)
                        if (queue := self.definitions.get(key)) is not None for member in queue.members)
        self._changed(queue_ids={previous.queue_id, prepared.queue_id} | self._queues_for_endpoints(*members))

    def rollback_transfer(self, prepared: QueueTicket) -> None:
        """Release only this still-staged admission."""
        if self.staged_admissions.get(prepared.entry_id) is prepared:
            self.staged_admissions.pop(prepared.entry_id)
            prepared.closed = True

    def _level_window(self, ticket: QueueTicket, members: tuple[str, ...],
                      policy: QueuePolicy) -> tuple[dict[str, int], int, float | None]:
        """Return the cumulative level and next opening on the admission clock."""
        if not policy.agent_levels or not (policy.escalate_after or policy.skip_empty_levels):
            return {}, ticket.open_level, None
        configured = {row.phone: row.level for row in policy.agent_levels}
        levels = {member: configured.get(member, 1) for member in members}
        order = sorted(set(levels.values()))
        if not order:
            return {}, ticket.open_level, None
        delay = policy.escalate_after
        elapsed = max(0.0, self.clock() - ticket.enqueued)
        index = min(int(elapsed / delay), len(order) - 1) if delay else 0
        index = max(index, sum(level <= ticket.open_level for level in order) - 1)
        deadline = (ticket.enqueued + delay * (index + 1)
                    if delay and index + 1 < len(order) else None)
        return levels, order[index], deadline

    def next_escalation(self, ticket: QueueTicket) -> float | None:
        queue = self.resolve(ticket.queue_id)
        if queue is None:
            return None
        return self._level_window(ticket, queue.members, self.policies[queue.queue_id])[2]

    def claim_turn(self, ticket: QueueTicket) -> tuple[str, ...]:
        """The FIFO head atomically reserves agents across all queues."""
        head = next(self.waiting_tickets(ticket.queue_id), None)
        definition = self.resolve(ticket.queue_id)
        if (ticket.closed or definition is None or head is not ticket
                or (ticket.deadline is not None and ticket.deadline <= self.clock())):
            return ()
        if ticket.reserved:
            return ticket.reserved
        members = self.eligible(ticket.queue_id, call_id=ticket.call_id)
        policy = self.policy(ticket.queue_id)
        order = tuple(dict.fromkeys((*policy.agent_order, *definition.members)))
        members = tuple(member for member in order if member in members and member != ticket.source_endpoint_id)
        levels, ticket.open_level, _ = self._level_window(ticket, definition.members, policy)
        if levels and members:
            if policy.skip_empty_levels:
                ticket.open_level = max(ticket.open_level, min(levels[member] for member in members))
            members = tuple(member for member in members if levels[member] <= ticket.open_level)
        if policy.strategy != "ring_all" and members:
            untried = tuple(member for member in members if member not in ticket.tried)
            if not untried:
                ticket.tried.clear()
                untried = members
            if policy.strategy == "round_robin":
                last = self.round_robin.get(ticket.queue_id)
                if last in order:
                    i = order.index(last) + 1
                    rotated = order[i:] + order[:i]
                    untried = tuple(member for member in rotated if member in untried)
            elif policy.strategy == "longest_idle":
                untried = tuple(sorted(untried, key=lambda member: self.last_ended.get(member, 0)))
            members = untried[:1]
        for member in members:
            self.reservations[member] = ticket
        ticket.reserved = members
        return members

    def begin_offer(self, ticket: QueueTicket, endpoint_id: str) -> str:
        """Attribute an offer only to the exact ticket reserving the agent."""
        if ticket.closed or self.reservations.get(endpoint_id) is not ticket:
            return ""
        for identity, (phone, _started) in ticket.offers.items():
            if phone == endpoint_id:
                return identity
        identity = uuid4().hex
        ticket.offers[identity] = (endpoint_id, self.clock())
        ticket.tried.add(endpoint_id)
        self.round_robin[ticket.queue_id] = endpoint_id
        self._event(QueueEventKind.OFFER_STARTED, ticket, endpoint_id=endpoint_id, attempt_id=identity)
        self._changed(queue_ids={ticket.queue_id}, persist=True)
        return identity

    def finish_offer(self, ticket: QueueTicket, endpoint_id: str, outcome: str, rang: bool, attempt_id: str, *, notify: bool = True) -> None:
        """Finish an exact offer and apply the configured no-answer policy."""
        offer = ticket.offers.get(attempt_id)
        if offer is None or offer[0] != endpoint_id:
            return
        if outcome != "cancelled" and (ticket.closed or self.reservations.get(endpoint_id) is not ticket):
            return
        ticket.offers.pop(attempt_id)
        stats = self._stats(ticket.queue_id, endpoint_id)
        if outcome == "in_call":
            stats["consecutive_misses"] = 0
        elif outcome == "timeout" and rang:
            stats["consecutive_misses"] += 1
            threshold = self.policies.get(ticket.queue_id, ticket.policy).auto_pause_after
            if (threshold and stats["consecutive_misses"] >= threshold
                    and self.agent_states.get(ticket.queue_id, {}).get(endpoint_id) == "available"):
                self.agent_states[ticket.queue_id][endpoint_id] = "paused"
                stats["pause_reason"] = "no_answer"
                self._event(QueueEventKind.AGENT_STATE_CHANGED, queue_id=ticket.queue_id, endpoint_id=endpoint_id,
                    state="paused", previous_state="available", reason="no_answer")
        self._event(QueueEventKind.OFFER_ENDED, ticket, endpoint_id=endpoint_id, attempt_id=attempt_id,
                    outcome=outcome, reason="no_answer" if outcome == "timeout" and rang else outcome)
        if notify:
            self._changed(queue_ids={ticket.queue_id}, persist=True)

    def release_attempt(self, ticket: QueueTicket, *, notify: bool = True) -> None:
        """Release the ticket's own offers and shared agent reservations."""
        affected = {ticket.queue_id} | self._queues_for_endpoints(*ticket.reserved)
        for identity, (member, _started) in tuple(ticket.offers.items()):
            self.finish_offer(ticket, member, "cancelled", False, identity, notify=False)
        for member in ticket.reserved:
            if self.reservations.get(member) is ticket:
                self.reservations.pop(member)
        ticket.reserved = ()
        if notify:
            self._changed(queue_ids=affected)

    def finish(self, ticket: QueueTicket, *, connected_endpoint: str = "", reason: str = "abandoned", queue_exit: QueueExit | None = None, notify: bool = True) -> None:
        """Finish this ticket once, preserving its actual exit disposition."""
        if ticket.closed:
            return
        affected = {ticket.queue_id} | self._queues_for_endpoints(*ticket.reserved, connected_endpoint)
        ticket.closed = True
        self.staged_admissions.pop(ticket.entry_id, None)
        pending = self.waiting.get(ticket.queue_id)
        if pending is not None and ticket in pending:
            pending.remove(ticket)
            if not pending:
                self.waiting.pop(ticket.queue_id, None)
        self.release_attempt(ticket, notify=False)
        if ticket.admitted and ticket.connected_at is None:
            ticket.exit = queue_exit or ticket.exit or QueueExit(reason)
            self._event(QueueEventKind.EXITED, ticket, **ticket.exit.event_fields(),
                        wait_seconds=ticket.wait_seconds(self.clock()))
        if connected_endpoint:
            self.start_wrap_up(ticket.queue_id, connected_endpoint, duration=ticket.policy.wrap_up, notify=False)
        if notify:
            self._changed(queue_ids=affected)

    def connected(self, ticket: QueueTicket, endpoint_id: str) -> None:
        """Observe the winning agent and release the completed waiting admission."""
        if ticket.closed or ticket.connected_at is not None:
            return
        affected = {ticket.queue_id} | self._queues_for_endpoints(*ticket.reserved, endpoint_id)
        for identity, (phone, _started) in tuple(ticket.offers.items()):
            if phone == endpoint_id:
                self.finish_offer(ticket, phone, "in_call", True, identity, notify=False)
        ticket.connected_at = self.clock()
        self.conversations[endpoint_id] = ticket
        stats = self._stats(ticket.queue_id, endpoint_id)
        stats["last_answered"] = self._ports.wall_time()
        stats["consecutive_misses"] = 0
        self._event(QueueEventKind.ANSWERED, ticket, endpoint_id=endpoint_id,
                    wait_seconds=max(0, ticket.connected_at - ticket.enqueued))
        self.finish(ticket, notify=False)
        self._changed(queue_ids=affected, persist=True)

    def complete_conversation(self, ticket: QueueTicket, endpoint_id: str, reason: str, *, notify: bool = True) -> None:
        """Observe a captured conversation end and start its configured wrap-up."""
        if ticket.completed or ticket.connected_at is None:
            return
        ticket.completed = True
        if self.conversations.get(endpoint_id) is ticket:
            self.conversations.pop(endpoint_id)
        self.last_ended[endpoint_id] = self._ports.wall_time()
        self._stats(ticket.queue_id, endpoint_id)["last_ended"] = self.last_ended[endpoint_id]
        self.start_wrap_up(ticket.queue_id, endpoint_id, duration=ticket.policy.wrap_up, notify=False)
        self._event(QueueEventKind.EXITED, ticket, endpoint_id=endpoint_id, outcome="completed", reason=reason,
                    disposition="completed", destination=endpoint_id,
                    wait_seconds=max(0, ticket.connected_at - ticket.enqueued),
                    talk_seconds=max(0, self.clock() - ticket.connected_at))
        if notify:
            self._changed(queue_ids={ticket.queue_id} | self._queues_for_endpoints(endpoint_id), persist=True)

    def start_wrap_up(self, queue_id: str, endpoint_id: str, *, duration: float | None = None, notify: bool = True) -> None:
        """Extend an agent's existing wrap-up using the admitted duration."""
        if duration is None:
            policy = self.policies.get(queue_id)
            if policy is None:
                return
            duration = policy.wrap_up
        if duration > 0 and not self.closed:
            self.wrap_until[endpoint_id] = max(self.wrap_until.get(endpoint_id, 0), self.clock() + duration)
            self._schedule_wrap_expiry()
            if notify:
                self._changed(queue_ids=self._queues_for_endpoints(endpoint_id))

    def _expire_wraps(self) -> None:
        self._wrap_timer = None
        now = self.clock()
        expired = [endpoint for endpoint, deadline in self.wrap_until.items() if deadline <= now]
        for endpoint in expired:
            self.wrap_until.pop(endpoint)
        if expired:
            self._changed(queue_ids=self._queues_for_endpoints(*expired))
        self._schedule_wrap_expiry()

    def endpoint_departed(self, endpoint_id: str, call_id: str, *, connected: bool) -> bool:
        """Observe an existing claim release, never infer connection from a ringing fork."""
        conversation = self.conversations.get(endpoint_id)
        if conversation is not None and conversation.call_id == call_id:
            self.complete_conversation(conversation, endpoint_id, "agent_leg_ended", notify=False)
        if conversation is None and not connected:
            return False
        self.last_ended[endpoint_id] = self._ports.wall_time()
        for queue_id in self._queues_for_endpoints(endpoint_id):
            self._stats(queue_id, endpoint_id)["last_ended"] = self.last_ended[endpoint_id]
        return True

    def _stats(self, queue_id: str, endpoint_id: str) -> QueueAgentStatistics:
        return self.agent_stats.setdefault(queue_id, {}).setdefault(endpoint_id, {
            "consecutive_misses": 0, "pause_reason": "", "last_answered": None, "last_ended": None,
        })

    def _event(
        self, kind: QueueEventKind, ticket: QueueTicket | None = None, *, queue_id: str = "",
        endpoint_id: str | None = None, attempt_id: str | None = None,
        state: str | None = None, previous_state: str | None = None,
        reason: str | None = None, outcome: str | None = None,
        disposition: str | None = None, destination: str | None = None,
        wait_seconds: float | None = None, talk_seconds: float | None = None,
    ) -> None:
        identity = ticket.queue_id if ticket is not None else queue_id
        definition = self.resolve(identity)
        event = QueueEvent(
            kind, identity, definition.name if definition else identity,
            ticket.entry_id if ticket else None, ticket.call_id if ticket else None,
            ticket.generation if ticket else None, endpoint_id, attempt_id, state,
            previous_state, reason, outcome, disposition, destination, wait_seconds, talk_seconds,
        )
        if current_journal() is not None:
            after_commit(lambda: self._ports.emit(event))
        else:
            # A completed Call still has a final queue occurrence. A task may
            # carry the installer's old rollback guard after that journal ends;
            # it must not suppress observations of this ticket's actual exit.
            self._ports.emit(event)

    def _schedule_wrap_expiry(self) -> None:
        if self._wrap_timer is not None:
            self._wrap_timer.cancel()
            self._wrap_timer = None
        if self.wrap_until and not self.closed:
            self._wrap_timer = self._ports.schedule(
                max(0, min(self.wrap_until.values()) - self.clock()), self._expire_wraps,
            )

    def _changed(self, *, queue_ids: set[str] | frozenset[str] | None = None, persist: bool = False) -> None:
        if queue_ids is not None and not queue_ids:
            return
        def publish() -> None:
            waiting = self.waiting.values() if queue_ids is None else (self.waiting.get(key, ()) for key in queue_ids)
            for tickets in waiting:
                for ticket in tickets:
                    ticket.changed.set()
            self._ports.changed(persist=persist)
        if current_journal() is not None:
            after_commit(publish)
        else:
            publish()

    def stop(self) -> None:
        """Withdraw admission and wake waiters before the host drains its Calls."""
        self.closed = True
        if self._wrap_timer is not None:
            self._wrap_timer.cancel()
            self._wrap_timer = None
        for tickets in self.waiting.values():
            for ticket in tickets:
                ticket.changed.set()
