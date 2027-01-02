# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Small immutable facts with separate PBX owners and explicit inheritance.

Routing authority, participant selection and HA document ownership have
different lifetimes. They are never inferred from application variables.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Iterator, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, TYPE_CHECKING
import math

from .origin import CallOrigin


if TYPE_CHECKING:
    from .session import CallLeg, CallSession


def identity(value: str) -> str:
    if not isinstance(value, str):
        raise TypeError("An identity must be a string")
    return value.strip()


def identity_pairs(values: Iterable[Sequence[str]]) -> tuple[tuple[str, str], ...]:
    """Normalize owned endpoint assignments without retaining mutable inputs."""
    if isinstance(values, (str, bytes, Mapping)):
        raise TypeError("Endpoint assignments require identity pairs")
    result: dict[str, str] = {}
    for pair in values:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise TypeError("Each endpoint assignment requires two identities")
        endpoint, principal = map(identity, pair)
        if not endpoint or not principal:
            raise ValueError("An endpoint assignment cannot contain an empty identity")
        if endpoint in result and result[endpoint] != principal:
            raise ValueError("An endpoint cannot have competing assignments")
        result[endpoint] = principal
    return tuple(sorted(result.items()))


@dataclass(frozen=True, slots=True)
class CallParking:
    """Committed parking observation; the exact lot reservation owns authority."""

    slot: str
    parker: str = ""
    claim_id: str = ""
    claim_document: str = ""
    deadline: float | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "slot", identity(self.slot))
        object.__setattr__(self, "parker", identity(self.parker))
        object.__setattr__(self, "claim_id", identity(self.claim_id))
        object.__setattr__(self, "claim_document", identity(self.claim_document))
        if not self.slot:
            raise ValueError("A parking observation needs a slot")
        if self.deadline is not None and (
            isinstance(self.deadline, bool)
            or not isinstance(self.deadline, (int, float))
            or not math.isfinite(self.deadline)
            or self.deadline < 0
        ):
            raise ValueError("A parking deadline must be finite and non-negative")


@dataclass(slots=True)
class CameraSendState:
    """Explicit local camera permission for one exact media owner."""

    owner: object
    authorized: bool
    revocations: int = 0


@dataclass(frozen=True, slots=True)
class CallParticipants:
    """Current routing roles; the canonical legs own their transports."""

    endpoint_id: str = ""
    source_endpoint_id: str = ""
    dest_endpoint_id: str = ""
    target_endpoint_id: str = ""
    ring_endpoint_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("endpoint_id", "source_endpoint_id", "dest_endpoint_id", "target_endpoint_id"):
            object.__setattr__(self, name, identity(getattr(self, name)))
        if isinstance(self.ring_endpoint_ids, str):
            raise TypeError("Ringing participants must be an identity collection")
        object.__setattr__(self, "ring_endpoint_ids", tuple(dict.fromkeys(
            value for item in self.ring_endpoint_ids if (value := identity(item))
        )))

    @property
    def endpoint_ids(self) -> frozenset[str]:
        return frozenset(filter(None, (
            self.endpoint_id, self.source_endpoint_id, self.dest_endpoint_id,
            self.target_endpoint_id, *self.ring_endpoint_ids,
        )))


@dataclass(frozen=True, slots=True)
class CallRelations:
    """Call correlation and the current bridge edge, never command aliases."""

    source_call_id: str = ""
    bridge_dest_call_id: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_call_id", identity(self.source_call_id))
        object.__setattr__(self, "bridge_dest_call_id", identity(self.bridge_dest_call_id))


@dataclass(frozen=True, slots=True, eq=False)
class CallDocumentControllerGrant:
    """One exact document/participation assignment, independent of call labels."""

    leg: CallLeg
    document_id: str
    user_id: str

    def __post_init__(self) -> None:
        for name in ("document_id", "user_id"):
            value = identity(getattr(self, name))
            if not value:
                raise ValueError("A document grant requires document and user identities")
            object.__setattr__(self, name, value)


@dataclass(frozen=True, slots=True, eq=False)
class CallDocumentControllerBinding:
    session: CallSession
    grant: CallDocumentControllerGrant
    previous: CallDocumentControllerGrant | None


@dataclass(frozen=True, slots=True)
class CallControllers:
    """HA principals admitted by the controller owner."""

    user_id: str = ""
    endpoint_users: tuple[tuple[str, str], ...] = ()
    scoped: bool = False
    context: Any = None
    document_grants: tuple[CallDocumentControllerGrant, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "user_id", identity(self.user_id))
        object.__setattr__(self, "endpoint_users", identity_pairs(self.endpoint_users))
        grants = tuple(self.document_grants)
        if any(not isinstance(grant, CallDocumentControllerGrant) for grant in grants):
            raise TypeError("Document controllers require typed participation grants")
        if len({grant.leg.leg_id for grant in grants}) != len(grants):
            raise ValueError("A participation cannot have competing document controllers")
        object.__setattr__(self, "document_grants", grants)
        if not isinstance(self.scoped, bool):
            raise TypeError("Controller scope must be a boolean")

    @property
    def endpoint_user_ids(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.endpoint_users))

    @property
    def leg_user_ids(self) -> Mapping[str, str]:
        return MappingProxyType(dict(self.leg_users))

    @property
    def leg_users(self) -> tuple[tuple[str, str], ...]:
        return tuple((grant.leg.leg_id, grant.user_id) for grant in self.document_grants)

    def document_grant_for(self, leg_id: str) -> CallDocumentControllerGrant | None:
        return next((grant for grant in self.document_grants if grant.leg.leg_id == leg_id), None)


@dataclass(frozen=True, slots=True)
class CallMediaOwners:
    """Authorized document assigned to each participant, independent of presence."""

    documents: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "documents", identity_pairs(self.documents))

    def for_endpoint(self, endpoint_id: str) -> str:
        return next((document for endpoint, document in self.documents if endpoint == endpoint_id), "")


@dataclass(frozen=True, slots=True)
class CallPolicyState:
    """The active plan's explicit deadline and already attempted fallback routes."""

    ringing_timeout: float | None = None
    application_ringing_owned: bool = False
    ringing_target: tuple[str, str] | None = None
    failure_routes: tuple[tuple[str, str, str], ...] = ()
    outbound_trunk_id: str = ""
    hide_direct_number: bool = False

    def __post_init__(self) -> None:
        value = self.ringing_timeout
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                  or not math.isfinite(value) or value < 0):
            raise ValueError("An explicit ringing timeout must be non-negative and finite")
        if not isinstance(self.application_ringing_owned, bool):
            raise TypeError("Application ringing ownership must be a boolean")
        if self.ringing_target is not None:
            if not isinstance(self.ringing_target, (tuple, list)) or len(self.ringing_target) != 2:
                raise TypeError("A ringing target requires account and dialed identities")
            object.__setattr__(self, "ringing_target", tuple(map(identity, self.ringing_target)))
        if isinstance(self.failure_routes, (str, bytes, Mapping)):
            raise TypeError("Failed routes require a collection of route identities")
        routes = []
        for route in self.failure_routes:
            if not isinstance(route, (tuple, list)) or len(route) != 3:
                raise TypeError("A failed route requires account, service and destination identities")
            routes.append(tuple(map(identity, route)))
        object.__setattr__(self, "failure_routes", tuple(dict.fromkeys(routes)))
        object.__setattr__(self, "outbound_trunk_id", identity(self.outbound_trunk_id))


PARTICIPANT_KEYS = frozenset(CallParticipants.__dataclass_fields__)
RELATION_KEYS = frozenset(CallRelations.__dataclass_fields__)
ORIGIN_KEYS = frozenset(CallOrigin.__dataclass_fields__)
PERMISSION_KEYS = frozenset({"policy_endpoint_ids", "registration_only_caller"})
CONTROLLER_KEYS = frozenset({"controller_user_id", "controller_user_ids", "ha_context", "local_bridge"})
MEDIA_OWNER_KEYS = frozenset({"media_client_id", "source_media_client_id"})
POLICY_KEYS = frozenset({"route_ringing_timeout", "application_ringing_owned",
                         "phone_policy_ringing_target", "phone_failure_routes", "outbound_trunk_id",
                         "hide_direct_number"})
LIFECYCLE_KEYS = frozenset({
    "state", "phase", "_state", "owner", "expected_owner", "control", "permissions",
    "terminal_reason", "termination_intent", "outcome", "selection",
    "generation", "call_id", "legs", "endpoint_claims",
    "caller", "callee", "route_kind",
    "event_only",
    "browser_early_media_tag",
    "parking",
})
PROTECTED_CALL_KEYS = (PARTICIPANT_KEYS | RELATION_KEYS | ORIGIN_KEYS | PERMISSION_KEYS
                       | CONTROLLER_KEYS | MEDIA_OWNER_KEYS | POLICY_KEYS | LIFECYCLE_KEYS)


class CallMetadata(Mapping[str, Any]):
    """Read-only boundary projection for external payloads and diagnostics.

    The projection contains no writable copy of authoritative facts. Domain
    consumers use the concern-specific properties on their call session.
    """

    __slots__ = ("_session",)

    def __init__(self, session: CallSession) -> None:
        self._session = session

    def _facts(self) -> dict[str, Any]:
        session = self._session
        participants, origin, permissions = (
            session.participants, session.routing_origin, session.routing_permissions
        )
        facts = {name: getattr(participants, name) for name in PARTICIPANT_KEYS
                 if getattr(participants, name)}
        facts.update(origin.as_metadata())
        facts.update(permissions.as_metadata())
        if session.observation_only:
            facts["event_only"] = True
        policy = session.policy
        facts.update({key: value for key, value in (
            ("route_ringing_timeout", policy.ringing_timeout),
            ("application_ringing_owned", policy.application_ringing_owned),
            ("phone_policy_ringing_target", policy.ringing_target),
            ("phone_failure_routes", policy.failure_routes),
            ("outbound_trunk_id", policy.outbound_trunk_id),
        ) if value is not None and value != ""})
        facts.update({name: getattr(session.relations, name) for name in RELATION_KEYS
                      if getattr(session.relations, name)})
        controllers = session.controllers
        if controllers.user_id:
            facts["controller_user_id"] = controllers.user_id
        if controllers.scoped:
            facts["controller_user_ids"] = controllers.endpoint_user_ids
            facts["local_bridge"] = True
        if controllers.context is not None:
            facts["ha_context"] = controllers.context
        for name, endpoint_id in (("media_client_id", participants.endpoint_id),
                                  ("source_media_client_id", participants.source_endpoint_id)):
            document_id = session.media_owner_for(endpoint_id)
            if document_id:
                facts[name] = document_id
        return facts

    def __getitem__(self, key: str) -> Any:
        if key in PROTECTED_CALL_KEYS:
            return self._facts()[key]
        return self._session._metadata[key]

    def __iter__(self) -> Iterator[str]:
        return iter({**self._session._metadata, **self._facts()})

    def __len__(self) -> int:
        return len({**self._session._metadata, **self._facts()})
