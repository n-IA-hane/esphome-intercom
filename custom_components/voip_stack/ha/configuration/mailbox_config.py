"""Canonical per-phone voicemail settings and their initialization boundary."""

from __future__ import annotations

from collections.abc import Mapping
import math

INITIAL_MAILBOX_MAX_SECONDS = 180
MAILBOX_MAX_SECONDS_LIMITS = (0, 3600)


from typing import TYPE_CHECKING

from .account_records import phone_subentry_by_endpoint_id
from .entry import config_entry

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def mailbox_settings(hass: HomeAssistant, endpoint_id: str) -> dict[str, object]:
    entry = config_entry(hass)
    if entry is None:
        return {}
    record = phone_subentry_by_endpoint_id(entry, endpoint_id)
    if record is not None:
        return dict(record.data.get("voicemail", {}))
    return {}


def validate_mailbox_settings(data) -> dict:
    """Validate saved mailbox durations without choosing a runtime value."""
    if not isinstance(data, Mapping):
        raise ValueError("Invalid mailbox configuration")
    result = dict(data)
    if result.get("enabled") or "max_seconds" in result:
        value = result.get("max_seconds")
        minimum, maximum = MAILBOX_MAX_SECONDS_LIMITS
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not minimum <= value <= maximum or not math.isfinite(value)):
            raise ValueError(f"Mailbox message duration must be between {minimum} and {maximum} seconds")
    return result


def initial_mailbox_settings(data=None) -> dict:
    """Materialize an absent maximum when creating or migrating a mailbox."""
    if data is not None and not isinstance(data, Mapping):
        raise ValueError("Invalid mailbox configuration")
    result = dict(data or {})
    result.setdefault("max_seconds", INITIAL_MAILBOX_MAX_SECONDS)
    return validate_mailbox_settings(result)
