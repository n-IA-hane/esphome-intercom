# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Document candidates on a PBX Dial. Required audio is prepared before admission."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from typing import Protocol, TYPE_CHECKING

from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.phases import LegPhase
from ...pbx.dial.offers import CommandDialOutcome
from ...pbx.dial.offers import DialCandidate, DialDisposition, DialOutcome, LegCloseMode
from ...pbx.dial.participations import AdmittedCandidate, DialOffers
from ...pbx.call.route_selection import DestinationSelection, RouteChoice

if TYPE_CHECKING:
    from ...pbx.call.session import CallLeg, CallSession
    from ...pbx.account.browser_documents import BrowserDocument
    from ...pbx.dial.dial_attempt import DialAttempt
    from .document_connections import PreparedDocumentEndpoint


class FrameReceiver(Protocol):
    """An authenticated in-process receiver of one account's audio offer."""

    user_id: str
    client_id: str

    def current(self) -> bool: ...
    async def ring(self, offer: BrowserOffer) -> bool: ...
    def attach(self, endpoint: PreparedDocumentEndpoint) -> None: ...
    async def close(self) -> None: ...


@dataclass(frozen=True, slots=True)
class BrowserLeg:
    """One live document, pending popup or in-process receiver of a SIP account."""

    member: str
    endpoint_id: str
    name: str
    device_id: str
    pickup: bool = False
    selection: DestinationSelection | None = None
    media_client_id: str = ""
    presence_token: object | None = None
    presence_record: BrowserDocument | None = None
    tier: int = 0
    order: int = 0
    popup_pending: bool = False
    receiver: FrameReceiver | None = None

    @property
    def candidate_id(self) -> str:
        return f"browser:{self.endpoint_id}:{self.media_client_id}"

    def admitted_candidate(self, dial: DialAttempt[DocumentOffers], *, present=None) -> AdmittedCandidate | None:
        """Capture the document grant already prepared on the exact Dial offer."""
        endpoint = dial.offers.prepared_for(self)
        if endpoint.leg.driver is None:
            return None
        return AdmittedCandidate(endpoint.leg, self.name, bind_connection=endpoint.adopt_connection,
                                 bind_application=endpoint.adopt_committed)


class BrowserOffer:
    """One response mailbox for an exact live document and connection lease."""

    def __init__(self, documents: DocumentOffers, leg):
        self.documents = documents
        self.owner = owner = documents.dial
        self.leg = leg
        self.participant = (owner.session.legs.get(leg.candidate_id)
            or owner.session.legs.get(f"browser:{leg.endpoint_id}"))
        self.controller_grant = (owner.session.controllers.document_grant_for(self.participant.leg_id)
            if self.participant is not None else None)
        self.response = asyncio.get_running_loop().create_future()
        self.completion = asyncio.get_running_loop().create_future()
        self.choice = None
        self.prepared = None
        self.outcome = None
        self._prepare_slot = None
        self.closed = False
        self.started = False

    def current_participant(self, session: CallSession) -> CallLeg | None:
        leg = self.participant
        if (leg is not None and session.legs.get(leg.leg_id) is leg
                and session.controllers.document_grant_for(leg.leg_id) is self.controller_grant):
            return leg
        return None

    def respond(self, choice):
        if self.closed or not self.owner.accepting:
            return False
        if (choice.endpoint_id != self.leg.endpoint_id
                or choice.media_client_id != self.leg.media_client_id
                or not self.documents.current(self.leg)):
            return False
        if self.response.done():
            return not self.response.cancelled() and self.choice == choice
        self.choice = choice
        self.response.set_result(choice)
        return True

    def receiver_withdrawn(self, receiver):
        """A revoked receiver may wake only its own offer, never submit an answer."""
        if receiver is self.leg.receiver and not self.response.done():
            self.response.set_result(None)

    async def dial(self):
        try:
            self.outcome = await self._dial()
            if not self.outcome.answered:
                # Settlement publishes the account state synchronously. A
                # document subscriber must no longer see this offer ringing.
                self.closed = True
                self.documents.settle(self)
                if not self.completion.done():
                    self.completion.set_result(None)
                if self.leg.receiver is not None:
                    await self.leg.receiver.close()
            return self.outcome
        except asyncio.CancelledError:
            self.outcome = DialOutcome(DialDisposition.CANCELLED, cause=TerminalReason.CANCELLED)
            raise

    async def _dial(self):
        self.started = True
        if not self.documents.current(self.leg):
            return DialOutcome(DialDisposition.UNAVAILABLE, reason="document_disconnected")
        if not self.owner.account_offered(self.leg.endpoint_id):
            return DialOutcome(DialDisposition.CANCELLED)
        if self.leg.receiver is not None and not await self.leg.receiver.ring(self):
            return DialOutcome(DialDisposition.UNAVAILABLE, reason="receiver_unavailable")
        choice = await asyncio.shield(self.response)
        if choice is None or not self.documents.current(self.leg):
            return DialOutcome(DialDisposition.UNAVAILABLE, reason="document_disconnected")
        disposition = (DialDisposition.ANSWERED if choice.action == "answer_ha" else
            DialDisposition.MEDIA_INCOMPATIBLE if choice.decline_reason == "media_incompatible" else
            DialDisposition.BUSY if choice.action == "busy" else DialDisposition.DECLINED)
        if disposition is DialDisposition.ANSWERED:
            # A normal call prepares one replaceable account participation.
            # Fanout adopts distinct document legs, so their media preparations
            # do not serialize behind an unrelated document's READY.
            slot_key = (self.leg.endpoint_id if self.owner.acceptance_limit == 1
                else self.leg.candidate_id)
            slot = self.documents.prepare_slots.setdefault(slot_key, asyncio.Lock())
            await slot.acquire()
            self._prepare_slot = slot
            try:
                self.owner.require_accepting()
                if self.documents.prepare is None:
                    raise RuntimeError("The document offer has no media preparation driver")
                self.prepared = await self.documents.prepare(self.leg, choice)
                self.owner.require_accepting()
                if not self.documents.current(self.leg):
                    raise RuntimeError("The document connection changed during preparation")
            except asyncio.CancelledError:
                await self.close(LegCloseMode.CANCEL_OR_BYE)
                raise
            except Exception:
                await self.close(LegCloseMode.CANCEL_OR_BYE)
                return DialOutcome(DialDisposition.MEDIA_INCOMPATIBLE, reason="media_preparation_failed")
        return CommandDialOutcome(disposition, choice=choice, reason=choice.decline_reason,
            termination_intent=choice.termination_intent)

    async def close(self, _mode):
        self.closed = True
        if not self.response.done():
            self.response.cancel()
        if not self.completion.done():
            self.completion.set_result(None)
        try:
            if self.prepared is not None and not self.prepared.committed:
                await self.prepared.rollback()
        finally:
            self.release_slot()
            if self.leg.receiver is not None:
                await self.leg.receiver.close()

    def release_slot(self):
        if self._prepare_slot is not None:
            slot, self._prepare_slot = self._prepare_slot, None
            slot.release()

    def candidate(self):
        return DialCandidate(self.leg.candidate_id, self.dial, self.close,
            tier=self.leg.tier, order=self.leg.order, endpoint_id=self.leg.endpoint_id)


class DocumentOffers(DialOffers[BrowserOffer]):
    """Receive terminal responses and manage the exact frame preparations of a Dial."""

    def __init__(self, current, prepare=None, legs=None, *, late_answers=False) -> None:
        super().__init__()
        self._document_current = current
        self.late_answers = late_answers
        self.prepare = prepare
        self.legs = legs if legs is not None else []
        self.prepare_slots: dict[str, asyncio.Lock] = {}

    def current(self, leg):
        if leg.receiver is not None:
            return leg.receiver.current()
        # A dormant popup keeps the offer open without acquiring a media grant.
        return leg.popup_pending or self._document_current(leg)

    def bind_participant(self, payload, participant, grant, *, prepared=None):
        self.dial.require_accepting()
        offer = self.pending[payload.candidate_id]
        if (offer.leg is not payload or self.dial.session.legs.get(participant.leg_id) is not participant
                or self.dial.session.controllers.document_grant_for(participant.leg_id) is not grant):
            raise RuntimeError("The prepared document does not belong to this offer")
        offer.participant, offer.controller_grant = participant, grant
        if prepared is not None:
            offer.prepared = prepared

    def settle(self, offer):
        """Publish one failed document without withdrawing another contact."""
        from ...pbx.call.observations import terminal_observation
        from ...pbx.call.phases import LegPhase
        from ...pbx.call.session import SessionHandoff

        # Pickup owns an entire provisional admission, including membership,
        # controller and claim rollback. Its close publishes that withdrawal
        # atomically; settling the generic offer here would publish it twice.
        if offer.leg.pickup:
            return
        session, participant = self.dial.session, offer.participant
        if (not self.dial.routing_current or participant is None
                or session.legs.get(participant.leg_id) is not participant
                or session.controllers.document_grant_for(participant.leg_id) is not offer.controller_grant
                or participant.phase is not LegPhase.RINGING):
            return
        endpoint_id = offer.leg.endpoint_id
        if self.dial.offer_claim_replaced(endpoint_id):
            return
        pending = [other for other in self.pending.values()
            if other is not offer and other.leg.endpoint_id == endpoint_id
            and not other.closed and (other.outcome is None or other.outcome.answered)
            and self.current(other.leg)]
        # Ordinary document offers share a ringing account participant;
        # independent outputs may instead have distinct permanent legs.
        if any(other.participant is participant for other in pending):
            return
        ended = {LegPhase.CLOSING, LegPhase.CLOSED}
        pending_outbound = any(
            attempt.endpoint_id == endpoint_id and (
                (leg := attempt.retirement.participant) is None
                or session.legs.get(leg.leg_id) is not leg or leg.phase not in ended
            )
            for attempt in self.dial.attempts
        )
        registry, outcome = session.state_runtime, offer.outcome
        with SessionHandoff(registry, session):
            registry.observe_leg(session.call_id, participant,
                role=participant.role, endpoint_id=endpoint_id,
                state=terminal_observation(outcome.terminal_reason),
                generation=session.generation, cause=outcome.terminal_reason,
                termination_intent=outcome.termination_intent)
            if (session.endpoint_claims.get(endpoint_id) == "group_candidate"
                    and not pending and not pending_outbound
                    and not any(leg.endpoint_id == endpoint_id and leg.phase not in ended
                        for leg in session.legs.values())):
                self.dial.release_offered_claim(endpoint_id, retain_participant=True)

    def candidate(self, leg, *, timeout=None):
        self.dial.require_accepting()
        existing = self.pending.get(leg.candidate_id)
        if existing is not None:
            if existing.leg is not leg:
                raise ValueError("A Dial document offer identity cannot be replaced")
            candidate = existing.candidate()
        else:
            offer = BrowserOffer(self, leg)
            if offer.participant is not None and not self.dial.has_claim(leg.endpoint_id):
                claim = self.dial.session.state_runtime.endpoint_claim_receipt(self.dial.session.call_id, leg.endpoint_id)
                if claim is not None:
                    self.dial.retain_claim(claim)
            self.pending[leg.candidate_id] = offer
            candidate = offer.candidate()
        if timeout is None:
            return candidate

        async def bounded_offer():
            from ...core.clock import result_until
            clock = self.dial.session.state_runtime.clock
            deadline = clock.time() + timeout
            pending = self.dial.operation.spawn(candidate.dial(), name=leg.candidate_id)
            try:
                return await result_until(pending, deadline, clock=clock)
            except TimeoutError:
                return DialOutcome(DialDisposition.TIMEOUT, cause=TerminalReason.NO_ANSWER)

        return replace(candidate, dial=bounded_offer)

    def respond(self, choice):
        """A document failure never resolves the account's control mailbox."""
        if choice.action == "answer_ha" and choice.media_client_id:
            receipt = next((item for item in self.dial.adoptions.values()
                if getattr(item.payload, "endpoint_id", "") == choice.endpoint_id
                and getattr(item.payload, "media_client_id", "") == choice.media_client_id), None)
            if receipt is not None and receipt.current:
                return True
        self.dial.require_accepting()
        if choice.media_client_id:
            offer = self.pending.get(f"browser:{choice.endpoint_id}:{choice.media_client_id}")
            return offer is not None and offer.respond(choice)
        if choice.action == "answer_ha":
            # A document must identify itself to acquire its own media grant.
            return False
        accepted = False
        for offer in self.pending.values():
            if offer.leg.endpoint_id == choice.endpoint_id:
                from dataclasses import replace
                accepted = offer.respond(replace(choice,
                    media_client_id=offer.leg.media_client_id)) or accepted
        return accepted

    def choice_for(self, payload):
        offer = self.pending.get(getattr(payload, "candidate_id", ""))
        return offer.choice if offer is not None and offer.choice is not None else RouteChoice()

    async def wait_for_adoption(self, endpoint_id, document_id):
        """Await this command's committed participation, outside the executor."""
        offer = self.pending.get(f"browser:{endpoint_id}:{document_id}")
        if offer is None:
            raise RuntimeError("The document has no offered participation")
        receipt = await asyncio.shield(offer.completion)
        if receipt is None or not receipt.current:
            reason = offer.outcome.reason if offer.outcome is not None else "answered_elsewhere"
            raise RuntimeError(reason or "The document offer was not adopted")
        return receipt

    def admit_document(self, record, user_id, endpoint):
        """Join an actively offered account through its existing Dial arbiter."""
        self.dial.require_accepting()
        if (not self.late_answers or self.dial.acceptance_limit != 1 or endpoint is None
                or not user_id or record.user_id != user_id
                or record.endpoint_id != endpoint.endpoint_id):
            raise RuntimeError("The document has no active account offer")
        key = f"browser:{record.endpoint_id}:{record.document_id}"
        if key in self.pending:
            return self.require_user(record.endpoint_id, record.document_id, user_id)
        session = self.dial.session
        template = next((offer.leg for offer in self.pending.values()
            if offer.leg.endpoint_id == record.endpoint_id and offer.started and not offer.closed
            and (participant := offer.current_participant(session)) is not None
            and participant.phase is LegPhase.RINGING), None)
        if template is not None:
            leg = replace(template, media_client_id=record.document_id,
                presence_token=record.token, presence_record=record, popup_pending=False, receiver=None)
        else:
            # Unlaunched tiers have no current ringing SIP participant. A
            # source/caller leg is never one of this Dial's outbound attempts.
            native = next((attempt for attempt in self.dial.attempts
                if attempt.endpoint_id == record.endpoint_id
                and (participant := attempt.retirement.participant) is not None
                and session.legs.get(participant.leg_id) is participant
                and participant.phase is LegPhase.RINGING and participant.role == "callee"), None)
            if native is None:
                raise RuntimeError("The account has no actively ringing recipient")
            leg = BrowserLeg(native.member, record.endpoint_id, endpoint.name, endpoint.device_id,
                selection=native.retirement.participant.selection,
                media_client_id=record.document_id, presence_token=record.token,
                presence_record=record, tier=native.tier, order=native.order)
        if not self.current(leg):
            raise RuntimeError("The document connection changed before admission")
        candidate = self.candidate(leg)
        self.legs.append(leg)
        self.dial.operation.spawn(self.dial.offer(candidate, leg),
            name=f"late-document:{leg.candidate_id}")
        return self.pending[key]

    def require_user(self, endpoint_id, document_id, user_id):
        """The command principal may speak only for its own live HA document."""
        offer = self.pending.get(f"browser:{endpoint_id}:{document_id}")
        if (offer is None or offer.leg.popup_pending or offer.leg.receiver is not None
                or not user_id or not self.current(offer.leg)
                or offer.leg.presence_record.user_id != user_id):
            raise RuntimeError("The responding document belongs to another HA session")
        return offer

    def prepared_for(self, payload):
        offer = self.pending.get(getattr(payload, "candidate_id", ""))
        if offer is None or offer.prepared is None:
            raise RuntimeError("The document has not prepared an answer")
        return offer.prepared


_LOGGER = logging.getLogger(__name__)


def settle_browser_candidates(
    registry,
    browser_legs: list[BrowserLeg],
    *,
    dial,
    call_id: str,
    state: str,
    reason: str,
    keep_endpoint_id: str = "",
    retain_claim_endpoint_id: str = "",
    termination_intent: TerminationIntent | None = None,
) -> None:
    """Settle only the exact offered participants still owned by this Dial."""

    session = dial.session
    ended = {LegPhase.CLOSING, LegPhase.CLOSED}
    retired = set()
    for leg in browser_legs:
        if (registry.get_session(call_id, generation=session.generation) is not session
                or not session.live or session.artifacts.dial_attempt is not dial
                or session.control is not dial.operation.control):
            return
        if leg.endpoint_id == keep_endpoint_id or dial.offer_claim_replaced(leg.endpoint_id):
            continue
        offer = dial.offers.pending.get(leg.candidate_id)
        participant = offer.participant if offer is not None and offer.leg is leg else None
        if (participant is None or id(participant) in retired
                or session.legs.get(participant.leg_id) is not participant
                or participant.phase in ended):
            continue
        if (session.controllers.document_grant_for(participant.leg_id) is not offer.controller_grant
                and (offer.prepared is None or offer.prepared.leg is not participant
                    or not offer.prepared.controller_rollback_current(offer.controller_grant))):
            continue
        retired.add(id(participant))
        if leg.endpoint_id == retain_claim_endpoint_id:
            # A different transport of this same account won. Retire only the
            # HA branch; its shared account claim and conversation survive.
            registry.observe_leg(call_id, participant, role=participant.role,
                endpoint_id=leg.endpoint_id, state=state, generation=session.generation)
            continue
        try:
            with registry.state_operation():
                if not any(other is not participant and other.endpoint_id == leg.endpoint_id
                        and other.phase not in ended for other in session.legs.values()):
                    dial.release_offered_claim(leg.endpoint_id, retain_participant=True)
                registry.observe_leg(session.call_id, participant,
                    role=participant.role, endpoint_id=leg.endpoint_id, state=state,
                    generation=session.generation, cause=TerminalReason(reason),
                    termination_intent=termination_intent)
        except Exception:  # noqa: BLE001 - observer failure must not leak claims.
            _LOGGER.exception(
                "SIP ring group candidate cleanup publication failed "
                "call_id=%s endpoint_id=%s",
                call_id,
                leg.endpoint_id,
            )
