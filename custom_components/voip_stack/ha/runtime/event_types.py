# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Classify persisted HA call event envelopes consistently for triggers, devices and entities."""

from collections.abc import Mapping


PHONE_STATE_CHANGED = "voip_stack.phone_state_changed"

AUTOMATION_EVENT_TYPES = [
    "account_offered",
    "automation_requested",
    "route_requested",
    "outgoing_call",
    "calling",
    "ringing",
    "remote_ringing",
    "forwarding",
    "calling_timeout_requested",
    "ringing_timeout_requested",
    "answered",
    "connected",
    "picked_up",
    "dtmf",
    "ended",
    "missed",
    "failed",
    "state_changed",
    "application_occurrence",
]


def automation_event_type(payload: Mapping[str, object]) -> str:
    """Map the stable call envelope to one browsable HA event type."""
    explicit = str(payload.get("event_type") or "").strip().lower()
    if explicit in AUTOMATION_EVENT_TYPES:
        return explicit
    state = str(payload.get("state") or "").strip().lower()
    legacy_type = str(payload.get("type") or "").strip().lower()
    if payload.get("route_request") or state == "route_requested":
        return "route_requested"
    if state == "calling":
        return "outgoing_call"
    if state == "connecting":
        return "state_changed" if payload.get("direction") == "incoming" else "calling"
    if state == "remote_ringing":
        return "remote_ringing"
    if state == "ringing":
        return "ringing"
    if state == "in_call":
        return "connected" if payload.get("direction") == "outgoing" else "answered"
    if state in {"calling_timeout_requested", "ringing_timeout_requested"}:
        return state
    if legacy_type in {"ended", "missed", "failed"}:
        return legacy_type
    return "state_changed"


CALL_EVENT_SCHEMA_VERSION = 2
CALL_ORIGINS = frozenset({"trunk", "extension"})


def canonical_call_origin(
    ingress: object,
    route_kind: object = "",
) -> str:
    """Return the stable transport origin used by event schema v2."""

    value = str(ingress or "").strip().lower()
    if value in CALL_ORIGINS:
        return value
    return "trunk" if str(route_kind or "").strip().lower() == "trunk" else "extension"


def is_logbook_call_summary(payload: Mapping[str, object]) -> bool:
    """Return whether a terminal occurrence represents the logical call.

    Ring groups publish terminal state for every losing leg. ESP physical
    state mirrors are also observations, not a second logical call. The
    Logbook must therefore consume only the winner/final PBX occurrence.
    """

    if not str(payload.get("call_id") or "").strip():
        return False
    if str(payload.get("scope") or "").strip().lower() == "esp":
        return False
    if str(payload.get("type") or "").strip().lower() not in {
        "ended",
        "missed",
        "failed",
    }:
        return False

    state = str(payload.get("state") or "").strip().lower()
    phase = str(payload.get("pbx_phase") or "").strip().lower()
    owner = str(payload.get("owner") or "").strip().lower()
    if phase and phase not in {"terminating", "terminated"}:
        return False
    if state == "busy" and phase == "terminated":
        return True
    if payload.get("duration_seconds") is not None or state == "idle":
        return True
    if owner not in {"router", "bridge"}:
        return True
    return str(payload.get("type") or "").strip().lower() == "failed" and phase in {
        "terminating",
        "terminated",
    }
