# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admit and fence an exact account, reservation and permanent participant for pickup."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from ...core.transactions import preserve
from ..call.route_receipt import RouteCommitReceipt
from ..call.claims import EndpointClaimReceipt
from ..call.leg_driver import LegDriver
from ..call.phases import LegPhase
from ..call.queries import has_ringing_destination
from ..call.session import AsyncCloser, CallLeg, CallSession, CallToken, CleanupStage
from ..call.route_selection import DestinationSelection, RouteChoice
from ..call.registry import CallRegistryOperations


class PickupRefusal(StrEnum):
    """Closed operation outcomes translated to a protocol at its ingress."""

    BUSY = "busy"
    UNAVAILABLE = "unavailable"
    PROTOCOL_ERROR = "protocol_error"


class PickupError(RuntimeError):
    """Refuse this pickup without terminating the retained conversation."""

    def __init__(
        self,
        message: str,
        refusal: PickupRefusal = PickupRefusal.UNAVAILABLE,
    ) -> None:
        super().__init__(message)
        self.refusal = refusal


class PickupReservation(Protocol):
    """The exact slot admission supplied by the parking owner."""

    @property
    def current(self) -> bool:
        """Whether this reservation still belongs to the captured slot."""
        ...

    @property
    def session(self) -> CallSession:
        """The retained Call, independent of the retrieving protocol."""
        ...

    @property
    def selection(self) -> DestinationSelection | None:
        """The destination authority retained when the Call was parked."""
        ...

    def commit(self) -> None:
        """Release the slot after the receiving connection commits."""
        ...

    def rollback(self) -> None:
        """Withdraw only this uncommitted slot admission."""
        ...


class PickupReceiverIdentity(Protocol):
    """Only the identity and document permissions read at admission."""

    @property
    def endpoint_id(self) -> str: ...
    @property
    def document_choice(self) -> RouteChoice | None: ...
    @property
    def document_user_id(self) -> str: ...


@dataclass(slots=True)
class PickupAdmission:
    """One revocable pickup authority owned by its exact Call resource."""

    endpoint_id: str
    token: CallToken
    reservation: PickupReservation | None = None
    selection: DestinationSelection | None = None
    browser_endpoint_id: str = ""
    browser_choice: RouteChoice | None = None
    browser_user_id: str = ""
    claimed: bool = False
    receipt: RouteCommitReceipt | None = None
    receiving_claim: EndpointClaimReceipt | None = None

    @classmethod
    def for_receiver(
        cls,
        session: CallSession,
        receiver: PickupReceiverIdentity,
        *,
        reservation: PickupReservation | None = None,
        target_endpoint_id: str = "",
    ) -> PickupAdmission:
        """Carry admitted account/document permission into one exact Call token."""
        return cls(
            receiver.endpoint_id,
            session.token,
            reservation=reservation,
            selection=pickup_selection(
                session,
                target_endpoint_id=target_endpoint_id,
                reservation=reservation,
            ),
            browser_endpoint_id=(
                receiver.endpoint_id if receiver.document_choice else ""
            ),
            browser_choice=receiver.document_choice,
            browser_user_id=receiver.document_user_id,
        )

    def _current_for(self, session: CallSession | None) -> bool:
        if session is None or not session.owns(self.token):
            return False
        if self.receipt is not None:
            return self.receipt.session is session and self.receipt.current
        reservation = self.reservation
        return reservation is None or (
            reservation.session is session and reservation.current
        )

    def install(
        self,
        registry: CallRegistryOperations,
        session: CallSession,
        *,
        close: AsyncCloser,
        stage: CleanupStage = CleanupStage.OBSERVER,
    ) -> None:
        """Publish the sole pickup admission before beginning preparation."""
        if (
            self.claimed
            or self.receipt is not None
            or not self._current_for(session)
            or registry.resource_for(session.call_id, "pickup") is not None
        ):
            raise PickupError("This call is already being picked up or has changed")
        if not registry.own_resource(
            session.call_id,
            f"pickup:{session.call_id}",
            self,
            close,
            stage=stage,
            generation=self.token.generation,
        ):
            raise PickupError("The pickup conversation has ended")

    def require_current(self, registry: CallRegistryOperations, session: CallSession) -> None:
        """Reject stale work after every preparation wait."""
        if (
            not self._current_for(session)
            or registry.resource_for(session.call_id, "pickup") is not self
        ):
            raise PickupError("The pickup conversation changed")

    def complete(
        self,
        registry: CallRegistryOperations,
        session: CallSession,
        *,
        receipt: RouteCommitReceipt | None = None,
    ) -> None:
        """Commit the exact connection and consume its captured slot claim."""
        self.require_current(registry, session)
        if receipt is not None and (
            receipt.session is not session
            or not receipt.current
            or self.receipt is not None
            and self.receipt is not receipt
        ):
            raise PickupError("The pickup connection changed")
        preserve(self, "claimed", "receipt")
        self.claimed = True
        if receipt is not None:
            self.receipt = receipt
        if self.reservation is not None and self.reservation.current:
            self.reservation.commit()

    def release(self, registry: CallRegistryOperations, session: CallSession) -> None:
        """Withdraw only this resource; terminal draining retains its inventory."""
        if session.live:
            registry.release_resource(
                session.call_id,
                f"pickup:{session.call_id}",
                value=self,
                generation=self.token.generation,
            )

    def capture_endpoint_claim(self, receipt: EndpointClaimReceipt) -> None:
        """Retain this admission's account ticket before its participant exists."""
        session = receipt.session
        runtime = session.state_runtime
        if runtime is None:
            raise PickupError("The pickup account has no current admission")
        self.require_current(runtime, session)
        if receipt.endpoint_id != self.endpoint_id or not receipt.current:
            raise PickupError("The pickup account has no current admission")
        preserve(self, "receiving_claim")
        self.receiving_claim = receipt

    def authorizes_browser_answer(
        self, session: CallSession | None, endpoint_id: str
    ) -> bool:
        """An ingress-granted document permission names one receiving account."""
        return (
            not self.claimed
            and self._current_for(session)
            and bool(self.browser_endpoint_id)
            and self.browser_endpoint_id == endpoint_id
        )


def pickup_selection(
    session: CallSession,
    *,
    target_endpoint_id: str = "",
    reservation: PickupReservation | None = None,
) -> DestinationSelection | None:
    """Retain the selected destination's admission without changing origin."""
    if reservation is not None:
        if reservation.session is not session or not reservation.current:
            raise PickupError("The parking application changed before pickup")
        return reservation.selection
    selections = {
        leg.selection
        for leg in session.legs.values()
        if leg.endpoint_id == target_endpoint_id
        and leg.selection is not None
        and leg.phase in {LegPhase.NEW, LegPhase.INVITING, LegPhase.RINGING}
    }
    if len(selections) > 1:
        raise PickupError("The ringing destination has ambiguous routing authority")
    return next(iter(selections), None)


def ringing_target(
    registry: CallRegistryOperations,
    endpoint_id: str,
    *,
    call_id: str = "",
    generation: int | None = None,
    leg_id: str = "",
) -> CallSession:
    """Select an exact ringing occurrence without following absorbed aliases."""
    selected = registry.control_session(call_id) if call_id else None
    candidates = []
    for session in tuple(registry.sessions.values()):
        if call_id and selected is not session:
            continue
        if generation is not None and session.generation != generation:
            continue
        if (
            not endpoint_id
            or not session.live
            or endpoint_id == session.participants.source_endpoint_id
            or not has_ringing_destination(session, endpoint_id)
        ):
            continue
        legs = tuple(
            leg for leg in session.legs.values() if leg.endpoint_id == endpoint_id
        )
        ringing = tuple(leg for leg in legs if leg.phase is LegPhase.RINGING)
        if endpoint_id not in session.endpoint_claims and not ringing:
            continue
        if leg_id and not any(leg.leg_id == leg_id for leg in ringing):
            continue
        if legs and not ringing:
            continue
        candidates.append(session)
    if len(candidates) != 1:
        raise PickupError(
            "Choose one ringing call for pickup"
            if candidates
            else "This phone has no ringing call available for pickup"
        )
    return candidates[0]


def pickup_driver_for(leg: CallLeg) -> LegDriver:
    """Use the previously bound participant driver for this pickup."""
    driver = leg.driver
    if driver is None:
        raise PickupError("The pickup participation has no permanent driver")
    return driver
