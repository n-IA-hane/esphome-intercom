# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP evidence carried by a single failed destination across Dial arbitration."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ...pbx.dial.offers import CommandDialOutcome, DialDisposition, DialOutcome
from ...pbx.call.causes import TerminalReason
from .termination import SipResponseObservation, SipTerminalResponse


@dataclass(frozen=True, slots=True, kw_only=True)
class SipDialResponse(DialOutcome):
    """A SIP response selected or received by this signaling adapter."""

    status: int
    response_reason: str

    def __post_init__(self) -> None:
        super(SipDialResponse, self).__post_init__()
        if not 300 <= self.status <= 699:
            raise ValueError("A Dial failure requires a final failure response")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReceivedFinalResponse(SipDialResponse):
    """A received final status and phrase; aggregate and synthetic failures do not qualify."""

    def prepare_observation(self, session):
        """Keep the received wire response when the source has no signaling work."""
        from .termination import SipTerminationPreparation

        return SipTerminationPreparation(session, session.control, (), (), received=(self.observation,))

    @property
    def observation(self) -> SipResponseObservation:
        """Expose the original response even when the calling leg uses another technology."""
        return SipResponseObservation(self.status, self.response_reason)

def dial_response(outcome: DialOutcome | None) -> SipTerminalResponse | None:
    """Recover only an actual destination response or an explicit response selection."""
    if isinstance(outcome, SipDialResponse):
        return SipTerminalResponse(outcome.status, outcome.response_reason)
    if isinstance(outcome, CommandDialOutcome) and 300 <= outcome.choice.status <= 699:
        return SipTerminalResponse(outcome.choice.status, "")
    return None



def rejected_redirect_target(decision) -> SipDialResponse:
    """Preserve the accepted local status and the public redirect reply phrase."""
    from .admission import route_refusal_response

    refusal = route_refusal_response(decision)
    if refusal is None:
        return RedirectRefusal.REFUSED.outcome()
    phrase = "Not Found" if refusal.status == 404 else "Temporarily Unavailable"
    return RedirectRefusal.REFUSED.outcome(response=SipTerminalResponse(refusal.status, phrase))


class RedirectRefusal(Enum):
    """The redirect decision selects the UAS reply, independently of its public detail."""

    INVALID = ("invalid_redirect", 400, "Bad Request")
    HOP_LIMIT = ("redirect_hop_limit", 483, "Too Many Hops")
    LOOP = ("redirect_loop", 482, "Loop Detected")
    FORBIDDEN = ("forbidden", 403, "Forbidden")
    REFUSED = ("redirect_refused", 480, "Temporarily Unavailable")
    UNSUPPORTED = ("redirect_destination_unsupported", 480, "Temporarily Unavailable")

    def outcome(self, *, detail: str = "", cause: TerminalReason | None = None,
                response: SipTerminalResponse | None = None) -> SipDialResponse:
        default_detail, status, phrase = self.value
        return SipDialResponse(DialDisposition.UNAVAILABLE, reason=detail or default_detail, cause=cause,
            status=response.status if response is not None else status,
            response_reason=response.phrase if response is not None else phrase)
