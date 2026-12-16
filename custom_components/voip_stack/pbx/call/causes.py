# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Closed canonical terminal causes, independent of transport and UI."""

from enum import StrEnum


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
