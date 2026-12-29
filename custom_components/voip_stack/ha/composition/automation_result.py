"""Expose only the admitted party and the canonical outcome of an automation call."""

from homeassistant.exceptions import ServiceValidationError

from ...drivers.sip.dial_result import ReceivedFinalResponse
from ...pbx.call.causes import TerminalReason


class DestinationFailure(ServiceValidationError):
    """Preserve the action error while keeping a dial failure separate from its text."""

    def __init__(self, message, reason, *, outcome=None):
        super().__init__(message)
        self.reason = reason
        self.sip_status = outcome.status if isinstance(outcome, ReceivedFinalResponse) else None

    @classmethod
    def from_dial(cls, session, outcome, message):
        reason = outcome.terminal_reason or TerminalReason.CANCELLED
        # The account deadline owns the decision. Cancelling its pending
        # INVITE is cleanup, even if a late 200 arrives while closing it.
        if session.termination_intent is not None and reason is TerminalReason.CANCELLED:
            reason = session.termination_intent.reason
        return cls(message, reason, outcome=outcome)

    def result(self, session):
        status = {
            TerminalReason.BUSY: "busy",
            TerminalReason.DND: "busy",
            TerminalReason.DECLINED: "declined",
            TerminalReason.NO_ANSWER: "no_answer",
            TerminalReason.TIMEOUT: "unreachable",
            TerminalReason.UNAVAILABLE: "unreachable",
            TerminalReason.NOT_FOUND: "unreachable",
            TerminalReason.TRANSPORT_UNREACHABLE: "unreachable",
            TerminalReason.CANCELLED: "cancelled",
            TerminalReason.LOCAL_HANGUP: "cancelled",
            TerminalReason.REMOTE_HANGUP: "cancelled",
        }.get(self.reason, "failed")
        result = {"status": status, "reason": self.reason.value, "answered_by": "", "answer_type": ""}
        if self.sip_status is not None:
            result["sip_status"] = self.sip_status
        if session is not None:
            result.update(call_id=session.call_id, generation=session.generation)
        return result


def answered_result(call, session, runtime, participant):
    """A SIP answer on a trunk cannot identify a person or a carrier mailbox."""
    result = {"call_id": session.call_id, "generation": session.generation}
    if not call.data.get("return_result"):
        return result
    party = ""
    if session.route_kind == "voicemail":
        kind, party = "voicemail", session.callee
    elif participant.trunk_id:
        kind = "mobile" if participant.selection and participant.selection.configured_mobile else "trunk"
    else:
        kind = "extension"
        endpoint = runtime.endpoints.get(participant.endpoint_id)
        if endpoint is not None:
            party = endpoint.name
    result.update(status="answered", reason="", answer_type=kind, answered_by=party)
    return result
