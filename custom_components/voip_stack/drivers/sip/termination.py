# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Capture terminal SIP work before the core revokes a call's mutations.

Wire responses and received observations belong to the SIP adapter. The core
receives a cause and later runs this exact-resource preparation; it never uses
a response status, a method name or a diagnostic string as a lifecycle command.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from .outcomes import sip_failure_response, terminal_reason_fields

if TYPE_CHECKING:
    from ...pbx.call.claims import EndpointClaimReceipt
    from ...pbx.call.session import CallLeg


class SipTerminalEvent(StrEnum):
    RESPONSE = "SIP_RESPONSE"
    BYE = "BYE"
    CANCEL = "CANCEL"


@dataclass(frozen=True, slots=True)
class SipTerminalResponse:
    """An explicit final response requested at a SIP ingress boundary."""

    status: int
    phrase: str = ""

    def __post_init__(self):
        if type(self.status) is not int or not 300 <= self.status <= 699:
            raise ValueError("Terminal SIP responses require a final failure status")
        if not isinstance(self.phrase, str):
            raise TypeError("A SIP response phrase must be text")


@dataclass(frozen=True, slots=True)
class SipResponseObservation:
    """Diagnostic protocol evidence, with no right to terminate or send."""

    status: int = 0
    phrase: str = ""
    event: SipTerminalEvent = SipTerminalEvent.RESPONSE
    call_id: str = ""
    remote: bool = True

    def __post_init__(self):
        if type(self.status) is not int or (self.status and not 100 <= self.status <= 699):
            raise ValueError("A SIP observation needs an actual response status")
        if not isinstance(self.event, SipTerminalEvent):
            raise TypeError("A SIP observation requires SipTerminalEvent")


@dataclass(frozen=True, slots=True)
class SipTerminalOutcome:
    intent: TerminationIntent
    observation: SipResponseObservation


def parse_sip_terminal(result: str, *, initiator=TerminationInitiator.INTERNAL,
                       detail: str = "", status: int = 0, phrase: str = "",
                       call_id: str = "") -> SipTerminalOutcome:
    """Translate observed wire/legacy labels once at their ingress boundary."""
    values = terminal_reason_fields(result, detail=detail, sip_status=status)
    reason = TerminalReason(values["reason"])
    event = (SipTerminalEvent.BYE if reason is TerminalReason.REMOTE_HANGUP
             else SipTerminalEvent.CANCEL if reason is TerminalReason.CANCELLED
             else SipTerminalEvent.RESPONSE)
    return SipTerminalOutcome(
        TerminationIntent(reason, initiator=initiator, detail=values["terminal_detail"]),
        SipResponseObservation(values.get("sip_status_code", 0), phrase, event, call_id),
    )


def terminal_response(intent: TerminationIntent) -> SipTerminalResponse:
    """Map a call terminal decision independently of outbound-offer outcomes."""
    # These are explicit local-response policies, not aliases parsed from detail.
    if intent.reason is TerminalReason.RUNTIME_SHUTDOWN:
        return SipTerminalResponse(503, "Service Unavailable")
    if (intent.initiator is TerminationInitiator.APPLICATION
            and intent.reason in {TerminalReason.UNAVAILABLE, TerminalReason.APPLICATION_FAILED}):
        return SipTerminalResponse(503, "Service Unavailable")
    if intent.reason is TerminalReason.ROUTE_FAILED and intent.initiator is TerminationInitiator.ROUTING:
        return SipTerminalResponse(503, "Service Unavailable")
    if intent.reason is TerminalReason.NO_ANSWER or (
            intent.reason is TerminalReason.TIMEOUT and intent.initiator is TerminationInitiator.TIMEOUT):
        return SipTerminalResponse(480, "Temporarily Unavailable")
    status, phrase, _, _ = sip_failure_response(intent.reason)
    return SipTerminalResponse(status, phrase)


def signaling_endpoints(servers):
    """Enumerate concrete listener owners without a later name-based lookup."""
    pending = list(servers)
    seen = set()
    while pending:
        value = pending.pop(0)
        if value is None or id(value) in seen:
            continue
        seen.add(id(value))
        if hasattr(value, "active_dialogs") and hasattr(value, "pending_invites"):
            yield value
            continue
        expand = getattr(value, "_dialog_endpoints", None)
        if expand is not None:
            pending.extend(expand())
        else:
            pending.append(getattr(value, "endpoint", None))
            pending.extend(getattr(value, "endpoints", ()))
            pending.extend(getattr(value, "servers", ()))


@dataclass(frozen=True, slots=True)
class _IncomingTermination:
    endpoint: Any
    call_id: str
    record: Any
    dialog: bool
    response: SipTerminalResponse
    reason: TerminalReason

    def current(self):
        records = self.endpoint.active_dialogs if self.dialog else self.endpoint.pending_invites
        return records.get(self.call_id) is self.record

    async def run(self):
        if not self.current():
            return None
        if self.dialog:
            release = getattr(self.endpoint, "async_release_dialog", self.endpoint.async_send_bye)
            sent = await release(self.call_id)
            return SipResponseObservation(event=SipTerminalEvent.BYE,
                call_id=self.call_id, remote=False) if sent else None
        sent = self.endpoint.send_final_response(self.call_id,
            self.response.status, self.response.phrase, decline_reason=self.reason.value)
        return (SipResponseObservation(self.response.status, self.response.phrase,
            call_id=self.call_id, remote=False) if sent else None)


@dataclass(eq=False, slots=True)
class SipTerminationPreparation:
    """An admitted session, exact legs and concrete SIP records captured together."""

    session: Any
    control: Any
    legs: tuple[Any, ...]
    incoming: tuple[_IncomingTermination, ...]
    received: tuple[SipResponseObservation, ...] = ()
    sent: list[SipResponseObservation] = field(default_factory=list)
    _ran: bool = False
    outgoing: tuple[Any, Any] | None = None
    bye_sent: asyncio.Future[bool] | None = None
    accounts: tuple[tuple[EndpointClaimReceipt, tuple[CallLeg, ...]], ...] = ()
    connected: frozenset[str] = frozenset()
    response_delegated: bool = False

    def validate(self, session):
        registry = session.state_runtime
        if (session is not self.session or not session.live
                or session.control is not self.control
                or (registry is not None and registry.get_session(session.call_id) is not session)
                or any(session.legs.get(leg.leg_id) is not leg for leg in self.legs)):
            raise RuntimeError("The terminal preparation no longer owns this call")

    @property
    def observations(self):
        return self.received + tuple(self.sent)

    def released(self, endpoint_id):
        """Whether this ending call already gave the account back."""
        return any(claim.endpoint_id == endpoint_id and not claim.retained for claim, _legs in self.accounts)

    def _abandon_offers(self, errors):
        """Withdraw every unanswered offer and return the legs it ends.

        A phone that never replied cannot receive CANCEL (RFC 3261, 9.1).
        Its client keeps listening for a late reply, without the account.
        """
        ended = set()
        for _claim, legs in self.accounts:
            for leg in legs:
                client = leg.dialog
                if client is None or client.dialog is not None or self.session.legs.get(leg.leg_id) is not leg:
                    continue
                try:
                    client.request_cancel()
                    ended.add(leg.sip_call_id)
                except Exception as error:
                    errors.append(error)
        return ended

    async def _release_accounts(self, ended, errors):
        """Release an account once none of its legs can still carry a call.

        A card has no dialog of its own: it stays in the call until every
        connected phone has been told that the call is over.
        """
        for claim, legs in self.accounts:
            awaited = {leg.sip_call_id for leg in legs if leg.sip_call_id}
            if any(not leg.sip_call_id for leg in legs):
                awaited |= self.connected
            if not claim.retained or not awaited <= ended:
                continue
            try:
                for leg in legs:
                    if leg.sip_call_id and leg.media is not None:
                        leg.media.quiesce()
                await claim.resource.close(self.session.terminal_reason)
            except BaseException as error:
                errors.append(error)

    async def run(self):
        if self._ran:
            return
        self._ran = True
        errors = []
        ended = {item.call_id for item in self.received
                 if item.event in {SipTerminalEvent.BYE, SipTerminalEvent.CANCEL}}
        if self.response_delegated:
            ended.add(self.session.call_id)
        ended |= self._abandon_offers(errors)
        await self._release_accounts(ended, errors)
        observing_bye = False
        # A silent losing INVITE can retain its sockets until Timer B.
        # Start the selected client's single BYE owner before draining Dial.
        if self.outgoing is not None:
            leg, client = self.outgoing
            if self.session.legs.get(leg.leg_id) is leg and leg.dialog is client and client.dialog is not None:
                try:
                    if self.accounts and self.bye_sent is None:
                        if await client.async_release_dialog():
                            self.sent.append(SipResponseObservation(event=SipTerminalEvent.BYE,
                                call_id=leg.sip_call_id, remote=False))
                    elif self.bye_sent is None:
                        client.bye()
                    else:
                        observing_bye = client.bye(sent=self.bye_sent)
                except Exception as error:
                    errors.append(error)
        if not observing_bye and self.bye_sent is not None and not self.bye_sent.done():
            self.bye_sent.set_result(False)
        for action in self.incoming:
            try:
                observed = await action.run()
                if observed is not None:
                    self.sent.append(observed)
            except BaseException as error:
                errors.append(error)
        ended.update(item.call_id for item in self.sent)
        await self._release_accounts(ended, errors)
        if errors:
            raise BaseExceptionGroup("Terminal SIP signaling failed", errors)


def prepare_termination(session, intent, *, servers=(), response=None,
                        observation=None, source_response_delegated=False):
    """Prepare without network I/O; no later lookup may acquire a successor.

    An ingress returning a final SipInviteResult delegates only its pending
    source response. Established dialogs and other owned legs still retire.
    Empty routing windows have no admitted signaling and therefore no action.
    """
    session.ensure_live()
    response = response or terminal_response(intent)
    if not isinstance(response, SipTerminalResponse):
        raise TypeError("A terminal response belongs to the SIP driver")
    if not response.phrase:
        response = SipTerminalResponse(response.status, terminal_response(intent).phrase)
    legs = tuple(session.legs.values())
    wire_ids = {leg.sip_call_id for leg in legs if leg.sip_call_id and leg.dialog is None}
    for invite in (session.artifacts.pending_invite, session.artifacts.caller_invite):
        identity = str(getattr(invite, "call_id", ""))
        if identity:
            wire_ids.add(identity)
    wire_ids.difference_update(session.retired_signaling_ids)
    received = [observation] if observation is not None else []
    for leg in legs:
        captured = getattr(leg.driver, "terminal_observation", None)
        if captured is not None and captured not in received:
            received.append(captured)
    incoming = []
    for endpoint in signaling_endpoints(servers):
        for identity in sorted(wire_ids):
            dialog = endpoint.active_dialogs.get(identity)
            pending = endpoint.pending_invites.get(identity)
            if dialog is not None:
                incoming.append(_IncomingTermination(endpoint, identity, dialog, True, response, intent.reason))
            elif pending is not None and not (source_response_delegated and identity == session.call_id):
                incoming.append(_IncomingTermination(endpoint, identity, pending, False, response, intent.reason))
    from ...pbx.call.phases import LegKind, LegPhase

    outgoing = None
    selected = getattr(session.artifacts.dial_attempt, "selected_payload", None)
    client = getattr(selected, "client", None)
    if getattr(client, "dialog", None) is not None:
        for leg in legs:
            if (leg.dialog is client and leg.phase in (LegPhase.ANSWERED, LegPhase.HELD)
                    and not any(item.remote and item.event is SipTerminalEvent.BYE
                                and item.call_id == leg.sip_call_id for item in received)):
                outgoing = leg, client
                break
    accounts = []
    registry = session.state_runtime
    for endpoint_id in dict.fromkeys(leg.endpoint_id for leg in legs if leg.endpoint_id):
        owned = tuple(leg for leg in legs if leg.endpoint_id == endpoint_id)
        claim = registry.endpoint_claim_receipt(session.call_id, endpoint_id) if registry is not None else None
        if (claim is not None and claim.session is session
                and all(leg.kind is LegKind.BROWSER or leg.kind is LegKind.SIP and leg.sip_call_id
                        for leg in owned)):
            accounts.append((claim, owned))
    return SipTerminationPreparation(session, session.control, legs, tuple(incoming), tuple(received),
                                     outgoing=outgoing, accounts=tuple(accounts),
                                     connected=frozenset(leg.sip_call_id for leg in legs if leg.sip_call_id
                                                         and leg.phase in {LegPhase.ANSWERED, LegPhase.HELD}),
                                     response_delegated=source_response_delegated)


def observed_termination(session):
    """Return received evidence first, otherwise the emitted terminal action."""
    prepared = session.termination_preparation
    if not isinstance(prepared, SipTerminationPreparation):
        return None
    return (prepared.received[-1] if prepared.received
            else prepared.sent[-1] if prepared.sent else None)
