# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Immutable, persisted phone policies, independent of call execution.

Policies describe defaults for future calls. They do not own timers, media or
automation controllers; those remain resources of the existing call session.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
import math


class DestinationKind(StrEnum):
    CONTACT = "contact"
    MOBILE = "mobile"
    VOICEMAIL = "voicemail"
    HANGUP = "hangup"


@dataclass(frozen=True, slots=True)
class PhoneDestination:
    """A resolver target, a stable mailbox endpoint, or explicit termination."""

    kind: DestinationKind
    target: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", DestinationKind(self.kind))
        if not isinstance(self.target, str):
            raise ValueError("destination target must be text")
        object.__setattr__(self, "target", self.target.strip())
        if self.kind is DestinationKind.HANGUP:
            if self.target:
                raise ValueError("hangup cannot have a destination")
        elif not self.target:
            raise ValueError("a destination is required")
        elif self.kind is DestinationKind.MOBILE and (
            len(self.target) != 32 or any(c not in "0123456789abcdef" for c in self.target)
        ):
            raise ValueError("Select an existing mobile number")

    @classmethod
    def from_data(cls, data: object) -> PhoneDestination:
        if not isinstance(data, Mapping) or set(data) - {"kind", "target"}:
            raise ValueError("invalid phone destination")
        return cls(kind=DestinationKind(data.get("kind", "contact")), target=data.get("target", ""))

    def as_data(self) -> dict[str, str]:
        return {"kind": self.kind.value, "target": self.target}


@dataclass(frozen=True, slots=True)
class PhonePolicy:
    """Missing limits inherit; zero is unlimited; fallbacks are independent."""

    always: PhoneDestination | None = None
    busy: PhoneDestination | None = None
    unavailable: PhoneDestination | None = None
    no_answer: PhoneDestination | None = None
    external_blocked: PhoneDestination | None = None
    ringing_timeout: float | None = None
    outbound_trunk_id: str = ""
    outbound_caller_id: str = ""
    outbound_caller_name: str = ""

    def __post_init__(self) -> None:
        for name, value in self.destinations():
            if value is not None and not isinstance(value, PhoneDestination):
                raise ValueError(f"{name} must be a phone destination")
        timeout = self.ringing_timeout
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
                raise ValueError("ringing_timeout must be seconds or null")
            if not math.isfinite(timeout) or not 0 <= timeout <= 3600:
                raise ValueError("ringing_timeout must be between 0 and 3600 seconds")
        if not isinstance(self.outbound_trunk_id, str):
            raise ValueError("outbound_trunk_id must be text")
        object.__setattr__(self, "outbound_trunk_id", self.outbound_trunk_id.strip())
        from .identity import identity_text

        object.__setattr__(self, "outbound_caller_id", identity_text(
            self.outbound_caller_id, "outbound caller ID", user=True))
        object.__setattr__(self, "outbound_caller_name", identity_text(
            self.outbound_caller_name, "outbound caller name"))

    @classmethod
    def from_data(cls, data: object | None) -> PhonePolicy:
        if data is None:
            return cls()
        allowed = {"always", "busy", "unavailable", "no_answer", "external_blocked", "ringing_timeout", "outbound_trunk_id",
                   "outbound_caller_id", "outbound_caller_name"}
        if not isinstance(data, Mapping) or set(data) - allowed:
            raise ValueError("invalid phone policy fields")
        def destination(key: str) -> PhoneDestination | None:
            value = data.get(key)
            return PhoneDestination.from_data(value) if value is not None else None

        return cls(always=destination("always"), busy=destination("busy"),
            unavailable=destination("unavailable"), no_answer=destination("no_answer"),
            external_blocked=destination("external_blocked"),
            ringing_timeout=data.get("ringing_timeout"), outbound_trunk_id=data.get("outbound_trunk_id", ""),
            outbound_caller_id=data.get("outbound_caller_id", ""), outbound_caller_name=data.get("outbound_caller_name", ""))

    def destinations(self) -> tuple[tuple[str, PhoneDestination | None], ...]:
        return (("always", self.always), ("busy", self.busy), ("unavailable", self.unavailable),
                ("no_answer", self.no_answer), ("external_blocked", self.external_blocked))

    def rekey_destinations(self, mapping: Mapping[str, str]) -> PhonePolicy:
        def moved(value: PhoneDestination | None) -> PhoneDestination | None:
            if value is None or value.kind is DestinationKind.MOBILE or value.target not in mapping:
                return value
            return replace(value, target=mapping[value.target])

        return replace(self, always=moved(self.always), busy=moved(self.busy),
            unavailable=moved(self.unavailable), no_answer=moved(self.no_answer), external_blocked=moved(self.external_blocked))

    def as_data(self) -> dict[str, object]:
        values: dict[str, object] = {name: value.as_data() for name, value in self.destinations()
                                     if value is not None}
        if self.ringing_timeout is not None:
            values["ringing_timeout"] = self.ringing_timeout
        if self.outbound_trunk_id:
            values["outbound_trunk_id"] = self.outbound_trunk_id
        if self.outbound_caller_id:
            values["outbound_caller_id"] = self.outbound_caller_id
        if self.outbound_caller_name:
            values["outbound_caller_name"] = self.outbound_caller_name
        return values

    def public_data(self) -> dict[str, object]:
        """Expose mobile routing without publishing the contact's private key or digits."""
        values = self.as_data()
        for field, rule in self.destinations():
            if rule is not None and rule.kind is DestinationKind.MOBILE:
                values[field] = {"kind": "mobile"}
        return values

    @property
    def requires_ha_routing(self) -> bool:
        return any((self.always, self.busy, self.unavailable, self.no_answer))

    def before_ringing(
        self, *, busy: bool, unavailable: bool, group_member: bool = False
    ) -> PhoneDestination | None:
        """Select one default; automation and authorization precede this step.

        Group owners select their own fallback. A member's mailbox must not
        answer automatically while other members are still ringing.
        """
        if group_member:
            return None
        if self.always is not None:
            return self.always
        if busy:
            return self.busy
        if unavailable:
            return self.unavailable
        return None
