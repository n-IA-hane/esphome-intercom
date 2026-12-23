# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admit the queue's reserved participants through the common Plan route."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ....apps.queue.ticket import QueueOfferObserver
from ...runtime.queues import QueueRouteRequest

if TYPE_CHECKING:
    from ....pbx.dial.forward_plan import ForwardAdmission
    from ....pbx.call.route_receipt import ForwardAdmissionReceipt


@dataclass(frozen=True, slots=True)
class QueueRoute:
    """HA composition of queue candidates with the same Plan used by forwards."""

    admission: ForwardAdmission

    async def __call__(self, request: QueueRouteRequest) -> ForwardAdmissionReceipt:
        """Verify exact admission before submitting this queue's existing offers."""
        from ....pbx.dial.forward_plan import ForwardRequest
        from ....pbx.call.operations import OperationRevoked
        from ....pbx.call.route_selection import DestinationSelection

        session, manager, ticket = request.session, request.manager, request.ticket
        if (not self.admission.owns(session)
                or ticket.closed or ticket.call_id != session.call_id
                or ticket.generation != session.generation or ticket.reserved != request.members
                or any(manager.reservations.get(member) is not ticket for member in request.members)):
            raise OperationRevoked("The queue attempt no longer owns this Call or its candidates")
        return await self.admission.admit(ForwardRequest(
            call_id=session.call_id,
            selection=DestinationSelection.configured(request.decision.target, queue_id=ticket.queue_id),
            on_failure="resume", expected_state="", expected_sequence=0,
            initial_selection=False, trunk_id="", precondition=request.precondition,
            control_endpoint_id="", resolved_decision=request.decision,
            ring_timeout=request.ring_timeout, queue_offer=QueueOfferObserver(manager, ticket),
        ))
