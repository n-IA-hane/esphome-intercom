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

QUEUE_CRITERIA = ("always", "logged_in", "online", "ready", "custom")
QUEUE_EXCLUSIONS = ("paused", "offline", "busy", "dnd", "ringing", "reserved", "wrap_up")
QUEUE_PROMPTS = ("welcome", "periodic", "position", "join_empty", "no_agents", "timeout",
                 "key", "full", "disabled", "removed", "login", "logout", "pause", "resume")


@dataclass(frozen=True, slots=True)
class QueuePrompt:
    """One finite recording or one text to speak for a specific queue event."""

    event: str
    message: str = ""
    media: str = ""
    position: int = 0


@dataclass(frozen=True, slots=True)
class AgentLevel:
    """An account joins offers from its level onwards."""

    phone: str
    level: int


def _integer(value: object, minimum: int, maximum: int) -> int:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not minimum <= value <= maximum or int(value) != value):
        raise ValueError(f"Expected a whole number between {minimum} and {maximum}")
    return int(value)


def _text(value: object, limit: int = 256) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f"Expected at most {limit} characters")
    return value.strip()


def _levels(rows: object) -> tuple[AgentLevel, ...]:
    if not isinstance(rows, (list, tuple)) or len(rows) > 128:
        raise ValueError("Invalid agent levels")
    result: dict[str, AgentLevel] = {}
    for row in rows:
        if not isinstance(row, Mapping) or set(row) != {"phone", "level"}:
            raise ValueError("Each level requires a phone and a level")
        phone = _text(row["phone"])
        if not phone or phone in result:
            raise ValueError("Choose each phone once")
        result[phone] = AgentLevel(phone, _integer(row["level"], 1, 16))
    return tuple(result.values())


def _prompts(rows: object, tts: str) -> tuple[QueuePrompt, ...]:
    if not isinstance(rows, (list, tuple)) or len(rows) > len(QUEUE_PROMPTS) + 64:
        raise ValueError("Invalid queue announcements")
    result: dict[tuple[str, int], QueuePrompt] = {}
    for row in rows:
        if not isinstance(row, Mapping) or set(row) - {"event", "message", "media", "position"}:
            raise ValueError("Invalid announcement fields")
        event = _text(row.get("event"))
        position = _integer(row.get("position", 0), 0, 64)
        if event not in QUEUE_PROMPTS or (event, position) in result or (position and event != "position"):
            raise ValueError("Choose one announcement per event or position")
        message = _text(row.get("message", ""), 1024)
        media = _text(row.get("media", ""), 2048)
        if bool(message) == bool(media) or message and not tts:
            raise ValueError("Choose a recording or a message with a text-to-speech provider")
        result[event, position] = QueuePrompt(event, message, media, position)
    return tuple(result.values())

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
    join_when: str = "always"
    stay_when: str = "online"
    join_exclude: tuple[str, ...] = ("paused", "offline")
    stay_exclude: tuple[str, ...] = ("paused", "offline")
    join_wait: float = 0
    fallback_join_empty: str = ""
    exit_key: str = ""
    fallback_key: str = ""
    agent_levels: tuple[AgentLevel, ...] = ()
    escalate_after: float = 0
    skip_empty_levels: bool = False
    announcement_tts: str = ""
    announcement_language: str = ""
    announcement_interval: float = 30
    announcements: tuple[QueuePrompt, ...] = ()
    waiting_tone: bool = False

    @property
    def has_waiting_prompts(self) -> bool:
        return any(item.event in {"position", "periodic"} for item in self.announcements)

    @property
    def use_waiting_tone(self) -> bool:
        return self.waiting_tone and not self.hold_media

    def prompt(self, event: str, position: int = 0) -> QueuePrompt | None:
        match = None
        for item in self.announcements:
            if item.event == event:
                if item.position == position:
                    return item
                if not item.position:
                    match = item
        return match

    def _fallbacks(self) -> dict[str, str]:
        return {"full": self.fallback_full, "timeout": self.fallback_timeout,
            "no_agents": self.fallback_no_agents, "disabled": self.fallback_disabled,
            "removed": self.fallback_removed, "key": self.fallback_key,
            "join_empty": self.fallback_join_empty or self.fallback_no_agents}

    def fallback_for(self, reason: str) -> str:
        return self._fallbacks().get(reason.removeprefix("queue_"), "") or self.fallback

    def fallback_destinations(self) -> set[str]:
        """Return each distinct destination reachable through a configured exit."""
        return {target or self.fallback for target in self._fallbacks().values()} - {""}

    @classmethod
    def from_data(cls, data: Mapping[str, object] | None) -> QueuePolicy:
        """Validate saved declarations completely before changing the live queue."""
        values = data or {}
        if set(values) - {item.name for item in fields(cls)}:
            raise ValueError("Unknown queue setting")
        required = {"max_wait", "no_agent_wait", "retry_delay", "wrap_up"}
        if missing := required - values.keys():
            raise ValueError(f"Missing configured queue durations: {', '.join(sorted(missing))}")

        def duration(name: str, default: float = 0, bounds: tuple[float, float] | None = None) -> float:
            value = values.get(name, default)
            minimum, maximum = bounds or QUEUE_DURATION_LIMITS[name]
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
        waiting_tone = values.get("waiting_tone", defaults.waiting_tone)
        if not isinstance(waiting_tone, bool):
            raise ValueError("waiting_tone must be a boolean")
        def exclusions(field: str) -> tuple[str, ...]:
            items = values.get(field, getattr(defaults, field))
            if (not isinstance(items, (list, tuple)) or len(items) > len(QUEUE_EXCLUSIONS)
                    or any(item not in QUEUE_EXCLUSIONS for item in items)):
                raise ValueError("Invalid queue exclusion")
            return tuple(dict.fromkeys(items))

        join = _text(values.get("join_when", defaults.join_when))
        stay = _text(values.get("stay_when", defaults.stay_when))
        if join not in QUEUE_CRITERIA or stay not in QUEUE_CRITERIA:
            raise ValueError("Unknown queue admission or waiting condition")
        skip = values.get("skip_empty_levels", False)
        if not isinstance(skip, bool):
            raise ValueError("skip_empty_levels must be a boolean")
        key = _text(values.get("exit_key", ""), 1)
        if key and key not in "0123456789*#":
            raise ValueError("Choose a single keypad exit key")
        tts = _text(values.get("announcement_tts", ""))
        if tts and (not tts.startswith("tts.") or not tts[4:]):
            raise ValueError("Select a text-to-speech entity")
        return replace(defaults, strategy=strategy, enabled=enabled, max_waiting=limit,
            join_when=join, stay_when=stay, join_wait=duration("join_wait", bounds=(0, 120)),
            join_exclude=exclusions("join_exclude"), stay_exclude=exclusions("stay_exclude"),
            fallback_join_empty=destination("fallback_join_empty", ""), exit_key=key,
            fallback_key=destination("fallback_key", ""), skip_empty_levels=skip,
            agent_levels=_levels(values.get("agent_levels", ())),
            escalate_after=duration("escalate_after", bounds=(0, 3600)),
            announcement_interval=duration("announcement_interval", 30, (1, 3600)),
            announcement_tts=tts, announcement_language=_text(values.get("announcement_language", ""), 64),
            announcements=_prompts(values.get("announcements", ()), tts),
            ring_timeout=duration("ring_timeout") if values.get("ring_timeout") is not None else None,
            auto_pause_after=misses, hold_media=music, waiting_tone=waiting_tone, agent_order=tuple(agents),
            fallback=destination("fallback", defaults.fallback),
            fallback_full=destination("fallback_full", defaults.fallback_full),
            fallback_timeout=destination("fallback_timeout", defaults.fallback_timeout),
            fallback_no_agents=destination("fallback_no_agents", defaults.fallback_no_agents),
            fallback_disabled=destination("fallback_disabled", defaults.fallback_disabled),
            fallback_removed=destination("fallback_removed", defaults.fallback_removed))
