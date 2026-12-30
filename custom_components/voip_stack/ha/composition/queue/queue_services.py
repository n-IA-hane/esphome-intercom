# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bound queue-ticket operations and common Dial composition for HA."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from ....pbx.plan.directory import GroupDestination, GroupKind
from ....pbx.plan.directory import DirectoryService
from ...runtime.entry import get_queue_manager
from ....apps.queue.entry import QueueEntry
from ....apps.queue.ticket import QueueDeparture, QueuePresence, QueueSnapshot, QueueTicketLifecycle
from ....core.clock import wait_until
from ....pbx.call.session import CleanupStage
from ....pbx.call.application import AudioStream
from ....pbx.call.snapshots import CallPrecondition
from ....core.trace import trace_call
from ...runtime.queues import QueueRouteRequest

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ....pbx.application import ApplicationCall
    from ....pbx.plan.plan import ApplicationContinuation, ApplicationRequest
    from ...media.local_application import LocalCallApplication
    from ....apps.queue.coordinator import QueueCoordinator, QueueTicket
    from ....pbx.call.session import CallSession
    from ...runtime.queues import QueueRouting

_LOGGER = logging.getLogger(__name__)
_QUEUE_CAUSE_TEXT = {
    "queue_removed": "queue was removed",
    "queue_disabled": "queue is disabled",
    "queue_timeout": "maximum waiting time expired",
    "queue_no_agents": "no agents are available",
    "queue_full": "queue capacity reached",
    "queue_join_empty": "no agents meet the entry condition",
    "queue_key": "caller selected the exit key",
}


def queue_cause_text(reason: str) -> str:
    return _QUEUE_CAUSE_TEXT.get(reason, reason)


def prepare_queue_admission(hass: HomeAssistant, request: ApplicationRequest[object, object, LocalCallApplication]) -> ApplicationContinuation | None:
    """Inspect the admitted queue before the retained participation is touched."""
    from ....pbx.call.causes import TerminalReason
    from ....pbx.plan.errors import PlanAdmissionError
    from ....pbx.call.route_selection import DestinationSelection
    from ....pbx.plan.plan import ApplicationContinuation

    session = request.session
    if session is None:
        raise PlanAdmissionError(TerminalReason.UNAVAILABLE, "The queue requires an existing call")
    target = request.decision.entry
    entry = QueueEntry.resolve(get_queue_manager(hass), target.service_identity(DirectoryService.QUEUE) if target else "",
        session.call_id, session.generation, request.source_endpoint_id or session.participants.source_endpoint_id)
    if entry is None:
        raise PlanAdmissionError(TerminalReason.NOT_FOUND,
            "The selected queue no longer exists", code="queue_removed")
    previous = request.previous.ref if request.previous is not None else None
    rejection = entry.preflight(
        retained_queue=previous.identity if previous is not None and previous.kind == "queue" else "")
    if rejection is None:
        return None
    if not rejection.destination:
        raise PlanAdmissionError(TerminalReason.BUSY,
            queue_cause_text(rejection.cause), code=rejection.cause)
    return ApplicationContinuation(DestinationSelection.configured(rejection.destination,
        queue_id=entry.queue.queue_id, queue_exit_reason=rejection.cause))


class QueueServices(QueueTicketLifecycle):
    """Supply HA media, Dial composition and trace output to the ticket owner."""

    def __init__(self, call: ApplicationCall, hass: HomeAssistant, session: CallSession,
                 manager: QueueCoordinator, ticket: QueueTicket, routing: QueueRouting,
                 ringing_timeout: float | None) -> None:
        super().__init__(call, manager, ticket, self._departing_conversation)
        self._hass, self._session = hass, session
        self._routing, self._ringing_timeout = routing, ringing_timeout

    def _departing_conversation(self) -> QueueDeparture:
        session, ticket = self._session, self.ticket
        control = session.control
        winner = ticket.adopted_agent

        def observe_end(callback):
            if not session.live or session.control is not control:
                callback("forwarded")
                return
            session.state_runtime.own_resource(session.call_id,
                f"queue_conversation:{ticket.queue_id}:{ticket.entry_id}:{session.call_id}",
                winner, callback, stage=CleanupStage.OBSERVER, generation=session.generation)

        return QueueDeparture(winner, ticket.forward_destination, observe_end)

    def audio(self, state: QueueSnapshot) -> AudioStream:
        from ...media.announcement_media import async_audio_stream
        from .prompts import waiting_audio
        if state.policy.use_waiting_tone or state.policy.has_waiting_prompts:
            return waiting_audio(self._hass, state.policy, state.name,
                self.position, self._session.state_runtime.clock, self.ticket.enqueued)
        return async_audio_stream(self._hass, state.policy.hold_media, repeat=True)

    async def announce(self, event: str, *, remaining: float | None = None) -> None:
        from .prompts import announce
        queue = self.manager.resolve(self.ticket.queue_id)
        policy = self.manager.policy(queue.queue_id) if queue is not None else self.ticket.policy
        await announce(self.call, self._hass, policy, event, queue.name if queue else "", self.position(), remaining)

    @staticmethod
    def audio_unavailable(error: Exception) -> None:
        _LOGGER.warning("Queue hold audio is unavailable; retaining the caller in silence: %s", error)

    async def ring(self, members: tuple[str, ...], *, remaining: float | None, ring_timeout: float | None,
                   presence: QueuePresence, interrupt: asyncio.Task[bool] | None = None) -> bool:
        from ...configuration.duration_policy import resolve_service_timeout
        from ....pbx.plan.routing import RouteAction, RouteDecision
        from ....pbx.plan.ringing_policy import resolve_ringing_timeout, cap_ringing_timeout
        from ....pbx.plan.roster import RosterEntry
        from ...runtime.entry import require_runtime_data
        self.call.require_current()
        manager, ticket, session = self.manager, self.ticket, self._session
        definition = manager.resolve(ticket.queue_id)
        if definition is None:
            return True
        if tuple(members) != ticket.reserved:
            raise RuntimeError("The queue attempt no longer owns these candidates")
        runtime = require_runtime_data(self._hass)
        endpoints = [runtime.endpoints.get(identity) for identity in members]
        entry = RosterEntry(id=f"queue-attempt:{definition.queue_id}", name=definition.name,
            ha_bridge=True, group=GroupDestination(GroupKind.RING,
                tuple(endpoint.username for endpoint in endpoints if endpoint)),
            metadata={"ring_policy": {"step_timeout": resolve_service_timeout(self._hass, "contact_step_timeout")}})
        decision = RouteDecision(RouteAction.GROUP, target=definition.name, entry=entry)
        budget = resolve_ringing_timeout(runtime.transport_config,
            override=self._ringing_timeout if self._ringing_timeout is not None else ring_timeout)
        admitted = await self._routing(QueueRouteRequest(
            session, manager, ticket, tuple(members), decision,
            cap_ringing_timeout(budget, remaining), CallPrecondition.capture(session),
        ))
        while (not admitted.task.done() and not ticket.closed and not ticket.adopted_agent
               and admitted.operation is not None and admitted.operation.current):
            ticket.changed.clear()
            state = self.snapshot()
            deadline = presence.deadline(state)
            if (not state.exists or not state.policy.enabled or state.closed
                    or deadline is not None and state.now >= deadline
                    or interrupt is not None and interrupt.done() and not interrupt.cancelled() and interrupt.result()):
                # Only this still-pending attempt can be cancelled. Drain the
                # normal resume barrier before rechecking the caller's policy.
                admitted.task.cancel()
                await asyncio.gather(admitted.task, return_exceptions=True)
                return True
            changed = session.create_task(ticket.changed.wait(), name="queue-offer-change")
            try:
                waiters = [admitted.task, changed]
                if interrupt is not None and not interrupt.done():
                    waiters.append(interrupt)
                await wait_until(waiters, deadline if deadline is not None else float("inf"),
                                 clock=session.state_runtime.clock)
            finally:
                if not changed.done():
                    changed.cancel()
                await asyncio.gather(changed, return_exceptions=True)
        await asyncio.shield(admitted.task)
        return False

    def record_exit(self, reason: str, destination: str) -> None:
        super().record_exit(reason, destination)
        description = queue_cause_text(reason)
        if destination:
            trace_call(_LOGGER, self._session.call_id,
                "Queue %s selects fallback %s: %s (reason=%s)",
                self._session.callee, destination, description, reason)
        else:
            trace_call(_LOGGER, self._session.call_id,
                "Queue %s has no fallback: %s (reason=%s); ending the call",
                self._session.callee, description, reason)
