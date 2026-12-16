# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Pure construction of PBX dial targets and ring policy."""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Mapping

from .ring_settings import ForkStrategy
from . import ringing_policy
from .routing import RouteAction, RouteDecision
from .ring_settings import InvalidRingSetting, RingSettings


@dataclass(frozen=True, slots=True)
class RingPolicy:
    """Bounded forking policy resolved before any signaling starts."""

    strategy: ForkStrategy = ForkStrategy.PARALLEL
    overall_timeout: float = float("inf")
    step_timeout: float | None = None
    member_tiers: Mapping[str, int] = field(default_factory=dict)
    tier_strategies: Mapping[int, ForkStrategy] = field(default_factory=dict)

    @classmethod
    def from_metadata(cls, metadata: Mapping[str, object] | None, *, default_timeout: float | None = None,
                      timeout_override: float | None = None) -> "RingPolicy":
        return cls.from_settings(RingSettings.from_record(metadata or {}), default_timeout=default_timeout,
                                 timeout_override=timeout_override)

    @classmethod
    def from_settings(cls, settings: RingSettings | InvalidRingSetting | None, *,
                      default_timeout: float | None = None,
                      timeout_override: float | None = None) -> RingPolicy:
        """Resolve the admitted group's inherited or overridden ringing budget."""
        if settings is None:
            raise ValueError("ring step_timeout must be positive and finite")
        if isinstance(settings, InvalidRingSetting):
            raise ValueError(settings.reason)
        inherited = settings.overall_timeout is None
        configured = default_timeout if inherited else settings.overall_timeout
        if timeout_override is not None:
            configured = timeout_override
        if isinstance(configured, InvalidRingSetting):
            raise ValueError(configured.reason)
        minimum, maximum = ringing_policy.RINGING_TIMEOUT_LIMITS
        if configured is not None and (isinstance(configured, bool)
                or not isinstance(configured, (int, float)) or not math.isfinite(configured)
                or not minimum <= configured <= maximum):
            raise ValueError(f"ring overall_timeout must be {minimum} (unlimited) or up to {maximum} seconds")
        overall_timeout = float(configured) if configured else float("inf")
        step_timeout = settings.step_timeout
        if inherited or timeout_override is not None:
            step_timeout = min(step_timeout, overall_timeout)
        elif step_timeout > overall_timeout:
            raise ValueError("ring step_timeout must be no longer than overall_timeout")
        return cls(settings.strategy, overall_timeout, step_timeout,
                   dict(settings.member_tiers), dict(settings.tier_strategies))


def resolve_route_ring_policy(config: Mapping[str, object], decision: RouteDecision, *,
                             endpoint: ringing_policy.AccountRingingPolicy | None = None,
                             account_policy: RingPolicy | None = None,
                             override: float | None = None) -> RingPolicy:
    """Resolve one business deadline for initial Dial and later route changes.

    A logical account owns its deadline even when it expands to several SIP
    Contacts and HA documents. Real groups retain their configured tier policy.
    An explicit action duration overrides either; zero remains unlimited.
    """
    selected = override if override is not None else decision.ringing_timeout
    if decision.action is RouteAction.GROUP and account_policy is None:
        return RingPolicy.from_settings(
            decision.entry.ring_settings if decision.entry is not None else None,
            default_timeout=ringing_policy.resolve_ringing_timeout(config),
            timeout_override=selected,
        )
    timeout = ringing_policy.resolve_ringing_timeout(config, account=endpoint, override=selected)
    return replace(account_policy or RingPolicy(),
        overall_timeout=float("inf") if timeout is None else timeout)
