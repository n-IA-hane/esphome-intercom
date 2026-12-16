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
from ....apps.queue.ticket import QueueDeparture, QueueTicketLifecycle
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
        session.call_id, session.generation)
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
    return ApplicationContinuation(DestinationSelection.configured(rejection.destination))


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

    def audio(self, reference: str) -> AudioStream:
        from ...media.announcement_media import async_audio_stream
        return async_audio_stream(self._hass, reference)

    @staticmethod
    def audio_unavailable(error: Exception) -> None:
        _LOGGER.warning("Queue hold audio is unavailable; retaining the caller in silence: %s", error)

    async def ring(self, members: tuple[str, ...], *, remaining: float | None, ring_timeout: float | None) -> None:
        from ...configuration.duration_policy import resolve_service_timeout
        from ....pbx.plan.routing import RouteAction, RouteDecision
        from ....pbx.plan.ringing_policy import resolve_ringing_timeout, cap_ringing_timeout
        from ....pbx.plan.roster import RosterEntry
        from ...runtime.entry import require_runtime_data
        self.call.require_current()
        manager, ticket, session = self.manager, self.ticket, self._session
        definition = manager.resolve(ticket.queue_id)
        if definition is None:
            return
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
        await asyncio.shield(admitted.task)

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
