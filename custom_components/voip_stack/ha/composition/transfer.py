# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate a planned blind transfer to the already composed forward owner."""

from dataclasses import dataclass

from ...pbx.dial.forward_plan import ForwardAdmission, ForwardRequest
from ...pbx.bridge.membership import MembershipChange
from ...pbx.call.causes import TerminalReason
from ...pbx.plan.errors import PlanAdmissionError
from ...pbx.call.route_receipt import ForwardAdmissionReceipt
from ...pbx.call.route_selection import DestinationSelection


@dataclass(frozen=True, slots=True)
class BlindTransferRoute:
    """Retain the same source participation from membership through route admission."""

    admission: ForwardAdmission[MembershipChange]

    async def __call__(
        self, membership: MembershipChange, selection: DestinationSelection,
    ) -> ForwardAdmissionReceipt:
        """Submit the exact selected caller without rediscovering a route or driver."""
        session = membership.session
        if not self.admission.owns(session):
            raise PlanAdmissionError(TerminalReason.UNAVAILABLE,
                "The transfer routing runtime changed", code="routing_owner_changed")
        membership.validate()
        return await self.admission.admit(ForwardRequest(
            call_id=session.call_id, selection=selection, on_failure="resume",
            expected_state=session.state, expected_sequence=0, initial_selection=False,
            trunk_id="", precondition=None, control_endpoint_id=membership.endpoint_id,
            resolved_decision=None, ring_timeout=None, queue_offer=None,
            source_driver=membership.source_driver, membership_change=membership, source_authority=membership.source_authority,
        ))
