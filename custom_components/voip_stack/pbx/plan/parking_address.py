# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Configured parking addressing and pickup syntax in the PBX destination namespace."""

from collections.abc import Iterable, Mapping
from functools import lru_cache
import re
from typing import TypedDict

from .feature_address import Feature, parse_feature_address


class ParkingAddresses(TypedDict):
    access: str
    slots: list[str]


DEFAULT_SLOTS = tuple(str(number) for number in range(701, 721))
_ADDRESS = re.compile(r"[A-Za-z0-9*#_-]{1,64}")


def parking_addresses(value: object) -> ParkingAddresses:
    """Read route identities without depending on a residence-time policy."""
    if not isinstance(value, dict):
        raise ValueError("Invalid parking configuration")
    access = str(value.get("access") or "700").strip()
    slots = tuple(str(item).strip() for item in value.get("slots", DEFAULT_SLOTS))
    if (not _ADDRESS.fullmatch(access) or not slots or len(slots) > 100
            or any(not _ADDRESS.fullmatch(slot) for slot in slots)
            or len({slot.casefold() for slot in slots}) != len(slots)
            or {access.casefold(), "park"} & {slot.casefold() for slot in slots}
            or any(value.casefold().startswith("*8") for value in (access, *slots))):
        raise ValueError("Choose a parking access code and up to 100 distinct slots")
    return {"access": access, "slots": list(slots)}


@lru_cache(maxsize=1)
def _slot_index(configured: tuple[str, ...]) -> dict[str, str]:
    """Share one case-insensitive lookup across all aliases of the same slot list."""
    return {slot.casefold(): slot for slot in configured}


def parse_parking_address(settings: Mapping[str, object], target: object) -> tuple[str, str] | None:
    if settings.get("enabled") is False:
        return None
    address = str(target or "").strip()
    raw = address.casefold()
    if "@" in raw or raw.startswith(("sip:", "sips:")):
        return None
    configured = settings.get("slots", DEFAULT_SLOTS)
    if not isinstance(configured, Iterable):
        raise TypeError("Parking slots must be iterable")
    slots = _slot_index(tuple(map(str, configured)))
    feature, selected = parse_feature_address(address) or (None, None)
    if raw == str(settings.get("access") or "700").casefold() or (feature is Feature.PARK and selected is None):
        return "deposit", ""
    if feature in {Feature.PARK, Feature.PICKUP} and selected is not None:
        slot = slots.get(selected.casefold())
        if feature is Feature.PARK:
            return ("deposit", slot) if slot else None
        return ("pickup", slot) if slot else ("directed_pickup", selected)
    if raw.startswith("*8"):
        return "directed_pickup", address[2:]
    return ("pickup", slots[raw]) if raw in slots else None
