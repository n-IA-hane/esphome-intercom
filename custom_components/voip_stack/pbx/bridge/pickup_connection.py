# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare, adopt and drain incoming pickup membership with one connection receipt."""

from __future__ import annotations

import asyncio
from builtins import BaseExceptionGroup
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from ...core.task_cleanup import async_wait_for_cleanup
from ...core.transactions import preserve
from .connection import (
    ConnectionCommitReceipt,
    PreparedParticipantConnection,
    prepare_participant_connection,
)
from .participation import select_participant
from ..call.activity import CallActivityKind
from ..call.causes import TerminalReason
from ..call.claims import EndpointClaimReceipt
from ..call.leg_driver import LegDriver, PreparedParticipationMove, PreparedParticipationRetirement
from ..call.observations import CallState
from ..call.phases import LegPhase
from ..call.session import AsyncCloser, CallLeg, CallSession, CleanupStage, SessionHandoff
from ..call.termination import TerminationInitiator, TerminationIntent
from ..dial.dial_attempt import DialAttempt
from ..dial.participations import ControlledOffer, DialOffers
from ..dial.answer_gate import ExternalForkAnswer
from ..dial.pickup_admission import (
    PickupAdmission,
    PickupError,
    PickupRefusal,
    PickupReservation,
    pickup_driver_for,
    pickup_selection,
)
from ..call.participation import discard_staged_participation, stage_participation


@dataclass(frozen=True, slots=True)
class IncomingPickupParticipant:
    """Technical bindings for one new or already admitted incoming participant."""

    leg: CallLeg
    connected_party: str
    prepare_contract: Callable[[], None]
    close: AsyncCloser
    preliminary: CallSession | None = None
    driver: LegDriver | None = None


class PreparedIncomingPickup:
    """Own preparation, one atomic adoption, rollback and exact predecessor drain."""

    def __init__(
        self,
        session: CallSession,
        participant: IncomingPickupParticipant,
        *,
        target_endpoint_id: str = "",
        reservation: PickupReservation | None = None,
        route_kind: str = "pickup",
        retire_application: Callable[[], Awaitable[None]] | None = None,
        on_connected: Callable[[ConnectionCommitReceipt], None] | None = None,
    ) -> None:
        self.session = session
        if session.state_runtime is None:
            raise PickupError("The pickup call is no longer registered")
        self.registry = session.state_runtime
        self.participant = participant
        self.leg = participant.leg
        self.reservation = reservation
        self.route_kind = route_kind
        self.retire_application = retire_application
        self.on_connected = on_connected
        self.control = session.control
        self.state = session.state
        self.control.require_current()
        self.preliminary = participant.preliminary
        self.admitted = self._admitted_participant()
        if (
            self.leg.endpoint_id in session.endpoint_claims
            or self.registry.resource_for(session.call_id, "pickup") is not None
            or self.preliminary is not None
            and not self.admitted
            or participant.driver is not None
            and not self.admitted
            or reservation is not None
            and (not reservation.current or reservation.session is not session)
        ):
            raise PickupError(
                "The pickup participant is already occupied", PickupRefusal.BUSY
            )
        selection = pickup_selection(
            session,
            target_endpoint_id=target_endpoint_id,
            reservation=reservation,
        )
        self.source = select_participant(session)
        self.admission = PickupAdmission(
            self.leg.endpoint_id, session.token, reservation, selection
        )
        current = session.artifacts.dial_attempt
        self.dial: DialAttempt[DialOffers[ControlledOffer]] | None = (
            current
            if (
                isinstance(current, DialAttempt)
                and current.session is session
                and current.accepting
            )
            else None
        )
        self.candidate: ExternalForkAnswer | None = None
        self.migration: PreparedParticipationMove | None = (
            participant.driver.prepare_reparent(session)
            if self.admitted and participant.driver is not None
            else None
        )
        self.prepared: PreparedParticipantConnection | None = None
        self.retirement: PreparedParticipationRetirement | None = None
        self.endpoint_claim: EndpointClaimReceipt | None = None
        self.rollback_task: asyncio.Task[None] | None = None
        self.staged = False
        self.committed = False
        self.previous_forward = (
            self.control.routing_task() if self.dial is None else None
        )
        self.departing = next(
            (
                leg
                for leg in session.legs.values()
                if target_endpoint_id
                and leg.endpoint_id == target_endpoint_id
                and leg is not self.source
                and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            ),
            None,
        )
        self.departing_claim = (
            self.registry.endpoint_claim_receipt(
                session.call_id, self.departing.endpoint_id
            )
            if self.departing is not None
            else None
        )
        if not self.admitted:
            self.leg.selection = (
                selection.redirected(self.leg.endpoint_id) if selection else None
            )

    def _admitted_participant(self) -> bool:
        preliminary = self.preliminary
        driver = self.participant.driver
        return bool(
            preliminary is not None
            and preliminary is not self.session
            and driver is not None
            and driver.session is preliminary
            and driver.leg is self.leg
            and preliminary.legs.get(self.leg.leg_id) is self.leg
            and driver.current()
        )

    def validate(self) -> None:
        """Require the exact preparation authorities after every I/O wait."""
        session = self.session
        self.admission.require_current(self.registry, session)
        if self.endpoint_claim is not None and not self.endpoint_claim.current:
            raise PickupError("The pickup account admission changed")
        if (
            not session.live
            or session.control is not self.control
            or session.state != self.state
            or self.reservation is not None
            and not self.reservation.current
        ):
            raise PickupError("The call was answered or its route changed")
        pickup_driver_for(self.source).require_current()
        if self.migration is not None:
            self.migration.validate()
        dial = self.dial
        if dial is not None and (
            not dial.accepting or session.artifacts.dial_attempt is not dial
        ):
            raise PickupError("The ringing Dial changed before pickup")
        candidate = self.candidate
        if candidate is not None and (
            dial is None
            or dial.closed
            or dial.current is not candidate
            or candidate.committed.done()
            and not candidate.accepted
        ):
            raise PickupError("The group withdrew this pickup attempt")
        if self.departing is not None and (
            session.legs.get(self.departing.leg_id) is not self.departing
            or pickup_driver_for(self.departing).answered
        ):
            raise PickupError("The original phone already answered")
        if self.departing is not None and self.registry.endpoint_claim_receipt(
            session.call_id, self.departing.endpoint_id
        ) is not self.departing_claim:
            raise PickupError("The original phone admission changed")
        if self.retirement is not None:
            self.retirement.validate()
        if self.prepared is not None:
            self.prepared.validate()

    async def prepare(self) -> None:
        """Prepare unchanged permanent ports, then enter the existing Dial gate."""
        session, registry = self.session, self.registry
        try:
            self.admission.install(
                registry,
                session,
                close=lambda _reason: self.rollback(),
                stage=CleanupStage.MEDIA,
            )
            with SessionHandoff(registry, session):
                if not registry.claim_endpoint(
                    session.call_id,
                    self.leg.endpoint_id,
                    role="destination",
                    adopt_transport=True,
                ):
                    raise PickupError("The pickup account is no longer available")
                self.endpoint_claim = registry.endpoint_claim_receipt(
                    session.call_id, self.leg.endpoint_id
                )
                if self.endpoint_claim is None:
                    raise PickupError("The pickup account has no current admission")
                self.admission.capture_endpoint_claim(self.endpoint_claim)
            self.validate()
            if not self.admitted:
                stage_participation(session, self.leg)
                self.staged = True
            self.participant.prepare_contract()
            if self.departing is not None and self.dial is None:
                self.retirement = pickup_driver_for(self.departing).prepare_retirement()
            self.prepared = await prepare_participant_connection(
                session,
                pickup_driver_for(self.source),
                pickup_driver_for(self.leg),
            )
            self.validate()
            if self.dial is not None:
                self.candidate = self.dial.submit(self.leg.endpoint_id)
                if not await asyncio.shield(self.candidate.selected):
                    raise PickupError("Another group member answered before pickup")
                self.validate()
        except BaseException:
            await self.rollback()
            raise

    async def _discard(self) -> None:
        candidate = self.candidate
        if candidate is not None:
            candidate.finish(False)
        session, registry, leg = self.session, self.registry, self.leg
        owner = registry.leg_index.get(leg.leg_id)
        preliminary = self.preliminary
        retained_preliminary = (
            self.migration is not None
            and preliminary is not None
            and owner == preliminary.call_id
            and preliminary.legs.get(leg.leg_id) is leg
            and leg.driver is self.participant.driver
            and self.participant.driver is not None
            and self.participant.driver.session is preliminary
        )
        if (
            session.live
            and session.owns(self.admission.token)
            and registry.resource_for(session.call_id, "pickup") is self.admission
            and self.endpoint_claim is not None
            and (
                session.control is self.control
                or session.participants.dest_endpoint_id != leg.endpoint_id
            )
            and (owner is None or retained_preliminary)
            and not any(
                item is not leg
                and item.endpoint_id == leg.endpoint_id
                and item.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
                for item in session.legs.values()
            )
        ):
            registry.release_endpoint_claim(
                session.call_id, leg.endpoint_id, receipt=self.endpoint_claim
            )
        try:
            if self.prepared is not None:
                await self.prepared.rollback()
        finally:
            try:
                if self.staged:
                    await discard_staged_participation(
                        session, leg,
                        retain_for_termination=self.dial.source_cancellation_admitted if self.dial else None,
                    )
            finally:
                self.admission.release(registry, session)
                if self.reservation is not None:
                    self.reservation.rollback()

    async def rollback(self) -> None:
        """Join one exact provisional drain without transferring terminal resources."""
        if self.committed:
            return
        if self.rollback_task is None:
            self.rollback_task = self.session.create_cleanup_task(
                self._discard(), name=f"pickup-rollback:{self.leg.leg_id}"
            )
        await async_wait_for_cleanup(self.rollback_task)

    def _publish(self, _connection: object) -> None:
        session, registry, leg = self.session, self.registry, self.leg
        if self.retirement is not None:
            preserve(self.retirement, "committed")
            self.retirement.commit()
            assert self.departing is not None
            if self.departing_claim is not None:
                registry.release_endpoint_claim(
                    session.call_id,
                    self.departing.endpoint_id,
                    receipt=self.departing_claim,
                )
            session.record_activity(
                CallActivityKind.PARTICIPANT_RELEASED,
                endpoint_id=self.departing.endpoint_id,
                cause=TerminalReason.FORWARDED,
                destination=self.participant.connected_party,
            )
        registry.leg_index[leg.leg_id] = session.call_id
        registry.observe_leg(
            session.call_id,
            leg,
            role="callee",
            state=CallState.IN_CALL,
            endpoint_id=leg.endpoint_id,
            closer=self.participant.close,
            generation=session.generation,
        )
        registry.take_pending_invite(session.call_id)
        assert self.prepared is not None
        self.admission.complete(registry, session, receipt=self.prepared.receipt)
        if self.candidate is not None:
            assert self.dial is not None
            preserve(self.candidate, "payload", "adoption")
            self.candidate.payload = leg
            self.candidate.adoption = self.dial.adopt(leg, leg, complete=False)

    def _move_participants(self, handoff: SessionHandoff) -> None:
        if self.migration is None:
            return
        assert self.preliminary is not None
        self.migration.preserve(handoff)
        self.registry.move_participation(self.preliminary, self.session, self.leg)
        self.migration.publish()
        selected = self.admission.selection
        self.leg.selection = (
            selected.redirected(self.leg.endpoint_id) if selected else None
        )
        self.session.absorb_consultation(self.preliminary)

    async def _retire_previous(self) -> None:
        failures: list[BaseException] = []
        if self.retire_application is not None:
            try:
                await self.retire_application()
            except BaseException as error:
                failures.append(error)
        preliminary = self.preliminary
        if (
            self.migration is not None
            and preliminary is not None
            and self.registry.get_session(preliminary.call_id) is preliminary
            and preliminary.live
            and preliminary.absorbed_into_call_id == self.session.call_id
        ):
            try:
                barrier = preliminary.start_termination(
                    TerminationIntent(
                        TerminalReason.FORWARDED,
                        initiator=TerminationInitiator.ROUTING,
                    )
                )
                if barrier is not None:
                    await async_wait_for_cleanup(barrier)
            except BaseException as error:
                failures.append(error)
        if failures:
            raise BaseExceptionGroup("Pickup predecessor cleanup failed", failures)

    def _connected(self, receipt: ConnectionCommitReceipt) -> None:
        if self.candidate is not None:
            assert self.dial is not None
            self.dial.complete_adoption(self.leg)
            self.candidate.finish(True)
        self.admission.release(self.registry, self.session)
        if self.on_connected is not None:
            self.on_connected(receipt)
        self.session.record_activity(CallActivityKind.PICKED_UP, activity_account=self.leg.endpoint_id)

    async def commit(self) -> None:
        """Publish once and let the accepted connection finish under its owner."""
        self.validate()
        if self.prepared is None:
            raise PickupError("The pickup connection has not been prepared")
        self.prepared.commit(
            publish=self._publish,
            route_kind=self.route_kind,
            connected_party=self.participant.connected_party,
            forwarded=True,
            move_participants=self._move_participants if self.migration else None,
            retire=self._retire_previous,
        )
        self.committed = True
        if self.retirement is not None:
            self.retirement.retire()
        await self.prepared.complete(on_connected=self._connected)

    async def finalize(self) -> None:
        """Retire the captured forward task even if its name now has a successor."""
        previous = self.previous_forward
        if not self.committed or previous is None or previous.done():
            return
        if self.registry.task_for(self.session.call_id, "forward") is previous:
            self.registry.cancel_task(self.session.call_id, "forward")
        else:
            previous.cancel()

        async def drain() -> None:
            await asyncio.gather(previous, return_exceptions=True)

        self.session.create_cleanup_task(
            drain(), name=f"pickup-retired-forward:{self.leg.leg_id}"
        )
