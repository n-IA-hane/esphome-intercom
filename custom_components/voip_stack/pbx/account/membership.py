"""Bounded membership values and reconciliation facts, independent of HA I/O."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TypedDict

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
    if field not in MEMBERSHIP_FIELDS.values():
        raise ValueError("Unsupported phone membership field")
    return (_normalize_membership_names(value, name_bytes=255, list_bytes=255)
            if field == "ring_group" else normalize_phone_queues(value))


def membership_value(field: str, value: object) -> tuple[str, ...] | str:
    """Normalize a canonical phone field, independently from group devices."""
    names = membership_names(field, value)
    return names if field == "queues" else ", ".join(names)


def membership_text(field: str, value: object) -> str:
    return ", ".join(membership_names(field, value))


def normalize_membership_tracking(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {key: membership_text(key, item) for key, item in value.items()
            if key in MEMBERSHIP_FIELDS.values()}


class MembershipObservation(TypedDict, total=False):
    """Fields published together when native phone membership is observed."""
    queues: tuple[str, ...]
    ring_group: str
    membership_pending: dict[str, str]
    membership_observed: dict[str, str]


def observe_native_membership(record: Mapping[str, object], field: str, value: object, *,
                              allow_change: bool = False) -> MembershipObservation:
    """An HA desire survives snapshots; only live changes can replace it.

    Native text has no revision token. A change made locally while HA is
    offline therefore cannot override a previously observed HA-owned value.
    """
    observed = normalize_membership_tracking(record.get("membership_observed"))
    pending = normalize_membership_tracking(record.get("membership_pending"))
    incoming = membership_text(field, value)
    canonical = membership_text(field, record.get(field))
    if field not in pending and (field not in observed or allow_change):
        canonical = incoming
    if incoming == canonical:
        pending.pop(field, None)
    else:
        pending[field] = canonical
    observed[field] = incoming
    update: MembershipObservation = {"membership_pending": pending, "membership_observed": observed}
    if field == "queues":
        update["queues"] = normalize_phone_queues(canonical)
    else:
        update["ring_group"] = membership_text(field, canonical)
    return update
