# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One settled outcome for a locally initiated offer on either dialog role.

Both the original caller and the original callee are UAC of their own
re-INVITE. RFC 3261 section 14.1 therefore gives them the same failure rules.
This module owns those rules; transports own ACK/BYE and the media owner owns
application of a complete accepted candidate. No codec is selected here.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Generic, TypeVar


Contract = TypeVar("Contract")


class LocalOfferStatus(StrEnum):
    ACCEPTED = "accepted"
    REFUSED = "refused"
    RETRYABLE = "retryable"
    DIALOG_ENDED = "dialog_ended"
    NOT_SENT = "not_sent"
    SUPERSEDED = "superseded"


class LocalOfferBlock(StrEnum):
    """Why no offer reached the wire; not an accepted or refused contract."""

    NO_DIALOG = "no_dialog"
    BUSY = "busy"
    CLOSING = "closing"
    INVALID_OFFER = "invalid_offer"
    NO_CHANGE = "no_change"
    MEDIA_UNAVAILABLE = "media_unavailable"
    TRANSPORT_UNAVAILABLE = "transport_unavailable"


@dataclass(frozen=True, slots=True)
class LocalOfferOutcome(Generic[Contract]):
    """An accepted candidate is complete, staged, and not yet media-ready.

    Only ACCEPTED carries a candidate. Its exact ``previous`` identity is the
    commit guard. REFUSED/RETRYABLE leave that generation untouched; NOT_SENT
    means no offer reached the wire. SUPERSEDED must never retire a replacement
    dialog. DIALOG_ENDED cannot be treated as an optional-video refusal.
    ``sip_status`` records the last response, which may reject an optional
    retry after an earlier 2xx supplied the returned accepted candidate.
    """

    status: LocalOfferStatus
    previous: Contract | None
    candidate: Contract | None = None
    sip_status: int = 0
    reason: str = ""
    sent: bool = False
    blocked_by: LocalOfferBlock | None = None


@dataclass(slots=True)
class LocalOfferExchange(Generic[Contract]):
    """Per-attempt facts, kept separate from the active negotiated contract."""

    previous: Contract | None = None
    candidate: Contract | None = None
    sent: bool = False
    sip_status: int = 0
    reason: str = ""
    accepted_answer: bool = False
    outcome: LocalOfferOutcome[Contract] | None = None
    blocked_by: LocalOfferBlock | None = None

    def mark_sent(self) -> None:
        self.sent = True
        self.sip_status = 0
        self.reason = ""

    def received(self, status: int, reason: str = "") -> None:
        self.sent = True
        self.sip_status = int(status)
        self.reason = str(reason)
        self.accepted_answer |= 200 <= self.sip_status < 300

    def settle(self, current: Contract | None) -> LocalOfferOutcome[Contract]:
        """Classify once, before the transport retires an unusable dialog.

        ``accepted_answer`` survives a follow-up offer (for example a bounded
        image-attribute retry): a later refusal cannot resurrect the contract
        that preceded an already accepted answer. A normal 488 with no such
        accepted intermediate answer remains a clean refusal.
        """

        if self.previous is None:
            status = LocalOfferStatus.NOT_SENT
        elif current is not self.previous:
            status = (LocalOfferStatus.DIALOG_ENDED if current is None
                      else LocalOfferStatus.SUPERSEDED)
        elif self.candidate is not None:
            status = LocalOfferStatus.ACCEPTED
        elif not self.sent:
            status = LocalOfferStatus.NOT_SENT
        elif self.accepted_answer or self.sip_status in {0, 408, 481}:
            status = LocalOfferStatus.DIALOG_ENDED
        elif self.sip_status == 491:
            status = LocalOfferStatus.RETRYABLE
        else:
            status = LocalOfferStatus.REFUSED
        self.outcome = LocalOfferOutcome(
            status, self.previous,
            self.candidate if status is LocalOfferStatus.ACCEPTED else None,
            self.sip_status, self.reason, self.sent,
            (LocalOfferBlock.NO_DIALOG if self.previous is None else self.blocked_by)
                if status is LocalOfferStatus.NOT_SENT else None,
        )
        return self.outcome
