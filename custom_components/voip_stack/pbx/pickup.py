# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Run directed and parked pickup through an admitted Dial or the existing Plan."""

from __future__ import annotations

from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Protocol
from .call.activity import CallActivityKind
from .call.session import CallSession
from .call.snapshots import CallPrecondition
from .dial.dial_attempt import DialAttempt
from .dial.pickup_admission import PickupAdmission, PickupError, PickupReservation
from .dial.pickup_offers import Payload, PickupOfferPreparation, PickupReceiver
from .dial.pickup_recovery import RetainedPickupApplication, restore_failed_pickup
from .park import PickupClaim, pickup_reservation
from .plan.outcomes import await_forward_admission, await_forward_result
from .call.route_receipt import ForwardAdmissionReceipt
from .call.route_selection import DestinationSelection


@dataclass(frozen=True, slots=True)
class PickupRouteRequest:
    """Explicit request for the admitted Plan to recover a retained Call."""

    session: CallSession
    admission: PickupAdmission
    destination: str
    timeout: float | None
    precondition: CallPrecondition
    selection: DestinationSelection | None

    async def run_admission(
        self, operation: Coroutine[object, object, ForwardAdmissionReceipt],
    ) -> ForwardAdmissionReceipt:
        """Protect the exact forward admission once the selected Plan starts it."""
        worker = self.session.create_task(operation, name="pickup-route-admission")
        return await await_forward_admission(self.session, worker)


class PickupRouting(Protocol):
    """Injected Plan execution; the returned work belongs to the Call."""

    async def __call__(
        self, request: PickupRouteRequest
    ) -> ForwardAdmissionReceipt:
        """Start the existing route owner using the explicit admitted request."""
        ...


async def run_pickup(
    session: CallSession,
    receiver: PickupReceiver[Payload],
    *,
    routing: PickupRouting | None,
    reservation: PickupReservation | None = None,
    target_endpoint_id: str = "",
    retained: RetainedPickupApplication | None = None,
) -> CallSession:
    """Own one directed or parked pickup from admission through its receipt."""
    registry = session.state_runtime
    if registry is None:
        raise PickupError("The pickup Call has no operational runtime")
    if receiver.busy or receiver.endpoint_id in session.endpoint_claims:
        raise PickupError("Choose an idle phone to pick up another phone")
    if not receiver.available:
        raise PickupError("Choose an available phone for pickup")
    current = session.artifacts.dial_attempt
    dial = (
        current
        if (
            isinstance(current, DialAttempt)
            and current.session is session
            and current.accepting
        )
        else None
    )
    if dial is None and routing is None:
        raise PickupError("Call forwarding is unavailable")
    admission = PickupAdmission.for_receiver(
        session,
        receiver,
        reservation=reservation,
        target_endpoint_id=target_endpoint_id,
    )
    admission.install(registry, session, close=lambda _reason: None)
    previous_participants = tuple(session.legs.values())
    previous_membership = session.participants
    try:
        if dial is not None:
            preparation = PickupOfferPreparation(session, dial, admission)
            preparation.require_current()
            offer = await receiver.prepare(preparation)
            try:
                receipt = await dial.offer(
                    offer.candidate, offer.payload, timeout=receiver.timeout
                )
            except RuntimeError as error:
                raise PickupError("The ringing Dial changed before pickup") from error
            if receipt is None:
                raise PickupError(
                    "Another phone answered or the pickup candidate failed"
                )
            admission.complete(registry, session)
            return session
        assert routing is not None
        request = PickupRouteRequest(
            session,
            admission,
            receiver.destination,
            receiver.route_timeout,
            CallPrecondition.capture(session),
            admission.selection.redirected(receiver.destination) if admission.selection is not None else None,
        )
        route_receipt = await routing(request)
        if route_receipt.session is not session:
            raise PickupError("The pickup routing runtime changed")
        outcome = await await_forward_result(route_receipt.task)
        admission.require_current(registry, session)
        if (
            outcome is None
            or not outcome.committed_for(session)
            or session.participants.dest_endpoint_id != receiver.endpoint_id
        ):
            raise PickupError("The selected phone did not answer the pickup")
        admission.complete(registry, session)
        session.record_activity(CallActivityKind.PICKED_UP, activity_account=receiver.endpoint_id)
        return session
    except BaseException:
        if retained is not None:
            await restore_failed_pickup(
                session, admission, retained, previous_participants, previous_membership
            )
        raise
    finally:
        admission.release(registry, session)


async def run_parked_pickup(
    receiver: PickupReceiver[Payload],
    claim: PickupClaim,
    *,
    routing: PickupRouting | None,
) -> CallSession:
    """Keep the exact slot reserved until failed media/control restoration ends."""
    try:
        reservation = pickup_reservation(claim)
        return await run_pickup(
            reservation.session,
            receiver,
            routing=routing,
            reservation=reservation,
            retained=reservation.application.capture_pickup_recovery(),
        )
    finally:
        claim.rollback()
