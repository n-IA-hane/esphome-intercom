# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Format call decision logs without exposing transport credentials."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
import logging
import re

# Log parties, destinations and policy decisions. URI parameters and credentials
# are transport details; preserve the dialled user even when it contains "+".
_URI = re.compile(r"\bsips?:([^\s<>]+)", re.IGNORECASE)
_BARE_CREDENTIALS = re.compile(r"(?<![\w:])([^\s:@<>]+):[^\s@<>]+@")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f]+")


def _label(value: object) -> str:
    text = str(value) if value is not None else ""
    text = _URI.sub(lambda match: match[1].split("@", 1)[0].split(":", 1)[0]
                    .split(";", 1)[0].split("?", 1)[0], text)
    text = _BARE_CREDENTIALS.sub(r"\1@", text)
    return " ".join(_CONTROLS.sub(" ", text).split())[:256] or "unknown"


def format_call_message(message: str, *args: object) -> str:
    """Render the same credential-safe facts for native Activity and the log."""
    return message % tuple(_label(value) for value in args)


def trace_call(logger: logging.Logger, call_id: str, message: str, *args: object,
               level: int = logging.DEBUG) -> None:
    """Log a single decision with the call reference at the end for filtering."""
    if logger.isEnabledFor(level):
        logger.log(level, "PBX | " + message + " [call_id=%s]",
                   *(_label(value) for value in args), _label(call_id))


def call_progress(logger: logging.Logger, generation: int, message: str, *args: object) -> None:
    """One user-facing fact, keyed by the PBX's existing monotonic call generation."""
    if logger.isEnabledFor(logging.INFO):
        prefix = f"[{generation:03d}]" if isinstance(generation, int) and generation > 0 else "PBX"
        # Keep the originating logger's levels, HA filters and handler chain.
        # Only this INFO record gets the short display name in HA's formatter.
        path, line, function, _ = logger.findCaller(stacklevel=2)
        record = logger.makeRecord("voip_stack", logging.INFO, path, line, "%s %s",
                                   (prefix, format_call_message(message, *args)), None, function)
        logger.handle(record)


def call_end_message(event: Mapping[str, Any]) -> str:
    """Format the sole terminal occurrence. A SIP success is not a hangup cause."""
    reason = str(event.get("terminal_reason") or event.get("reason") or "")
    code = str(event.get("sip_status_code") or event.get("code") or "")
    reason_text = {
        "busy": "User busy", "busy_here": "User busy", "no_answer": "No answer",
        "local_hangup": "Local hangup", "remote_hangup": "Remote hangup",
        "media_timeout": "Audio timed out", "cancelled": "Cancelled",
        "media_incompatible": "Incompatible media", "forbidden": "Access denied",
    }.get(reason, reason.replace("_", " ").strip().capitalize())
    status = f" ({code})" if code.isdecimal() and len(code) == 3 and code >= "300" else ""
    reason_text = {
        "403": "Access denied", "404": "Destination not found", "408": "No response",
        "480": "Temporarily unavailable", "486": "User busy",
        "488": "Incompatible media", "503": "Service unavailable", "603": "Declined",
    }.get(code, reason_text)
    label = {"failed": "Failed", "missed": "Missed",
             "declined": "Declined"}.get(str(event.get("type") or ""), "Ended")
    if reason_text:
        label += ": " + _label(reason_text)
    label += status
    seconds = event.get("duration_seconds")
    if isinstance(seconds, (float, int)) and 0 <= seconds < 1e10:
        hours, remainder = divmod(int(seconds), 3600)
        minutes, seconds = divmod(remainder, 60)
        label += f" | Duration {hours:02}:{minutes:02}:{seconds:02}"
    return label
