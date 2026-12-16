# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Parking configuration and feature addresses, independent of call state."""

import math

from ...pbx.plan.ringing_policy import RINGING_TIMEOUT_LIMITS
from ...pbx.park import PARKING_TIMEOUT_LIMITS
from ...pbx.plan.parking_address import parking_addresses, parse_parking_address

PARKING_DURATION_LIMITS = {"timeout": PARKING_TIMEOUT_LIMITS, "return_timeout": RINGING_TIMEOUT_LIMITS}


def parking_settings(hass):
    from .entry import config_entry

    entry = config_entry(hass)
    if entry is None:
        return {"enabled": False, "unavailable_reason": "not_ready"}
    try:
        settings = normalize_parking_config(entry.data.get("parking", {}))
    except (TypeError, ValueError):
        return {"enabled": False, "unavailable_reason": "invalid_configuration"}
    from .config_validation import entry_route_mappings
    mappings = entry_route_mappings(entry, entry.data, include_features=False)
    conflict = parking_namespace_conflicts(settings, mappings)
    return {**settings, "enabled": not conflict,
            "unavailable_reason": "route_conflict" if conflict else ""}


def parking_address(hass, target: str) -> tuple[str, str] | None:
    """Translate a configured feature address without deciding Call ownership."""
    return parse_parking_address(parking_settings(hass), target)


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


def parking_namespace_conflicts(settings, mappings):
    from .config_validation import ROUTE_ALIAS_FIELDS, mapping_group_values
    from ...pbx.plan.mailbox_address import parse_mailbox_address

    if any(parse_mailbox_address(value) is not None for value in (settings["access"], *settings["slots"])):
        return True
    return any(parse_parking_address(settings, value) is not None
               for item in mappings
               for value in (*(item.get(field) for field in ROUTE_ALIAS_FIELDS), *mapping_group_values(item)))
