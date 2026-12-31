# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Committed operation facts that cannot be inferred from a call's phase.

These are domain occurrences, not requests to render a phone or publish a
particular state. The session owns them, so an aborted handoff cannot announce
a transfer and adapters cannot substitute a state for the accepted outcome.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import TypedDict

from .causes import TerminalReason
from .termination import TerminationIntent


class CallActivityKind(StrEnum):
    ACCOUNT_OFFERED = "account_offered"
    # History only. The route history of the call's events already tells it.
    ATTEMPT_FAILED = "attempt_failed"
    FORWARDING = "forwarding"
    TRANSFERRED = "transferred"
    PICKED_UP = "picked_up"
    PARKED = "parked"
    AUTOMATION_REQUESTED = "automation_requested"
    ROUTE_REQUESTED = "route_requested"
    VOICEMAIL_RECORDING = "voicemail_recording"
    VOICEMAIL_MENU_READY = "voicemail_menu_ready"
    PARTICIPANT_RELEASED = "participant_released"


class CallActivityFacts(TypedDict, total=False):
    """The optional facts accepted by a committed operation occurrence."""

    destination: str
    source: str
    endpoint_id: str
    activity_account: str
    slot: str
    called_extension: str
    queue_id: str
    queue_exit_reason: str
    caller_route: str
    target_route: str
    dialed_target: str
    target: str
    default_destination: str
    fallback_destination: str
    source_host: str
    source_account_username: str
    dest_account_username: str
    source_extension: str
    dest_extension: str
    deadline: float
    timeout_ms: int
    cause: TerminalReason | None
    termination_intent: TerminationIntent | None


@dataclass(frozen=True, slots=True)
class CallActivity:
    sequence: int
    kind: CallActivityKind
    destination: str = ""
    source: str = ""
    endpoint_id: str = ""
    activity_account: str = ""
    slot: str = ""
    called_extension: str = ""
    queue_id: str = ""
    queue_exit_reason: str = ""
    caller_route: str = ""
    target_route: str = ""
    dialed_target: str = ""
    target: str = ""
    default_destination: str = ""
    fallback_destination: str = ""
    source_host: str = ""
    source_account_username: str = ""
    dest_account_username: str = ""
    source_extension: str = ""
    dest_extension: str = ""
    deadline: float = 0.0
    timeout_ms: int = 0
    cause: TerminalReason | None = None
    termination_intent: TerminationIntent | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, CallActivityKind):
            raise TypeError("An operation occurrence requires a CallActivityKind")
        if self.cause is not None and not isinstance(self.cause, TerminalReason):
            raise TypeError("A participant outcome requires a canonical TerminalReason")
        if self.termination_intent is not None:
            if not isinstance(self.termination_intent, TerminationIntent):
                raise TypeError("A participant decision requires TerminationIntent")
            if self.cause is not self.termination_intent.reason:
                raise ValueError("A participant decision cannot change its terminal cause")
