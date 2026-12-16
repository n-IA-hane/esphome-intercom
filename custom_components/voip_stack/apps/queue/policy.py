# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Immutable queue policy shared by configuration and queue execution."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
import math

from ...pbx.plan.ringing_policy import RINGING_TIMEOUT_LIMITS

# Canonical bounds consumed by validation and the blocked-migration Repair.
QUEUE_DURATION_LIMITS = {
    "max_wait": (0, 3600),
    "ring_timeout": RINGING_TIMEOUT_LIMITS,
    "no_agent_wait": (0, 120),
    "retry_delay": (0.1, 120),
    "wrap_up": (0, 3600),
}


@dataclass(frozen=True, slots=True)
class QueuePolicy:
    """Queue behavior with durations supplied by its persisted configuration."""

    max_wait: float
    no_agent_wait: float
    retry_delay: float
    wrap_up: float
    enabled: bool = True
    max_waiting: int = 10
    ring_timeout: float | None = None
    fallback: str = ""
    hold_media: str = ""
    strategy: str = "ring_all"
    agent_order: tuple[str, ...] = ()
    auto_pause_after: int = 0
    fallback_full: str = ""
    fallback_timeout: str = ""
    fallback_no_agents: str = ""
    fallback_disabled: str = ""
    fallback_removed: str = ""

    def fallback_for(self, reason: str) -> str:
        destinations = {"full": self.fallback_full, "timeout": self.fallback_timeout,
            "no_agents": self.fallback_no_agents, "disabled": self.fallback_disabled,
            "removed": self.fallback_removed}
        return destinations.get(reason.removeprefix("queue_"), "") or self.fallback

    @classmethod
    def from_data(cls, data: Mapping[str, object] | None) -> QueuePolicy:
        """Validate saved declarations completely before changing the live queue."""
        values = data or {}
        if set(values) - {item.name for item in fields(cls)}:
            raise ValueError("Unknown queue setting")
        required = {"max_wait", "no_agent_wait", "retry_delay", "wrap_up"}
        if missing := required - values.keys():
            raise ValueError(f"Missing configured queue durations: {', '.join(sorted(missing))}")

        def duration(name: str) -> float:
            value = values[name]
            minimum, maximum = QUEUE_DURATION_LIMITS[name]
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not minimum <= value <= maximum or not math.isfinite(value)):
                raise ValueError(f"{name} must be between {minimum} and {maximum}")
            return value

        def destination(name: str, default: str) -> str:
            value = values.get(name, default)
            if not isinstance(value, str) or len(value) > 256:
                raise ValueError(f"{name} must be a destination of at most 256 characters")
            return value

        defaults = cls(max_wait=duration("max_wait"), no_agent_wait=duration("no_agent_wait"),
                       retry_delay=duration("retry_delay"), wrap_up=duration("wrap_up"))
        order = values.get("agent_order", defaults.agent_order)
        if not isinstance(order, (list, tuple)) or len(order) > 128:
            raise ValueError("agent_order must contain configured phone identities")
        agents: dict[str, None] = {}
        for agent in order:
            if not isinstance(agent, str) or not agent or len(agent) > 256:
                raise ValueError("agent_order must contain configured phone identities")
            agents[agent] = None

        strategy = values.get("strategy", defaults.strategy)
        if not isinstance(strategy, str) or strategy not in {"ring_all", "round_robin", "longest_idle", "ordered"}:
            raise ValueError("Unknown queue strategy")
        enabled = values.get("enabled", defaults.enabled)
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean")
        limit = values.get("max_waiting", defaults.max_waiting)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 64:
            raise ValueError("max_waiting must be between 1 and 64")
        misses = values.get("auto_pause_after", defaults.auto_pause_after)
        if isinstance(misses, bool) or not isinstance(misses, int) or not 0 <= misses <= 100:
            raise ValueError("auto_pause_after must be 0 (disabled) or between 1 and 100")
        music = values.get("hold_media", defaults.hold_media)
        if not isinstance(music, str) or len(music) > 2048:
            raise ValueError("hold_media must be an audio URI of at most 2048 characters")
        return replace(defaults, strategy=strategy, enabled=enabled, max_waiting=limit,
            ring_timeout=duration("ring_timeout") if values.get("ring_timeout") is not None else None,
            auto_pause_after=misses, hold_media=music, agent_order=tuple(agents),
            fallback=destination("fallback", defaults.fallback),
            fallback_full=destination("fallback_full", defaults.fallback_full),
            fallback_timeout=destination("fallback_timeout", defaults.fallback_timeout),
            fallback_no_agents=destination("fallback_no_agents", defaults.fallback_no_agents),
            fallback_disabled=destination("fallback_disabled", defaults.fallback_disabled),
            fallback_removed=destination("fallback_removed", defaults.fallback_removed))
