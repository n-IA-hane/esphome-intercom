"""Offer a picker through the existing Dial and withdraw only its own publication."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Generic, Protocol, TypeVar
from ..call.activity import CallActivityKind
from ..call.causes import TerminalReason
from ..call.claims import EndpointClaimReceipt
from ..call.session import CallLeg, CallSession, CallToken, SessionHandoff
from .dial_attempt import DialAttempt
from .offers import DialCandidate, LegCloseMode
from .pickup_admission import PickupAdmission, PickupError, pickup_driver_for
from ..call.route_selection import DestinationSelection, RouteChoice
from ..call.registry import CallRegistryOperations


if TYPE_CHECKING:
    from ..call.control import CallControl
    from ..call.facts import CallControllers, CallDocumentControllerGrant
    from ..call.leg_driver import CapturedParticipantResources


Payload = TypeVar("Payload")


@dataclass(frozen=True, slots=True)
class PreparedPickupOffer(Generic[Payload]):
    """One protocol-prepared candidate whose election remains owned by Dial."""

    candidate: DialCandidate
    payload: Payload


@dataclass(frozen=True, slots=True)
class PickupReceiver(Generic[Payload]):
    """A resolved account and its prepared driver capability, without a runtime."""

    endpoint_id: str
    destination: str
    busy: bool
    available: bool
    timeout: float | None
    prepare: Callable[[PickupOfferPreparation], Awaitable[PreparedPickupOffer[Payload]]]
    route_timeout: float | None = None
    document_choice: RouteChoice | None = None
    document_user_id: str = ""


@dataclass(frozen=True, slots=True)
class PickupOfferPreparation:
    """Captured admission passed to a technical offer preparation adapter."""

    session: CallSession
    dial: DialAttempt
    admission: PickupAdmission

    @property
    def registry(self) -> CallRegistryOperations:
        """Return the captured Call's owner, never a newly discovered runtime."""
        registry = self.session.state_runtime
        if registry is None:
            raise PickupError("The pickup Call has no registry")
        return registry

    @property
    def selection(self) -> DestinationSelection | None:
        """Retain destination restrictions while changing the receiving account."""
        return self.admission.selection

    @property
    def token(self) -> CallToken:
        """Return the exact Call occurrence which admitted this offer."""
        return self.admission.token

    def require_current(self) -> None:
        """Validate both pickup and the existing Dial after driver preparation."""
        self.admission.require_current(self.registry, self.session)
        if (
            self.registry.get_session(
                self.token.call_id, generation=self.token.generation
            )
            is not self.session
            or self.dial.session is not self.session
            or self.session.artifacts.dial_attempt is not self.dial
            or not self.dial.accepting
        ):
            raise PickupError("The ringing Dial changed before pickup")


async def admit_pickup_offer(
    preparation: PickupOfferPreparation,
    offer: PreparedPickupOffer[Payload],
    inventory: list[Payload],
) -> PreparedPickupOffer[Payload]:
    """Own the exact account claim while a driver candidate belongs to Dial."""
    session, registry, dial = (
        preparation.session,
        preparation.registry,
        preparation.dial,
    )
    endpoint_id = preparation.admission.endpoint_id
    claim: EndpointClaimReceipt | None = None
    try:
        preparation.require_current()
        with SessionHandoff(registry, session):
            if not registry.claim_endpoint(
                session.call_id, endpoint_id, role="group_candidate"
            ):
                raise PickupError("The pickup account is no longer available")
            claim = registry.endpoint_claim_receipt(session.call_id, endpoint_id)
            if claim is None:
                raise PickupError("The pickup account has no current admission")
            preparation.admission.capture_endpoint_claim(claim)
            dial.retain_claim(claim)
        preparation.require_current()
        inventory.append(offer.payload)
    except BaseException:
        await offer.candidate.close(LegCloseMode.CLOSE)
        if claim is not None and not dial.owns_adoption(offer.payload):
            registry.release_endpoint_claim(session.call_id, endpoint_id, receipt=claim)
        raise

    async def close(mode: LegCloseMode) -> None:
        await offer.candidate.close(mode)
        if offer.payload in inventory:
            inventory.remove(offer.payload)
        if (
            registry.get_session(
                preparation.token.call_id, generation=preparation.token.generation
            )
            is session
            and session.artifacts.dial_attempt is dial
            and not dial.owns_adoption(offer.payload)
            and claim is not None
        ):
            registry.release_endpoint_claim(session.call_id, endpoint_id, receipt=claim)

    return PreparedPickupOffer(replace(offer.candidate, close=close), offer.payload)
