# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP outcome translation at the protocol boundary.

Legacy observed labels are enumerated explicitly while their ingress adapters
are migrated. Diagnostic text is never interpreted by suffix or substring.
"""

from ...pbx.call.causes import TerminalReason
from ...pbx.call.observations import CallState, terminal_observation


_TERMINAL_ALIASES = {
    "not_in_call": TerminalReason.LOCAL_HANGUP,
    "idle": TerminalReason.COMPLETED,
    "removed": TerminalReason.CANCELLED,
    "assist_hangup": TerminalReason.LOCAL_HANGUP,
    "voicemail_complete": TerminalReason.COMPLETED,
    "voicemail_menu_complete": TerminalReason.COMPLETED,
    "paging_complete": TerminalReason.COMPLETED,
    "queue_agent_complete": TerminalReason.COMPLETED,
    "direct_number_complete": TerminalReason.COMPLETED,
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

def sip_public_state(state: str) -> str:
    """Normalize internal SIP outcomes to the public SipPhoneState state."""
    value = (state or "").strip().lower()
    try:
        return terminal_observation(TerminalReason(value)).value
    except ValueError:
        pass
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
        "sip_486": CallState.BUSY.value,
        "sip_603": CallState.DECLINED.value,
        "sip_487": CallState.CANCELLED.value,
        "sip_488": CallState.MEDIA_INCOMPATIBLE.value,
        "sip_401": CallState.AUTH_REQUIRED_UNSUPPORTED.value,
        "sip_407": CallState.AUTH_REQUIRED_UNSUPPORTED.value,
        "not_in_call": CallState.IDLE.value,
        "error": CallState.TRANSPORT_UNREACHABLE.value,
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


def forward_failure_response(intent, outcome=None):
    """Translate a refused route at its SIP source, without exporting context.

    An actual terminal response from one destination may be relayed as a
    status/phrase. Redirect locations and authentication challenges belong to
    that destination transaction and therefore reduce to local unavailability.
    Aggregate outcomes carry their own closed cause, without an invented wire
    observation. The requested response is recorded only if a listener sends it.
    """
    from .termination import SipTerminalResponse, terminal_response

    from .dial_result import dial_response

    response = dial_response(outcome)
    if response is not None:
        if response.status < 400 or response.status in {401, 407}:
            return SipTerminalResponse(480, "Temporarily Unavailable")
        return response
    if intent.reason is TerminalReason.PROTOCOL_ERROR:
        return SipTerminalResponse(500, "Server Internal Error")
    return terminal_response(intent)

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

def dial_outcome(result: str, *, sip_status: int = 0, response_reason: str = ""):
    """Translate one completed SIP attempt into an independent PBX outcome."""
    from ...pbx.dial.dial_fork import DialDisposition, DialOutcome

    dispositions = {
        "in_call": DialDisposition.ANSWERED,
        "busy": DialDisposition.BUSY,
        "dnd": DialDisposition.DND,
        "declined": DialDisposition.DECLINED,
        "timeout": DialDisposition.TIMEOUT,
        "no_answer": DialDisposition.TIMEOUT,
        "media_incompatible": DialDisposition.MEDIA_INCOMPATIBLE,
        "auth_required_unsupported": DialDisposition.AUTH_FAILED,
        "proxy_auth_required_unsupported": DialDisposition.AUTH_FAILED,
        "cancelled": DialDisposition.CANCELLED,
        "protocol_error": DialDisposition.PROTOCOL_ERROR,
        "error": DialDisposition.PROTOCOL_ERROR,
    }
    cause = None if result == "in_call" else canonical_terminal_reason(result, sip_status=sip_status)
    disposition = dispositions.get(result)
    if disposition is None:
        disposition = dispositions.get(cause.value, DialDisposition.UNAVAILABLE)
    status = sip_status if 300 <= sip_status <= 699 else 0
    if status:
        from .dial_result import ReceivedFinalResponse

        return ReceivedFinalResponse(disposition, status=status, reason=result,
            response_reason=response_reason, cause=cause)
    return DialOutcome(disposition, reason=result, cause=cause)
