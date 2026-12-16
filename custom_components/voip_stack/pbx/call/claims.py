# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Exact account reservations owned by a Call's managed-resource inventory."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .session import CallLeg, CallSession, ManagedResource


class EndpointClaimPhase(StrEnum):
    """Membership authority and a retained physical reservation are distinct."""

    ACTIVE = "active"
    RETIRED = "retired"
    RELEASED = "released"


@dataclass(slots=True)
class _ClaimState:
    reservation_phase: EndpointClaimPhase = EndpointClaimPhase.ACTIVE
    participant: CallLeg | None = None


@dataclass(frozen=True, slots=True, eq=False)
class EndpointClaimReceipt:
    """One reservation admission, distinct from its reusable account label."""

    session: CallSession
    endpoint_id: str
    role: str
    ticket: object = field(default_factory=object, repr=False)
    _state: _ClaimState = field(default_factory=_ClaimState, repr=False)

    @property
    def projected_participant(self) -> CallLeg | None:
        """Return the exact participation admitted to project this account claim."""
        return self._state.participant

    def bind_projection(self, leg: CallLeg) -> None:
        """Associate this claim with a live member that represents the account."""
        if (not self.current or self.session.legs.get(leg.leg_id) is not leg
                or leg.endpoint_id != self.endpoint_id or not leg.projects_account):
            raise RuntimeError("The account participation changed before binding its claim")
        previous = self._state.participant
        if previous is not None and previous is not leg:
            from .phases import LegPhase
            if (self.session.legs.get(previous.leg_id) is previous
                    and previous.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}):
                raise RuntimeError("The account claim already projects another live participation")
        if self._state.participant is not leg:
            from ...core.transactions import preserve
            preserve(self._state, "participant")
            self._state.participant = leg

    @property
    def phase(self) -> EndpointClaimPhase:
        """Read the reservation owner's closed lifecycle state."""
        return self._state.reservation_phase

    def _set_phase(self, phase: EndpointClaimPhase) -> None:
        from ...core.transactions import preserve
        preserve(self._state, "reservation_phase")
        self._state.reservation_phase = phase

    @property
    def resource_name(self) -> str:
        """Return the stable inventory label whose owner may be replaced."""
        return f"endpoint_claim:{self.endpoint_id}"

    @property
    def retired_resource_name(self) -> str:
        """Keep a predecessor addressable without occupying the active label."""
        return f"retired_endpoint_claim:{self.endpoint_id}:{id(self.ticket):x}"

    @property
    def resource(self) -> ManagedResource | None:
        """Read only this receipt's exact retained resource, including teardown."""
        return next((resource for resource in self.session.resources
            if resource.value is self), None)

    @property
    def retained(self) -> bool:
        """Whether the Call still owes this exact physical reservation a drain."""
        runtime = self.session.state_runtime
        return (self.phase is not EndpointClaimPhase.RELEASED and runtime is not None
            and runtime.get_session(self.session.call_id,
                generation=self.session.generation) is self.session
            and self.resource is not None)

    @property
    def current(self) -> bool:
        """Whether this admission still owns the live Call's account claim."""
        session = self.session
        runtime = session.state_runtime
        return (self.phase is EndpointClaimPhase.ACTIVE and session.live and runtime is not None
            and runtime.get_session(session.call_id,
                generation=session.generation) is session
            and session.endpoint_claims.get(self.endpoint_id) == self.role
            and (resource := self.resource) is not None
            and resource.name == self.resource_name)


    def release_if_current(self, *, retain_participant: bool = False) -> bool:
        """Withdraw active membership only if this exact admission still owns it."""
        runtime = self.session.state_runtime
        if runtime is None or not self.current:
            return False
        return runtime.release_endpoint_claim(
            self.session.call_id, self.endpoint_id, receipt=self,
            retain_participant=retain_participant,
        )


@dataclass(frozen=True, slots=True)
class EndpointClaimSelection:
    """The reservation (or absence of one) observed before awaiting a handoff."""

    session: CallSession
    endpoint_id: str
    receipt: EndpointClaimReceipt | None

    @classmethod
    def capture(cls, session: CallSession, endpoint_id: str) -> EndpointClaimSelection:
        registry = session.state_runtime
        if registry is None:
            raise RuntimeError("The participant has no Call registry")
        return cls(session, endpoint_id, registry.endpoint_claim_receipt(session.call_id, endpoint_id))

    def require_current(self) -> None:
        registry = self.session.state_runtime
        if (registry is None or not self.session.live
                or registry.get_session(self.session.call_id) is not self.session
                or registry.endpoint_claim_receipt(self.session.call_id, self.endpoint_id) is not self.receipt):
            raise RuntimeError("The participant's account admission changed")

    def release(self) -> None:
        """Withdraw only the receipt that this selection was admitted to release."""
        if self.receipt is not None:
            self.receipt.release_if_current()
