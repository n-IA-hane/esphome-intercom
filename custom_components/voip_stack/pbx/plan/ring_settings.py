# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Decode the saved ring policy before admitting a directory destination."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import math


class ForkStrategy(StrEnum):
    PARALLEL = "parallel"
    SEQUENTIAL = "sequential"


@dataclass(frozen=True, slots=True)
class InvalidRingSetting:
    """Defer invalid imported settings until their destination is selected."""

    reason: str


@dataclass(frozen=True, slots=True)
class RingSettings:
    strategy: ForkStrategy
    overall_timeout: float | InvalidRingSetting | None
    step_timeout: float
    member_tiers: tuple[tuple[str, int], ...]
    tier_strategies: tuple[tuple[int, ForkStrategy], ...]

    @classmethod
    def from_record(cls, record: Mapping[str, object]) -> RingSettings | InvalidRingSetting:
        """Capture a typed declaration while retaining inheritance and explicit zero."""
        from .ringing_policy import RINGING_TIMEOUT_LIMITS, RING_STEP_TIMEOUT_MINIMUM

        nested = record.get("ring_policy")
        values = {**record, **nested} if isinstance(nested, Mapping) else record
        try:
            strategy = ForkStrategy(str(values.get("strategy") or values.get("ring_strategy") or "parallel"))
            deadline = values.get("overall_timeout")
            if deadline is None:
                deadline = values.get("ring_timeout")
            minimum, maximum = RINGING_TIMEOUT_LIMITS
            if deadline is None:
                overall_timeout: float | InvalidRingSetting | None = None
            elif (isinstance(deadline, bool) or not isinstance(deadline, (float, int))
                    or not math.isfinite(deadline) or not minimum <= deadline <= maximum):
                overall_timeout = InvalidRingSetting(
                    f"ring overall_timeout must be {minimum} (unlimited) or up to {maximum} seconds")
            else:
                overall_timeout = float(deadline)

            step = values.get("step_timeout")
            if (isinstance(step, bool) or not isinstance(step, (int, float))
                    or not math.isfinite(step) or step <= RING_STEP_TIMEOUT_MINIMUM):
                return InvalidRingSetting("ring step_timeout must be positive and finite")
            members = {str(member).strip().lower(): _tier_number(tier)
                       for member, tier in _tier_entries(values.get("member_tiers"))}
            if any(tier < 0 for tier in members.values()):
                return InvalidRingSetting("ring member tiers must not be negative")
            tiers = {_tier_number(tier): ForkStrategy(str(mode))
                     for tier, mode in _tier_entries(values.get("tier_strategies"))}
            if any(tier < 0 for tier in tiers):
                return InvalidRingSetting("ring strategy tiers must not be negative")
        except (ValueError, TypeError, OverflowError) as error:
            return InvalidRingSetting(str(error))
        return cls(strategy, overall_timeout, float(step), tuple(members.items()), tuple(tiers.items()))


def _tier_entries(value: object) -> tuple[tuple[object, object], ...]:
    if not value:
        return ()
    if isinstance(value, Mapping):
        return tuple(value.items())
    if isinstance(value, (tuple, list)):
        entries: list[tuple[object, object]] = []
        for pair in value:
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise ValueError("Ring tiers require key and value pairs")
            entries.append((pair[0], pair[1]))
        return tuple(entries)
    raise ValueError("Ring tiers require a mapping")


def _tier_number(value: object) -> int:
    if isinstance(value, (int, float, str, bytes)):
        return int(value)
    raise ValueError("A ring tier requires a numeric value")
