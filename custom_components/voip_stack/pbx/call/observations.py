# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Closed observed call facts, distinct from lifecycle phases."""

from enum import StrEnum

from .causes import TerminalReason
from .phases import LegKind


def conversation_owner_label(source: LegKind, destination: LegKind, *, forwarded: bool) -> str:
    """Describe adopted members in legacy HA events; this never grants Call authority.

    A document selecting a SIP destination starts with its softphone label.
    An admitted forward/pickup to SIP publishes the new bridge instead. A
    document destination keeps its softphone or local two-document label.
    """
    if destination is LegKind.BROWSER:
        return "local_bridge" if source is LegKind.BROWSER else 'browser_phone'
    if source is LegKind.BROWSER and not forwarded:
        return 'browser_phone'
    return "bridge"


class CallState(StrEnum):
    """Closed transport/presentation observations, separate from SessionPhase."""

    NEW = "new"
    ROUTING = "routing"
    ROUTE_REQUESTED = "route_requested"
    IDLE = "idle"
    CALLING = "calling"
    REMOTE_RINGING = "remote_ringing"
    RINGING = "ringing"
    CONNECTING = "connecting"
    IN_CALL = "in_call"
    ESTABLISHED = "established"
    ANSWERED = "answered"
    HELD = "held"
    TRANSFERRING = "transferring"
    TERMINATING = "terminating"
    TERMINATED = "terminated"
    BUSY = "busy"
    DECLINED = "declined"
    CANCELLED = "cancelled"
    MEDIA_INCOMPATIBLE = "media_incompatible"
    TRANSPORT_UNREACHABLE = "transport_unreachable"
    AUTH_REQUIRED_UNSUPPORTED = "auth_required_unsupported"
    PROTOCOL_ERROR = "protocol_error"
    ERROR = "error"


_TERMINAL_OBSERVATIONS = {
    TerminalReason.LOCAL_HANGUP: CallState.IDLE,
    TerminalReason.REMOTE_HANGUP: CallState.IDLE,
    TerminalReason.DECLINED: CallState.DECLINED,
    TerminalReason.CANCELLED: CallState.CANCELLED,
    TerminalReason.FORWARDED: CallState.IDLE,
    TerminalReason.TIMEOUT: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.NO_ANSWER: CallState.IDLE,
    TerminalReason.BUSY: CallState.BUSY,
    TerminalReason.TRANSPORT_UNREACHABLE: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.MEDIA_INCOMPATIBLE: CallState.MEDIA_INCOMPATIBLE,
    TerminalReason.AUTH_REQUIRED_UNSUPPORTED: CallState.AUTH_REQUIRED_UNSUPPORTED,
    TerminalReason.PROXY_AUTH_REQUIRED_UNSUPPORTED: CallState.AUTH_REQUIRED_UNSUPPORTED,
    TerminalReason.PROTOCOL_ERROR: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.DND: CallState.DECLINED,
    TerminalReason.COMPLETED: CallState.IDLE,
    TerminalReason.RUNTIME_SHUTDOWN: CallState.IDLE,
    TerminalReason.PHONE_REMOVED: CallState.IDLE,
    TerminalReason.UNAVAILABLE: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.NOT_FOUND: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.FORBIDDEN: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.AMBIGUOUS_DESTINATION: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.REMOTE_FAILURE: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.ROUTE_FAILED: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.TRANSFER_FAILED: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.APPLICATION_FAILED: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.INVALID_INPUT: CallState.TRANSPORT_UNREACHABLE,
    TerminalReason.MEDIA_ERROR: CallState.TRANSPORT_UNREACHABLE,
}


def terminal_observation(reason: TerminalReason) -> CallState:
    """Project a canonical cause without interpreting a wire status or detail."""
    if not isinstance(reason, TerminalReason):
        raise TypeError("A terminal observation requires a canonical cause")
    return _TERMINAL_OBSERVATIONS[reason]


_OBSERVED_CAUSES = {
    CallState.IDLE: TerminalReason.COMPLETED,
    CallState.TERMINATED: TerminalReason.COMPLETED,
    CallState.BUSY: TerminalReason.BUSY,
    CallState.DECLINED: TerminalReason.DECLINED,
    CallState.CANCELLED: TerminalReason.CANCELLED,
    CallState.MEDIA_INCOMPATIBLE: TerminalReason.MEDIA_INCOMPATIBLE,
    CallState.TRANSPORT_UNREACHABLE: TerminalReason.TRANSPORT_UNREACHABLE,
    CallState.AUTH_REQUIRED_UNSUPPORTED: TerminalReason.AUTH_REQUIRED_UNSUPPORTED,
    CallState.PROTOCOL_ERROR: TerminalReason.PROTOCOL_ERROR,
    CallState.ERROR: TerminalReason.PROTOCOL_ERROR,
}

TERMINAL_STATES = frozenset(_OBSERVED_CAUSES)


def observation_cause(state: CallState) -> TerminalReason:
    """Translate a closed passive endpoint observation, without wire parsing."""
    if not isinstance(state, CallState):
        raise TypeError("An observed cause requires CallState")
    return _OBSERVED_CAUSES[state]
