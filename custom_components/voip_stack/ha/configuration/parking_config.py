# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Parking configuration and feature addresses, independent of call state."""

from __future__ import annotations

import math
from typing import TYPE_CHECKING

from ...pbx.plan.roster import RosterEntry
from ...pbx.plan.routing import ParkingDestination, ParkingMode, RouteAction, RouteDecision

from ...pbx.plan.ringing_policy import RINGING_TIMEOUT_LIMITS
from ...pbx.park import PARKING_TIMEOUT_LIMITS
from ...pbx.plan.parking_address import parking_addresses, parse_parking_address

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

PARKING_DURATION_LIMITS = {"timeout": PARKING_TIMEOUT_LIMITS, "return_timeout": RINGING_TIMEOUT_LIMITS}


def parking_settings(hass):
    from .entry import config_entry

    entry = config_entry(hass)
    if entry is None:
        return {"enabled": False, "unavailable_reason": "not_ready"}
    runtime = getattr(entry, "runtime_data", None)
    # Before setup installs the HA update listener, and during reconciliation,
    # there is no stable configuration revision to cache against.
    if not getattr(runtime, "entry_configuration_signature", None):
        return _validated_settings(entry)
    contacts = runtime.contacts
    revision = getattr(contacts, "revision", None)
    if contacts is not None and not revision:
        return _validated_settings(entry)
    # The listener advances entry_update_revision synchronously on parent and
    # subentry edits. The contact store and runtime-only routes can change
    # independently, including while a deleted account still owns its aliases.
    registry = runtime.endpoints
    key = (
        runtime.entry_update_revision, entry.modified_at, revision,
        frozenset(registry.pending_removals), registry.route_signature,
    )
    cached = runtime.parking_validation
    if cached is None or cached[0] != key:
        cached = runtime.parking_validation = (key, _validated_settings(entry))
    # Public callers own the returned mapping and its mutable list of slots.
    result = cached[1].copy()
    if "slots" in result:
        result["slots"] = result["slots"].copy()
    return result


def _validated_settings(entry):
    try:
        settings = normalize_parking_config(entry.data.get("parking", {}))
    except (TypeError, ValueError):
        return {"enabled": False, "unavailable_reason": "invalid_configuration"}
    from .config_validation import entry_route_mappings
    mappings = entry_route_mappings(entry, entry.data)
    conflict = parking_namespace_conflicts(settings, mappings)
    return {**settings, "enabled": not conflict,
            "unavailable_reason": "route_conflict" if conflict else ""}


def parking_address(hass, target: str) -> tuple[str, str] | None:
    """Translate a configured feature address without deciding Call ownership."""
    return parse_parking_address(parking_settings(hass), target)


def parking_contact(slot: str) -> RosterEntry:
    return RosterEntry("park." + slot, name=f"Parking {slot}".strip())


def resolve_parking_route(hass: HomeAssistant, target: str) -> RouteDecision | None:
    """Supply a typed parking Step input and independent presentation contact."""
    address = parking_address(hass, target)
    if address is None:
        return None
    mode, slot = address
    return RouteDecision(
        RouteAction.PARKING, target=str(target), source="builtin",
        entry=RosterEntry(str(target), name=parking_contact(slot).display_name),
        parking=ParkingDestination(ParkingMode(mode), slot),
    )


def normalize_parking_config(value):
    result = dict(parking_addresses(value))
    for name, (minimum, maximum) in PARKING_DURATION_LIMITS.items():
        number = value.get(name)
        if name == "return_timeout" and number is None:
            result[name] = None
            continue
        if isinstance(number, bool) or not isinstance(number, (int, float)) or not minimum <= number <= maximum or not math.isfinite(number):
            residence = PARKING_DURATION_LIMITS["timeout"]
            ringing = PARKING_DURATION_LIMITS["return_timeout"]
            raise ValueError(f"Parking residence is {residence[0]}..{residence[1]} seconds; "
                             f"return ringing is {ringing[0]}..{ringing[1]} or inherited")
        result[name] = number
    for name in ("return_destination", "hold_media"):
        item = value.get(name, "")
        if not isinstance(item, str) or len(item) > 2048:
            raise ValueError("Invalid parking destination or hold media")
        result[name] = item.strip()
    return result


def parking_namespace_conflicts(settings, mappings, codes=None):
    from .config_validation import (
        ROUTE_ALIAS_FIELDS, mailbox_codes_for_routes, mailbox_namespace_conflicts, mapping_group_values,
    )

    mappings = tuple(mappings)
    codes = codes or mailbox_codes_for_routes(mappings)
    if mailbox_namespace_conflicts(({"parking_feature_routes": settings},), codes):
        return True
    return any(parse_parking_address(settings, value) is not None
               for item in mappings
               for value in (*(item.get(field) for field in ROUTE_ALIAS_FIELDS), *mapping_group_values(item)))
