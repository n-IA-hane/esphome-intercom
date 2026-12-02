"""Typed origin and permission views of the authoritative call session.

These are immutable snapshots, not another runtime registry. Destination and
digit-selection facts belong to ForwardRequest/RouteDecision, not this scope.
Only the selected source's origin is inherited; every retained participant's
authorization subjects survive a change of topology.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class CallOrigin:
    ingress: str = ""
    origin: str = ""
    inbound_trunk_id: str = ""

    @classmethod
    def from_metadata(cls, metadata):
        return cls(*(str(metadata.get(key) or "") for key in (
            "ingress", "origin", "inbound_trunk_id")))

    def as_metadata(self):
        return {key: value for key, value in (
            ("ingress", self.ingress), ("origin", self.origin),
            ("inbound_trunk_id", self.inbound_trunk_id)) if value}


@dataclass(frozen=True, slots=True)
class CallPermissions:
    endpoint_ids: tuple[str, ...] = ()
    registration_only_caller: str = ""

    @classmethod
    def for_session(cls, session, *, include_claims=False):
        metadata = getattr(session, "metadata", {}) or {}
        values = (*(metadata.get("policy_endpoint_ids") or ()),
                  *(metadata.get(key) for key in ("source_endpoint_id", "dest_endpoint_id", "endpoint_id")),
                  *(getattr(session, "endpoint_claims", ()) if include_claims else ()))
        return cls(tuple(dict.fromkeys(str(value) for value in values if value)),
                   str(metadata.get("registration_only_caller") or ""))

    @classmethod
    def inherit(cls, *sessions):
        facts = tuple(cls.for_session(session, include_claims=True) for session in sessions
                      if session is not None)
        return cls(tuple(sorted({identity for fact in facts for identity in fact.endpoint_ids})),
                   next((fact.registration_only_caller for fact in facts
                         if fact.registration_only_caller), ""))

    def denied(self, config, *acting_endpoint_ids):
        if self.registration_only_caller:
            return self.registration_only_caller
        blocked = frozenset(config.get("external_call_blocked_endpoints", ()))
        return next((str(identity) for identity in (*acting_endpoint_ids, *self.endpoint_ids)
                     if identity and identity in blocked), "")

    def as_metadata(self):
        return {"policy_endpoint_ids": self.endpoint_ids,
                "registration_only_caller": self.registration_only_caller}
