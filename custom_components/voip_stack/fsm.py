"""SIP call-state vocabulary shared by HA sessions and bridges."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum


class CallState(StrEnum):
    IDLE = "idle"
    CALLING = "calling"
    REMOTE_RINGING = "remote_ringing"
    RINGING = "ringing"
    CONNECTING = "connecting"
    IN_CALL = "in_call"
    HELD = "held"
    TERMINATING = "terminating"
    BUSY = "busy"
    DECLINED = "declined"
    CANCELLED = "cancelled"
    MEDIA_INCOMPATIBLE = "media_incompatible"
    TRANSPORT_UNREACHABLE = "transport_unreachable"
    AUTH_REQUIRED_UNSUPPORTED = "auth_required_unsupported"


class TerminalReason(StrEnum):
    LOCAL_HANGUP = "local_hangup"
    REMOTE_HANGUP = "remote_hangup"
    DECLINED = "declined"
    CANCELLED = "cancelled"
    FORWARDED = "forwarded"
    TIMEOUT = "timeout"
    NO_ANSWER = "no_answer"
    BUSY = "busy"
    TRANSPORT_UNREACHABLE = "transport_unreachable"
    MEDIA_INCOMPATIBLE = "media_incompatible"
    AUTH_REQUIRED_UNSUPPORTED = "auth_required_unsupported"
    PROXY_AUTH_REQUIRED_UNSUPPORTED = "proxy_auth_required_unsupported"
    PROTOCOL_ERROR = "protocol_error"
    DND = "dnd"
    COMPLETED = "completed"
    RUNTIME_SHUTDOWN = "runtime_shutdown"
    PHONE_REMOVED = "phone_removed"
    UNAVAILABLE = "unavailable"
    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"
    AMBIGUOUS_DESTINATION = "ambiguous_destination"
    REMOTE_FAILURE = "remote_failure"
    ROUTE_FAILED = "route_failed"
    TRANSFER_FAILED = "transfer_failed"
    APPLICATION_FAILED = "application_failed"
    INVALID_INPUT = "invalid_input"
    MEDIA_ERROR = "media_error"


# Explicit observed outcomes, not heuristics over arbitrary diagnostic text.
# Feature detail stays diagnostic; the public cause names why the conversation
# ended. Queue admission retains its own, separate QueueExit result.
_TERMINAL_ALIASES = {
    "not_in_call": TerminalReason.LOCAL_HANGUP,
    "idle": TerminalReason.COMPLETED,
    "removed": TerminalReason.CANCELLED,
    "assist_hangup": TerminalReason.LOCAL_HANGUP,
    "voicemail_complete": TerminalReason.COMPLETED,
    "voicemail_menu_complete": TerminalReason.COMPLETED,
    "paging_complete": TerminalReason.COMPLETED,
    "queue_agent_complete": TerminalReason.COMPLETED,
    "paging_ended": TerminalReason.UNAVAILABLE,
    "paging_output_ended": TerminalReason.COMPLETED,
    "voicemail_cancelled": TerminalReason.CANCELLED,
    "forward_cancelled": TerminalReason.CANCELLED,
    "parking_stopped": TerminalReason.RUNTIME_SHUTDOWN,
    "shutdown": TerminalReason.RUNTIME_SHUTDOWN,
    "media_owner_changed": TerminalReason.CANCELLED,
    "redirected": TerminalReason.FORWARDED,
    "route_replaced": TerminalReason.FORWARDED,
    "parking_timeout": TerminalReason.TIMEOUT,
    "parking_return_timeout": TerminalReason.TIMEOUT,
    "queue_timeout": TerminalReason.TIMEOUT,
    "prack_timeout": TerminalReason.TIMEOUT,
    "voicemail_menu_timeout": TerminalReason.TIMEOUT,
    "target_disabled": TerminalReason.UNAVAILABLE,
    "target_unreachable": TerminalReason.UNAVAILABLE,
    "trunk_unavailable": TerminalReason.UNAVAILABLE,
    "voicemail_unavailable": TerminalReason.UNAVAILABLE,
    "voicemail_voice_unavailable": TerminalReason.UNAVAILABLE,
    "parking_unavailable": TerminalReason.UNAVAILABLE,
    "paging_recipient_unavailable": TerminalReason.UNAVAILABLE,
    "paging_no_ready_output": TerminalReason.UNAVAILABLE,
    "browser_offline": TerminalReason.UNAVAILABLE,
    "queue_no_agents": TerminalReason.UNAVAILABLE,
    "queue_disabled": TerminalReason.UNAVAILABLE,
    "queue_removed": TerminalReason.UNAVAILABLE,
    "queue_full": TerminalReason.UNAVAILABLE,
    "capacity_exhausted": TerminalReason.UNAVAILABLE,
    "route_not_found": TerminalReason.NOT_FOUND,
    "ambiguous_extension": TerminalReason.AMBIGUOUS_DESTINATION,
    "external_calls_disabled": TerminalReason.FORBIDDEN,
    "collected_external_destination_denied": TerminalReason.FORBIDDEN,
    "unauthorized_caller": TerminalReason.FORBIDDEN,
    "unknown_mailbox_caller": TerminalReason.FORBIDDEN,
    "invalid_dtmf": TerminalReason.INVALID_INPUT,
    "fallback_failed": TerminalReason.ROUTE_FAILED,
    "forward_loop": TerminalReason.ROUTE_FAILED,
    "parking_failed": TerminalReason.ROUTE_FAILED,
    "parking_return_failed": TerminalReason.ROUTE_FAILED,
    "replacement_failed": TerminalReason.TRANSFER_FAILED,
    "transfer_rolled_back": TerminalReason.TRANSFER_FAILED,
    "resource_transfer_failed": TerminalReason.TRANSFER_FAILED,
    "application_takeover_failed": TerminalReason.APPLICATION_FAILED,
    "automation_action_failed": TerminalReason.APPLICATION_FAILED,
    "automation_originate_failed": TerminalReason.APPLICATION_FAILED,
    "voicemail_menu_failed": TerminalReason.APPLICATION_FAILED,
    "conference_join_failed": TerminalReason.APPLICATION_FAILED,
    "queue_failed": TerminalReason.APPLICATION_FAILED,
    "media_contract_mismatch": TerminalReason.MEDIA_INCOMPATIBLE,
    "media_contract_restore_failed": TerminalReason.MEDIA_ERROR,
    "media_handoff_failed": TerminalReason.MEDIA_ERROR,
    "media_update_failed": TerminalReason.MEDIA_ERROR,
    "source_connection_failed": TerminalReason.MEDIA_ERROR,
    "video_converter_restore_failed": TerminalReason.MEDIA_ERROR,
    "video_handoff_restore_failed": TerminalReason.MEDIA_ERROR,
    "video_intent_restore_failed": TerminalReason.MEDIA_ERROR,
    "resume_failed": TerminalReason.MEDIA_ERROR,
    "final_response_failed": TerminalReason.PROTOCOL_ERROR,
    "error": TerminalReason.PROTOCOL_ERROR,
}

_SIP_TERMINAL_REASONS = {
    401: TerminalReason.AUTH_REQUIRED_UNSUPPORTED,
    407: TerminalReason.PROXY_AUTH_REQUIRED_UNSUPPORTED,
    403: TerminalReason.FORBIDDEN,
    404: TerminalReason.NOT_FOUND,
    410: TerminalReason.NOT_FOUND,
    408: TerminalReason.TIMEOUT,
    480: TerminalReason.UNAVAILABLE,
    485: TerminalReason.AMBIGUOUS_DESTINATION,
    486: TerminalReason.BUSY,
    487: TerminalReason.CANCELLED,
    488: TerminalReason.MEDIA_INCOMPATIBLE,
    503: TerminalReason.UNAVAILABLE,
    504: TerminalReason.TIMEOUT,
    600: TerminalReason.BUSY,
    603: TerminalReason.DECLINED,
    604: TerminalReason.NOT_FOUND,
    606: TerminalReason.MEDIA_INCOMPATIBLE,
}


def terminal_response_status(result: str) -> int:
    """Extract a real final SIP status without guessing from diagnostic text."""
    value = str(result or "").strip().lower()
    code = value.removeprefix("sip_") if value.startswith("sip_") else ""
    if len(code) == 3 and code.isascii() and code.isdecimal() and 300 <= int(code) <= 699:
        return int(code)
    return 0


def canonical_terminal_reason(result: str, *, sip_status: int = 0) -> TerminalReason:
    """Return a public cause independently of the less detailed UI state."""
    value = str(result or "").strip().lower()
    try:
        return TerminalReason(value)
    except ValueError:
        pass
    if reason := _TERMINAL_ALIASES.get(value):
        return reason
    status = terminal_response_status(value) or sip_status
    if 300 <= status <= 699:
        return _SIP_TERMINAL_REASONS.get(status, TerminalReason.REMOTE_FAILURE)
    return TerminalReason.PROTOCOL_ERROR


def terminal_reason_fields(result: str, *, detail: str = "", sip_status: int = 0) -> dict:
    """Project a cause and diagnostic while retaining an available wire status."""
    raw = str(result or "").strip()
    try:
        status = int(sip_status or 0) or terminal_response_status(raw)
    except (TypeError, ValueError):
        status = terminal_response_status(raw)
    reason = canonical_terminal_reason(raw, sip_status=status).value
    diagnostic = str(detail or (raw if raw != reason else "")).strip()
    return {"reason": reason, "terminal_reason": reason,
            "terminal_detail": diagnostic,
            **({"sip_status_code": status} if status else {})}


@dataclass(slots=True)
class SipPhoneState:
    """Public SIP phone state exposed by HA and mirrored by ESP snapshots."""

    state: str = CallState.IDLE.value
    call_id: str = ""
    direction: str = ""
    caller: str = ""
    callee: str = ""
    local_uri: str = ""
    remote_uri: str = ""
    contact: str = ""
    sip_transport: str = "udp"
    sip_status_code: int = 0
    terminal_reason: str = ""
    terminal_detail: str = ""
    selected_tx_format: str = ""
    selected_rx_format: str = ""
    rtp_tx_packets: int = 0
    rtp_rx_packets: int = 0
    rtp_tx_bytes: int = 0
    rtp_rx_bytes: int = 0
    last_sip_event: str = ""

    def as_dict(self) -> dict[str, str | int]:
        return asdict(self)


def sip_phone_state(**values: object) -> dict[str, str | int]:
    """Return a complete SipPhoneState dict, ignoring unknown keys."""

    allowed = SipPhoneState.__dataclass_fields__
    clean = {key: value for key, value in values.items() if key in allowed}
    return SipPhoneState(**clean).as_dict()


def sip_public_state(state: str) -> str:
    """Normalize internal SIP outcomes to the public SipPhoneState state."""
    value = (state or "").strip().lower()
    mapping = {
        "": CallState.IDLE.value,
        "idle": CallState.IDLE.value,
        "calling": CallState.CALLING.value,
        "answered": CallState.IN_CALL.value,
        "in_call": CallState.IN_CALL.value,
        "held": CallState.HELD.value,
        "ringing": CallState.RINGING.value,
        "remote_ringing": CallState.REMOTE_RINGING.value,
        "connecting": CallState.CONNECTING.value,
        "route_requested": "route_requested",
        "terminating": CallState.TERMINATING.value,
        "busy": CallState.BUSY.value,
        "declined": CallState.DECLINED.value,
        "dnd": CallState.DECLINED.value,
        "cancelled": CallState.CANCELLED.value,
        "media_incompatible": CallState.MEDIA_INCOMPATIBLE.value,
        "transport_unreachable": CallState.TRANSPORT_UNREACHABLE.value,
        "auth_required_unsupported": CallState.AUTH_REQUIRED_UNSUPPORTED.value,
        "proxy_auth_required_unsupported": CallState.AUTH_REQUIRED_UNSUPPORTED.value,
        "sip_486": CallState.BUSY.value,
        "sip_603": CallState.DECLINED.value,
        "sip_487": CallState.CANCELLED.value,
        "sip_488": CallState.MEDIA_INCOMPATIBLE.value,
        "sip_401": CallState.AUTH_REQUIRED_UNSUPPORTED.value,
        "sip_407": CallState.AUTH_REQUIRED_UNSUPPORTED.value,
        "local_hangup": CallState.IDLE.value,
        "remote_hangup": CallState.IDLE.value,
        "forwarded": CallState.IDLE.value,
        "not_in_call": CallState.IDLE.value,
        "timeout": CallState.TRANSPORT_UNREACHABLE.value,
        "no_answer": CallState.IDLE.value,
        "error": CallState.TRANSPORT_UNREACHABLE.value,
        "protocol_error": CallState.TRANSPORT_UNREACHABLE.value,
        "completed": CallState.IDLE.value,
        "runtime_shutdown": CallState.IDLE.value,
        "phone_removed": CallState.IDLE.value,
    }
    if value in mapping:
        return mapping[value]
    if alias := _TERMINAL_ALIASES.get(value):
        return sip_public_state(alias.value)
    if terminal_response_status(value):
        return sip_public_state(canonical_terminal_reason(value))
    return CallState.TRANSPORT_UNREACHABLE.value if value else CallState.IDLE.value


def sip_terminal_reason(result: str, public_state: str | None = None) -> TerminalReason:
    """Keep the old adapter signature; UI state is not evidence of a cause."""
    del public_state
    return canonical_terminal_reason(result)


def sip_failure_response(result: str) -> tuple[int, str, str, str]:
    """Map an outbound SIP failure to status, reason, terminal reason and state."""
    public_state = sip_public_state(result)
    terminal_reason = sip_terminal_reason(result, public_state)
    if terminal_reason == "dnd":
        # DND makes this contact temporarily unwilling to take the call; keep
        # it distinct in HA while using the same endpoint-local SIP response
        # as the direct-call path.
        return 486, "Busy Here", terminal_reason, public_state
    if public_state == CallState.BUSY.value:
        return 486, "Busy Here", terminal_reason, public_state
    if public_state == CallState.DECLINED.value:
        return 603, "Decline", terminal_reason, public_state
    if public_state == CallState.CANCELLED.value:
        return 487, "Request Terminated", terminal_reason, public_state
    if public_state == CallState.MEDIA_INCOMPATIBLE.value:
        return 488, "Not Acceptable Here", terminal_reason, public_state
    if terminal_reason == TerminalReason.TIMEOUT.value:
        return 408, "Request Timeout", terminal_reason, public_state
    return 480, "Temporarily Unavailable", terminal_reason, public_state


def sip_terminal_status(reason: str) -> tuple[str, int, str]:
    """Classify an internal terminal reason as HA event class/SIP code/reason."""
    status = terminal_response_status(reason)
    value = canonical_terminal_reason(reason)
    if status:
        return ("error", status, value)
    if value in (TerminalReason.BUSY.value, TerminalReason.DECLINED.value, TerminalReason.CANCELLED.value):
        return ("decline", 0, value)
    if value == TerminalReason.MEDIA_INCOMPATIBLE.value:
        return ("error", 488, value)
    if value == TerminalReason.AUTH_REQUIRED_UNSUPPORTED.value:
        return ("error", 401, value)
    if value == TerminalReason.PROXY_AUTH_REQUIRED_UNSUPPORTED.value:
        return ("error", 407, value)
    if value == TerminalReason.TRANSPORT_UNREACHABLE.value:
        return ("error", 0, value)
    if value == TerminalReason.TIMEOUT.value:
        return ("error", 408, value)
    return ("error", 0, value or TerminalReason.PROTOCOL_ERROR.value)
