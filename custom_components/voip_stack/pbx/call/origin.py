# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Immutable routing authority owned by a call, separate from HA variables."""

from __future__ import annotations

from dataclasses import dataclass, replace
from collections.abc import Collection
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .session import CallSession


@dataclass(frozen=True, slots=True)
class CallOrigin:
    """Immutable ingress facts used by routing and permissions."""

    ingress: str = ""
    origin: str = ""
    inbound_trunk_id: str = ""
    original_caller_account_username: str = ""

    def __post_init__(self) -> None:
        for key, value in (("ingress", self.ingress), ("origin", self.origin),
                           ("inbound_trunk_id", self.inbound_trunk_id),
                           ("original_caller_account_username", self.original_caller_account_username)):
            if not isinstance(value, str):
                raise TypeError("Routing origin fields must be strings")

    def as_metadata(self) -> dict[str, str]:
        """Project immutable ingress facts for a boundary payload."""
        return {key: value for key, value in (
            ("ingress", self.ingress), ("origin", self.origin),
            ("inbound_trunk_id", self.inbound_trunk_id),
            ("original_caller_account_username", self.original_caller_account_username)) if value}


@dataclass(frozen=True, slots=True)
class CallPermissions:
    endpoint_ids: tuple[str, ...] = ()
    registration_only_caller: str = ""
    external_participant: bool = False
    allowed_routes: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if isinstance(self.endpoint_ids, str) or any(not isinstance(value, str) for value in self.endpoint_ids):
            raise TypeError("Permission subjects must be endpoint identities")
        if not isinstance(self.registration_only_caller, str):
            raise TypeError("Registration-only caller must be an identity")
        if self.allowed_routes is not None and (
            not isinstance(self.allowed_routes, frozenset) or not all(isinstance(item, str) for item in self.allowed_routes)
        ):
            raise TypeError("A restricted call requires a frozen set of destination identities")
        object.__setattr__(self, "endpoint_ids", tuple(dict.fromkeys(
            value.strip() for value in self.endpoint_ids if value.strip()
        )))

    @classmethod
    def for_session(
        cls, session: CallSession | None, *, include_claims: bool = False
    ) -> CallPermissions:
        """Capture the existing participant restrictions of one Call."""
        if session is None:
            return cls()
        authority = session.routing_permissions
        participants = session.participants
        values = (*authority.endpoint_ids, participants.source_endpoint_id,
                  participants.dest_endpoint_id, participants.endpoint_id,
                  *(session.endpoint_claims if include_claims else ()))
        return replace(authority, endpoint_ids=tuple(dict.fromkeys(str(value) for value in values if value)),
                       external_participant=authority.external_participant or any(
                           leg.trunk_id and not leg.closed for leg in session.legs.values()))

    def retain_limits(self, previous: CallPermissions, origin: CallOrigin) -> CallPermissions:
        """A transfer may narrow but never widen an existing routing limit."""
        external = bool(previous.external_participant or self.external_participant
                        or origin.inbound_trunk_id or origin.ingress == "trunk" or origin.origin == "trunk")
        allowed = self.allowed_routes
        if previous.allowed_routes is not None:
            allowed = previous.allowed_routes if allowed is None else allowed & previous.allowed_routes
        if external == self.external_participant and allowed == self.allowed_routes:
            return self
        return replace(self, external_participant=external, allowed_routes=allowed)

    def permits_replacement(self, other: CallPermissions | None = None) -> bool:
        """A delegated or attended replacement cannot verify a new Plan destination."""
        return self.allowed_routes is None and (other is None or other.allowed_routes is None)

    @classmethod
    def inherit(cls, *sessions: CallSession | None) -> CallPermissions:
        """Combine restrictions without copying transport or controller authority."""
        facts = tuple(cls.for_session(session, include_claims=True) for session in sessions
                      if session is not None)
        limits = [fact.allowed_routes for fact in facts if fact.allowed_routes is not None]
        return cls(tuple(sorted({identity for fact in facts for identity in fact.endpoint_ids})),
                   next((fact.registration_only_caller for fact in facts
                         if fact.registration_only_caller), ""),
                   any(fact.external_participant for fact in facts),
                   frozenset.intersection(*limits) if limits else None)

    def denied(self, blocked_endpoint_ids: Collection[str], *acting_endpoint_ids: str) -> str:
        """Return the first restricted participant under an explicit routing policy."""
        if self.registration_only_caller:
            return self.registration_only_caller
        blocked = frozenset(blocked_endpoint_ids)
        return next((str(identity) for identity in (*acting_endpoint_ids, *self.endpoint_ids)
                     if identity and identity in blocked), "")

    def as_metadata(self) -> dict[str, tuple[str, ...] | str]:
        """Project restrictions for a boundary payload without granting authority."""
        return {"policy_endpoint_ids": self.endpoint_ids,
                "registration_only_caller": self.registration_only_caller}
