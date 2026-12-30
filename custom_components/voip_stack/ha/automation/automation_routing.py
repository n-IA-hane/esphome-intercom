# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Pure automation-facing routing primitives."""

from __future__ import annotations

from ..runtime.event_types import (
    AUTOMATION_EVENT_TYPES as AUTOMATION_EVENT_TYPES,
    CALL_EVENT_SCHEMA_VERSION as CALL_EVENT_SCHEMA_VERSION,
    automation_event_type,
    canonical_call_origin as canonical_call_origin,
    is_logbook_call_summary as is_logbook_call_summary,
)

from dataclasses import dataclass
from functools import lru_cache
import re


@dataclass(frozen=True, slots=True)
class RouteRequest:
    """Logical outgoing facts available before there is any SIP/media leg."""

    call_id: str
    caller: str
    target: str
    caller_number: str = ""
    caller_name: str = ""
    called_number: str = ""
    outbound_trunk_id: str = ""
    source_host: str = ""
    source_account_username: str = ""
    source_extension: str = ""

    @property
    def routing_caller(self):
        return self.caller_number or self.caller

    @property
    def routing_target(self):
        return self.target


def deadline_is_current(
    current_state: str,
    current_sequence: int,
    *,
    armed_state: str,
    armed_sequence: int,
) -> bool:
    """Return whether a deadline still belongs to the same call phase."""
    return (
        str(current_state or "") == str(armed_state or "")
        and int(current_sequence) == int(armed_sequence)
    )


def resolve_forward_call_id(
    requested_call_id: str,
    pending_routes: object,
    pending_invites: object,
) -> str:
    """Resolve the only forwardable call without exposing IDs to normal automations."""
    requested = str(requested_call_id or "").strip()
    if requested:
        return requested
    candidates = sorted(set(pending_routes) | set(pending_invites))
    if not candidates:
        raise ValueError("No forwardable SIP call is active")
    if len(candidates) > 1:
        raise ValueError(
            "More than one forwardable SIP call is active; provide call_id"
        )
    return candidates[0]


def resolve_pending_route_call_id(
    requested_call_id: str,
    pending_routes: object,
) -> str:
    """Resolve exactly one initial inbound decision without guessing."""
    requested = str(requested_call_id or "").strip()
    if requested:
        return requested
    candidates = sorted(set(pending_routes))
    if not candidates:
        raise ValueError("No inbound route is waiting for a destination")
    if len(candidates) > 1:
        raise ValueError(
            "More than one inbound route is waiting; provide call_id"
        )
    return candidates[0]


MATCH_MODES = ("exact", "prefix", "range", "pattern")


def _number(value):
    text = str(value).strip().removeprefix("+")
    return int(text) if text and len(text) <= 256 and text.isascii() and text.isdecimal() else None


@lru_cache(maxsize=64)
def _pattern(value):
    return re.compile(value, re.IGNORECASE)


def _matches_value(actual, wanted, mode, upper=""):
    if actual in (None, ""):
        return False
    actual, wanted = str(actual or "").strip(), str(wanted).strip()
    if mode == "prefix":
        return actual.casefold().startswith(wanted.casefold())
    if mode == "range":
        value, lower, end = _number(actual), _number(wanted), _number(upper)
        return value is not None and lower is not None and end is not None and lower <= value <= end
    if mode == "pattern":
        try:
            return len(wanted) <= 256 and _pattern(wanted).fullmatch(actual) is not None
        except re.error:
            return False
    return actual.casefold() == wanted.casefold()


def receiving_offer_namespace(payload: dict, options: dict) -> str:
    """Group selectors describe one route. Account selectors describe one admitted member."""
    group = payload.get("offered_group")
    if group and options.get("destination") and not options.get("destination_account"):
        if any(_matches_value(value, options["destination"], options.get("destination_match", "exact"),
                options.get("destination_range_end", "")) for value in (group, payload.get("offered_group_extension"))):
            return "group:" + group
    return "account:" + payload["dest_account_username"]


def matches_call(payload: dict, options: dict, *, hass=None) -> bool:
    """Match the event snapshot rather than mutable Event Entity attributes."""
    if options.get("original_caller_account") and payload.get("ingress") != "extension":
        return False
    event_kind = automation_event_type(payload)
    selected_contact = bool(options.get("destination_device") or options.get("destination_entity"))
    if selected_contact and event_kind == "account_offered":
        return False
    if (hass is not None
            and (selected_contact or payload.get("route_kind") == "automation" or event_kind == "automation_requested")
            and event_kind in {"ringing", "automation_requested"}):
        from .automation_contact_device import automation_request_is_admitted
        if not automation_request_is_admitted(hass, payload):
            return False
    if selected_contact:
        if hass is None:
            return False
        from .automation_contact_device import (
            automation_contact_matches_destination,
            resolve_automation_contact_selection,
        )
        try:
            contact = resolve_automation_contact_selection(hass, options)
        except ValueError:
            return False
        if not automation_contact_matches_destination(hass, contact, payload):
            return False
        options = {key: value for key, value in options.items()
                   if key not in {"destination_device", "destination_entity", "destination_match"}}
    aliases = {
        "caller": ("caller", "caller_number", "caller_extension", "source_account_username", "caller_account_username"),
        "destination": ("callee", "destination", "called_extension", "called_number", "dest_account_username", "destination_account_username", "target_account_username"),
        "trunk": ("inbound_trunk_id",),
        "trunk_id": ("inbound_trunk_id",),
        "reason": ("reason", "terminal_reason"),
        "outcome": ("type",),
        "caller_number": ("caller_number",),
        "caller_extension": ("source_extension", "caller_extension"),
        "destination_number": ("called_number",),
        "destination_extension": ("dest_extension", "called_extension"),
        "caller_account": ("source_account_username", "caller_account_username", "source_endpoint_id"),
        "original_caller_account": ("original_caller_account_username",),
        "destination_account": ("dest_account_username", "destination_account_username", "target_account_username", "dest_endpoint_id", "target_endpoint_id"),
    }
    if payload.get("event_type") == "account_offered":
        # The dialed number may still identify the first ingress destination
        # after forwarding. Match this invitation against its recipient.
        aliases["destination"] = ("destination", "dest_account_username", "dest_extension", "offered_group", "offered_group_extension")
    if hass is not None and any(options.get(field) for field in (
            "caller_account", "original_caller_account", "destination_account", "caller_extension", "destination_extension")):
        from ..presentation.account_fields import automation_account_fields
        from ..configuration.account_references import ha_account_username
        payload = automation_account_fields(hass, payload)
        options = dict(options)
        for field in ("caller_account", "original_caller_account", "destination_account"):
            if options.get(field):
                username = ha_account_username(hass, options[field])
                if not username:
                    return False
                options[field] = username
    for key, wanted in options.items():
        if key in {"for", "priority"} or key.endswith(("_match", "_range_end")):
            continue
        if not str(wanted).strip():
            continue
        fields = aliases.get(key, (key,))
        side = ("caller" if key in {"caller", "caller_number", "caller_extension"} else
                "destination" if key in {"destination", "destination_number", "destination_extension"} else "")
        mode = options.get(side + "_match", "exact") if side else "exact"
        if hass is not None and key in {"caller", "destination"} and mode == 'exact' and getattr(hass, 'config_entries', None) is not None:
            from ..presentation.account_fields import automation_account_fields
            from ..configuration.account_references import canonical_ha_destination
            canonical = canonical_ha_destination(hass, str(wanted))
            if canonical != wanted:
                projected = automation_account_fields(hass, payload)
                if any(str(projected.get(field) or '').casefold() == canonical.casefold()
                       for field in aliases[key + '_account']):
                    continue
        if mode not in MATCH_MODES or not any(_matches_value(payload.get(field), wanted, mode,
                options.get(side + "_range_end", "")) for field in fields):
            return False
    return True


def route_window_snapshot(invite, decision=None, *, trunk_invite=False, default_destination=""):
    """Use the same original identity and route aliases at every ingress gate."""
    from ...drivers.sip.inbound_identity import identity_fields

    entry = getattr(decision, "entry", None)
    target = str(getattr(decision, "target", "") or default_destination or invite.target)
    routing_target = str(getattr(invite, "routing_target", "") or invite.target)
    source = str(getattr(invite, 'identified_source_endpoint_id', '')
                 or getattr(invite, 'source_account_username', '') or '')
    from ...pbx.plan.directory_aliases import directory_account_id
    destination = directory_account_id(entry)
    outbound = ""
    if getattr(decision, "action", None) == "trunk":
        outbound = getattr(decision, "trunk_id", "") or getattr(invite, "outbound_trunk_id", "")
    return {**identity_fields(invite),
        "source_account_username": source, "dest_account_username": destination,
        "source_extension": str(getattr(invite, 'source_extension', '') or ''),
        "dest_extension": str(getattr(entry, 'extension', '') or ''),
        **({"outbound_trunk_id": outbound} if outbound else {}),
        "caller": invite.caller, "callee": target,
        "destination": str(getattr(entry, "display_name", "") or target),
        "called_extension": routing_target if trunk_invite else str(getattr(entry, "extension", "") or routing_target),
        "ingress": "trunk" if trunk_invite else "extension"}


def has_native_route_window(hass, invite, decision=None, *, trunk_invite=False, default_destination=""):
    """An attached native trigger is an explicit, scoped initial-route request."""
    from ..configuration.const import DOMAIN

    registration = getattr(hass, "data", {}).get(DOMAIN, {}).get("registration")
    filters = getattr(registration, "route_trigger_filters", {})
    snapshot = route_window_snapshot(invite, decision, trunk_invite=trunk_invite,
                                     default_destination=default_destination)
    return any(matches_call(snapshot, options, hass=hass) for options in filters.values())
