# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve configured ringing budgets without owning calls or protocol timers."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Protocol

from ..account.phone_policy import PhonePolicy


class AccountRingingPolicy(Protocol):
    @property
    def policy(self) -> PhonePolicy: ...


CONF_DEFAULT_RINGING_TIMEOUT = "default_ringing_timeout"
# Validation metadata is shared by policy readers and recovery guidance.
# These are bounds, never configured durations or runtime fallbacks.
RINGING_TIMEOUT_LIMITS = (0, 3600)
RING_STEP_TIMEOUT_MINIMUM = 0


def validate_ringing_timeout(value: object, *, inherit: bool = False) -> float | None:
    """Preserve the difference between inheritance, unlimited and finite values."""
    if value is None and inherit:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Ringing timeout must be a number of seconds")
    minimum, maximum = RINGING_TIMEOUT_LIMITS
    if not math.isfinite(value) or not minimum <= value <= maximum:
        raise ValueError(f"Ringing timeout must be between {minimum} and {maximum} seconds; 0 is unlimited")
    return float(value)


def resolve_ringing_timeout(config: Mapping[str, object], *, account: AccountRingingPolicy | None = None,
                            override: object = None) -> float | None:
    """Resolve one attempt, returning None only for an unlimited deadline.

    None at a configuration boundary inherits; explicit zero overrides a
    positive parent. The runtime never invents a positive configured value.
    """
    value = override
    if value is None and account is not None:
        value = account.policy.ringing_timeout
    if value is None:
        value = config.get(CONF_DEFAULT_RINGING_TIMEOUT)
    if value is None:
        return None
    value = validate_ringing_timeout(value)
    return value or None


def cap_ringing_timeout(timeout: float | None, *caps: float | None) -> float | None:
    """Apply enclosing finite budgets without treating unlimited as zero."""
    finite = [value for value in (timeout, *caps) if value is not None]
    return min(finite) if finite else None
