# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Compose the pickup request port with the integration's existing Plan owner."""

from __future__ import annotations

from dataclasses import dataclass

from custom_components.voip_stack.pbx.dial.forward_plan import ForwardAdmission, ForwardRequest
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError
from custom_components.voip_stack.pbx.pickup import PickupRouteRequest
from custom_components.voip_stack.pbx.call.route_receipt import ForwardAdmissionReceipt
from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.pbx.plan.roster import RosterEntry


@dataclass(frozen=True, slots=True)
class PickupRoute:
    """Translate a PBX pickup request without a private forwarding argument."""

    admission: ForwardAdmission

    async def __call__(
        self, request: PickupRouteRequest
    ) -> ForwardAdmissionReceipt:
        """Return the exact admission from the existing forwarding operation."""
        if not self.admission.owns(request.session):
            raise PickupError("The pickup routing runtime changed")
        request.admission.require_current(self.admission.registry, request.session)
        choice = request.admission.browser_choice
        decision = None
        if choice is not None:
            decision = RouteDecision(
                RouteAction.ANSWER_HA,
                target=request.destination,
                entry=RosterEntry(
                    request.destination,
                    metadata={"local_ha": True, "endpoint_id": choice.endpoint_id},
                ),
            )
        forward = ForwardRequest(
            call_id=request.session.call_id,
            selection=request.selection
            or DestinationSelection(request.destination),
            on_failure="resume",
            expected_state="",
            expected_sequence=0,
            initial_selection=False,
            trunk_id="",
            precondition=request.precondition,
            control_endpoint_id="",
            resolved_decision=decision,
            ring_timeout=request.timeout,
            queue_offer=None,
            pickup_claim=request.admission,
        )
        return await request.run_admission(self.admission.admit(forward))
