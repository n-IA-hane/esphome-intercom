# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Blind and attended transfer of canonical call participations.

Signaling ingress translates REFER/Replaces or HA commands into participant
identities. These two operations have no SIP/browser transport-pair branches.
The retained call keeps its identity; an absorbed consultation is correlation
only, and its command identity never becomes an alias for the retained call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, TYPE_CHECKING

from .call.activity import CallActivityKind
from .call.claims import EndpointClaimSelection
from .call.operations import commit_operations
from .plan.errors import PlanAdmissionError
from .call.phases import SessionPhase
from .call.termination import TerminationIntent
from .call.causes import TerminalReason
from .call.session import CallLeg, CallSession, SessionHandoff
from .plan.outcomes import await_forward_admission, await_forward_result
from .call.route_receipt import ForwardAdmissionReceipt, RouteCommitReceipt
from .call.route_selection import DestinationSelection
from .bridge.membership import MembershipChange
from .bridge.participation import select_participant
from .bridge.connection import prepare_participant_connection


if TYPE_CHECKING:
    from .call.command_occurrence import CallCommandOccurrence
    from .bridge.connection import ConnectionCommitReceipt, PreparedParticipantConnection
    from .call.leg_driver import LegDriver, PreparedParticipationMove, PreparedParticipationRetirement
    from .call.operations import CallOperation


@dataclass(frozen=True, slots=True)
class TransferOutcome:
    accepted: bool
    cause: TerminalReason
    receipt: RouteCommitReceipt | None = None
    detail: str = ""

    @property
    def retained_call(self) -> bool:
        return self.accepted


def _established(session: CallSession) -> None:
    session.ensure_live()
    if (session.absorbed_into_call_id
            or session.phase not in {SessionPhase.ESTABLISHED, SessionPhase.HELD}):
        raise RuntimeError("Transfer requires an established owned call")


class BlindTransferRouting(Protocol):
    """Submit the captured membership and its destination authority to Plan."""

    async def __call__(
        self, membership: MembershipChange, selection: DestinationSelection,
    ) -> ForwardAdmissionReceipt: ...


async def blind_transfer(
    session: CallSession, operator: CallLeg, destination: str, *, routing: BlindTransferRouting | None,
    selection: DestinationSelection | None = None, transaction: asyncio.Future[object] | None = None,
    source_authority: CallCommandOccurrence | None = None,
) -> TransferOutcome:
    """Retain the operator's peer while Plan/Dial prepares the new target."""
    _established(session)
    if routing is None:
        return TransferOutcome(False, TerminalReason.UNAVAILABLE, detail="routing_unavailable")
    # An operator can redirect a keypad selection, but cannot turn its
    # local-only scope into the privileges of a new, unrelated command.
    if selection is None:
        selection = DestinationSelection(destination)
    elif selection.destination != destination:
        selection = selection.redirected(destination)
    if source_authority is not None:
        if source_authority.session is not session:
            raise ValueError("The transfer was authorized for another call")
        source_authority.require_current()
    operation = session.executor.admit("blind_transfer", scope="topology")
    try:
        membership = MembershipChange(session.control, operator, transaction=transaction, source_authority=source_authority)
        # Ringing may already be visible before the command receives its
        # admission receipt. A cancelled transfer still owns this exact route.
        admission = operation.spawn(routing(membership, selection), name="transfer-admission")
        admitted = await await_forward_admission(session, admission)
        if admitted.session is not session:
            return TransferOutcome(False, TerminalReason.UNAVAILABLE, detail="routing_owner_changed")
        result = await await_forward_result(admitted.task)
        if result is None:
            return TransferOutcome(False, TerminalReason.ROUTE_FAILED, detail="transfer_failed")
        # A receiving automation may already have forwarded the call again.
        if result.committed_for(session, participant_retired=membership.committed):
            return TransferOutcome(True, TerminalReason.FORWARDED, receipt=result.receipt)
        return TransferOutcome(False, result.cause or TerminalReason.ROUTE_FAILED,
            detail=result.reason or "transfer_failed")
    except PlanAdmissionError as error:
        return TransferOutcome(False, error.cause, detail=error.code or error.detail)
    finally:
        operation.finish()


class PreparedTransferConnection:
    """One admitted membership exchange for direct transfer and replacement.

    Ingress supplies exact participants and authorization. The transaction
    preserves both conversations through prepare, moves the destination once,
    and retires only the captured departures after protocol settlement.
    """

    def __init__(self, original: CallSession, source_driver: LegDriver, destination_driver: LegDriver, *,
                 transaction: asyncio.Future[object] | None = None, authorize: Callable[[], bool | None] | None = None,
                 caller: str | None = None) -> None:
        _established(original)
        consultation = destination_driver.session
        _established(consultation)
        if source_driver.session is not original or original.state_runtime is not consultation.state_runtime:
            raise ValueError("The participants belong to different PBX runtimes")
        if original.control.application is not None or consultation.control.application is not None:
            raise RuntimeError("An application still owns the transferred conversation")
        self.original, self.consultation = original, consultation
        registry = original.state_runtime
        if registry is None:
            raise RuntimeError("The transfer Call has no operational runtime")
        self.registry = registry
        self.source_driver, self.destination_driver = source_driver, destination_driver
        self.authorize = authorize
        self.source_claim = EndpointClaimSelection.capture(original, source_driver.endpoint_id)
        self.destination_claim = EndpointClaimSelection.capture(consultation, destination_driver.endpoint_id)
        self.operations: list[CallOperation] = []
        self.prepared: PreparedParticipantConnection | None = None
        self.migration: PreparedParticipationMove | None = None
        self.retirements: tuple[PreparedParticipationRetirement, ...] = ()
        self.caller = caller if caller is not None else (original.caller
            if source_driver.leg.role in {"caller", "source", "trunk"} else original.callee)
        self.connected_party = (consultation.caller if destination_driver.leg.role in {
            "caller", "source", "trunk"} else consultation.callee)
        try:
            for session in dict.fromkeys((original, consultation)):
                self.operations.append(session.executor.admit("attended_transfer", scope="topology"))
            if consultation is not original:
                self.migration = destination_driver.prepare_reparent(original)
            departing = tuple(
                leg.driver for leg in original.legs.values()
                if leg is not source_driver.leg and leg is not destination_driver.leg
                and leg.driver is not None and leg.driver.current()
            )
            retained_accounts = {source_driver.endpoint_id, destination_driver.endpoint_id}
            self.departing_claims = tuple(
                EndpointClaimSelection.capture(original, endpoint_id)
                for endpoint_id in dict.fromkeys(driver.endpoint_id for driver in departing)
                if endpoint_id and endpoint_id not in retained_accounts
            )
            self.retirements = tuple(
                driver.prepare_retirement(transaction=transaction) for driver in departing
            )
            if not self.retirements:
                raise RuntimeError("The transfer has no departing participant")
            self.validate()
        except BaseException:
            self.finish()
            raise

    def validate(self) -> None:
        for operation in self.operations:
            operation.require_current()
        if self.original is not self.consultation and not self.original.routing_permissions.permits_replacement(
                self.consultation.routing_permissions):
            raise RuntimeError("The transfer requires a verified destination")
        self.source_driver.require_current()
        self.destination_driver.require_current()
        if self.authorize is not None and self.authorize() is False:
            raise RuntimeError("The transfer authorization was revoked")
        self.source_claim.require_current()
        self.destination_claim.require_current()
        for claim in self.departing_claims:
            claim.require_current()
        for retirement in self.retirements:
            retirement.validate()
        if self.migration is not None:
            self.migration.validate()
        if self.prepared is not None:
            self.prepared.validate()

    async def prepare(self) -> PreparedTransferConnection:
        try:
            self.prepared = await prepare_participant_connection(self.original,
                self.source_driver, self.destination_driver)
            self.validate()
            return self
        except BaseException:
            await self.rollback()
            raise

    def _move(self, handoff: SessionHandoff) -> None:
        original, consultation = self.original, self.consultation
        destination = self.destination_driver.leg
        for retirement in self.retirements:
            retirement.preserve_handoff(handoff)
            retirement.commit()
        if self.migration is not None:
            self.migration.preserve(handoff)
            original.inherit_routing(original, consultation)
            self.registry.move_participation(consultation, original, destination)
            if destination.endpoint_id:
                self.registry.transfer_endpoint_claim(
                    consultation.call_id, original.call_id, destination.endpoint_id,
                    receipt=self.destination_claim.receipt,
                )
                if destination.media_client_id:
                    original.bind_media_owner(destination.endpoint_id, destination.media_client_id)
                    if consultation.media_owner_for(destination.endpoint_id) == destination.media_client_id:
                        consultation.bind_media_owner(destination.endpoint_id, "")
            self.migration.publish()
            self.registry.forget_bridge_link(consultation.call_id)
            original.absorb_consultation(consultation)
        for claim in self.departing_claims:
            if original.media_owner_for(claim.endpoint_id):
                original.bind_media_owner(claim.endpoint_id, "")
            claim.release()
        original.configure_policy(outbound_trunk_id=(
            consultation.policy.outbound_trunk_id or destination.trunk_id
        ))
        original.caller = self.caller
        self.source_driver.preserve_membership(handoff)
        self.source_driver.publish_membership()

    def commit(self) -> ConnectionCommitReceipt:
        self.validate()
        prepared = self.prepared
        if prepared is None:
            raise RuntimeError("The transfer has not prepared its connection")

        def mutate() -> None:
            prepared.commit(move_participants=self._move,
                ownership_sessions=(self.consultation,), route_kind="transfer",
                connected_party=self.connected_party,
                retire=self.migration.retire if self.migration is not None else None,
                publish=lambda _relay: self.original.record_activity(CallActivityKind.TRANSFERRED,
                    destination=self.connected_party, activity_account=self.destination_driver.endpoint_id))
        commit_operations(self.operations, mutate)
        if prepared.receipt is None:
            raise RuntimeError("Transfer publication did not capture its connection")
        return prepared.receipt

    async def complete(self) -> TransferOutcome:
        if self.prepared is None or not self.prepared.committed:
            raise RuntimeError("The transfer has not committed")

        async def retire_consultation() -> None:
            old = self.consultation
            if (old is not self.original and self.registry.get_session(old.call_id) is old
                    and old.live and old.absorbed_into_call_id == self.original.call_id):
                barrier = old.start_termination(TerminationIntent(TerminalReason.FORWARDED))
                if barrier is not None:
                    await barrier

        for index, retirement in enumerate(self.retirements):
            retirement.retire(after=retire_consultation if index == 0 else None)
        try:
            await self.prepared.complete(retire=self.migration.retire if self.migration is not None else None)
            return TransferOutcome(True, TerminalReason.FORWARDED, receipt=self.prepared.receipt)
        finally:
            self.finish()

    async def rollback(self) -> None:
        try:
            if self.prepared is not None and not self.prepared.committed:
                await self.prepared.rollback()
        finally:
            self.finish()

    def finish(self) -> None:
        for operation in self.operations:
            operation.finish()


async def attended_transfer(original: CallSession, operator: CallLeg, consultation: CallSession, *,
                            consultation_operator: CallLeg | None = None, transaction: asyncio.Future[object] | None = None,
                            authorize: Callable[[], bool | None] | None = None) -> TransferOutcome:
    """Select the retained peers once, then use the common membership exchange."""
    _established(original)
    _established(consultation)
    if original is consultation:
        raise ValueError("An attended transfer requires two distinct calls")
    if not original.routing_permissions.permits_replacement(consultation.routing_permissions):
        return TransferOutcome(False, TerminalReason.FORBIDDEN, detail="destination_not_allowed")
    if consultation_operator is None:
        if not operator.endpoint_id:
            raise RuntimeError("The consultation requires an identified operator")
        consultation_operator = select_participant(consultation, endpoint_id=operator.endpoint_id)
    if operator.endpoint_id and consultation_operator.endpoint_id != operator.endpoint_id:
        raise RuntimeError("The consultation belongs to another operator")
    if not operator.endpoint_id and authorize is None:
        raise RuntimeError("The transfer has no admitted operator identity")
    source = select_participant(original, peer_of=operator.leg_id)
    destination = select_participant(consultation, peer_of=consultation_operator.leg_id)
    if source.driver is None or destination.driver is None:
        raise RuntimeError("The transfer requires both permanent participant drivers")
    prepared = PreparedTransferConnection(original, source.driver, destination.driver,
        transaction=transaction, authorize=authorize)
    try:
        await prepared.prepare()
        prepared.commit()
        return await prepared.complete()
    except BaseException:
        await prepared.rollback()
        raise
