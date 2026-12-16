# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bounded membership values and reconciliation facts, independent of HA I/O."""

from __future__ import annotations

from collections.abc import Sequence

MAX_QUEUE_LIST_BYTES = 240
GROUP_MEMBERSHIP_VERSION = "group_membership_version"
CONF_ESPHOME_PHONE_MEMBERSHIPS = "esphome_phone_memberships"
MEMBERSHIP_FIELDS = {"queue": "queues", "ring": "ring_group"}


def _normalize_membership_names(value: object, *, name_bytes: int, list_bytes: int) -> tuple[str, ...]:
    if value is None:
        return ()
    values: Sequence[object]
    if isinstance(value, str):
        values = value.split(",")
    elif isinstance(value, (list, tuple)):
        values = value
    else:
        raise ValueError("Queues must be names or extensions separated by commas")
    result = []
    seen = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError("Queue names must be text")
        name = raw.strip()
        if not name:
            continue
        if any(ord(char) < 32 or ord(char) == 127 or char in "|,;" for char in name):
            raise ValueError("Queue names cannot contain control characters or delimiters")
        if len(name.encode("utf-8")) > name_bytes:
            raise ValueError(f"Membership names cannot exceed {name_bytes} bytes")
        if name.casefold() not in seen:
            result.append(name)
            seen.add(name.casefold())
    if len(", ".join(result).encode("utf-8")) > list_bytes:
        raise ValueError(f"Membership declarations cannot exceed {list_bytes} bytes")
    return tuple(result)


def normalize_phone_queues(value: object) -> tuple[str, ...]:
    """Bound new queue declarations without restricting existing ring groups."""
    return _normalize_membership_names(value, name_bytes=32, list_bytes=MAX_QUEUE_LIST_BYTES)


def membership_names(field: str, value: object) -> tuple[str, ...]:
    if field not in {*MEMBERSHIP_FIELDS.values(), "conference_group"}:
        raise ValueError("Unsupported phone membership field")
    return (_normalize_membership_names(value, name_bytes=255, list_bytes=255)
            if field != "queues" else normalize_phone_queues(value))


def membership_value(field: str, value: object) -> tuple[str, ...] | str:
    """Normalize a canonical phone field, independently from group devices."""
    names = membership_names(field, value)
    return names if field == "queues" else ", ".join(names)
