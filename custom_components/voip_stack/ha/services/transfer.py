# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate an authorized Home Assistant transfer command to PBX operations."""

from __future__ import annotations

from dataclasses import dataclass

from ...pbx.bridge.participation import select_participant
from ...pbx.call.causes import TerminalReason
from ...pbx.call.command_occurrence import CallCommandOccurrence
from ...pbx.transfer import TransferOutcome, attended_transfer, blind_transfer


@dataclass(frozen=True, slots=True)
class CallTransferRequest:
    call_id: str
    destination: str
    replaces_call_id: str = ""
    endpoint_id: str = ""
    occurrence: CallCommandOccurrence | None = None


async def async_transfer_call(runtime, request: CallTransferRequest, *, hass=None):
    """Use the selected permanent participation; the PBX owns both semantics."""
    calls = runtime.sip
    session = calls.control_session(request.call_id) if calls is not None else None
    if session is None or not session.live:
        return TransferOutcome(False, TerminalReason.NOT_FOUND, detail="call_not_found")
    operator = select_participant(session, endpoint_id=request.endpoint_id)
    if request.replaces_call_id:
        consultation = calls.control_session(request.replaces_call_id)
        if consultation is None or not consultation.live:
            return TransferOutcome(False, TerminalReason.NOT_FOUND, detail="replacement_not_found")
        return await attended_transfer(session, operator, consultation,
            authorize=request.occurrence.require_current if request.occurrence is not None else None)
    return await blind_transfer(session, operator, request.destination,
        routing=runtime.blind_transfer_route, selection=operator.selection, source_authority=request.occurrence)
