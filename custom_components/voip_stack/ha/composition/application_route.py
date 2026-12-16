# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind an application capability to the existing common route admission."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...pbx.call.application_receipt import ApplicationCommitReceipt
from ...pbx.call.operations import OperationRevoked
from ...pbx.call.route_receipt import ForwardAdmissionReceipt
from ...pbx.call.route_selection import DestinationSelection

if TYPE_CHECKING:
    from ...pbx.dial.forward_plan import ForwardAdmission


@dataclass(frozen=True, slots=True)
class ApplicationRoute:
    """Keep the composed runtime and accept only the captured live attachment."""

    admission: ForwardAdmission

    async def forward(self, receipt: ApplicationCommitReceipt, selection: DestinationSelection, *,
                      on_failure: str, trunk_id: str,
                      ringing_timeout: float | None) -> ForwardAdmissionReceipt:
        from ...pbx.dial.forward_plan import ForwardRequest

        receipt.require_current()
        session = receipt.session
        if not self.admission.owns(session):
            raise OperationRevoked("The application's routing runtime changed")
        # Admission captures this exact Call/control synchronously, before any
        # source acquisition awaits. Its owner retains all later re-admission
        # and cancellation; this adapter only returns that owner's receipt.
        return await self.admission.admit(ForwardRequest(
            call_id=session.call_id, selection=selection, on_failure=on_failure,
            expected_state="", expected_sequence=0, initial_selection=False,
            trunk_id=trunk_id, precondition=None, control_endpoint_id="",
            resolved_decision=None, ring_timeout=ringing_timeout, queue_offer=None,
            source_authority=receipt,
        ))
