# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Immutable destination facts selected before handing an existing call to its target."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Protocol
from collections.abc import Awaitable

from ..call.route_selection import DestinationSelection

if TYPE_CHECKING:
    from ..call.registry import CallRegistryOperations
    import asyncio
    from ..call.route_receipt import ForwardAdmissionReceipt, TransferResult
    from ..call.snapshots import CallPrecondition
    from ..call.leg_driver import LegDriver
    from ..plan.dial_plan import RingPolicy
    from ..call.session import CallSession
    from ..plan.peer import Peer
    from ..account.phone_endpoint import PhoneEndpoint
    from ..plan.roster import RosterEntry
    from ..plan.routing import RouteDecision
    from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission
    from .offers import AccountOfferObserver


@dataclass(frozen=True, slots=True)
class ForwardPlan:
    """Admitted destination snapshot; session ownership is rechecked at commit."""

    destination: str
    decision: RouteDecision
    peers: tuple[Peer, ...]
    roster_entries: tuple[RosterEntry, ...]
    browser_endpoint: PhoneEndpoint | None
    initial_selection: bool
    preselected: bool
    ring_timeout: float | None
    on_failure: str
    ring_policy: RingPolicy | None = None
    selection: DestinationSelection | None = None

    @property
    def shown_destination(self) -> str:
        """The label for events, entities and phones, never a linked contact's number."""
        return self.selection.shown_destination if self.selection is not None else self.destination

    @property
    def policy_endpoint_id(self) -> str:
        """Identify the account whose forwarding rules may handle a failed offer."""
        if self.selection is not None and not self.selection.follow_account_forwarding:
            return ""
        if self.decision.account is not None:
            return self.decision.account.endpoint_id
        if self.browser_endpoint is not None:
            return self.browser_endpoint.endpoint_id
        entry = self.decision.entry
        return str(entry.reference.endpoint_id or "") if entry is not None else ""


class ForwardSourceAuthority(Protocol):
    """The exact Call owner that may release its source to an admitted route."""

    @property
    def session(self) -> CallSession: ...
    def require_current(self) -> None: ...


@dataclass(frozen=True, slots=True)
class ForwardRequest[Membership = object]:
    call_id: str
    selection: DestinationSelection
    on_failure: str
    expected_state: str
    expected_sequence: int
    initial_selection: bool
    trunk_id: str
    precondition: CallPrecondition | None
    control_endpoint_id: str
    resolved_decision: RouteDecision | None
    ring_timeout: float | None
    queue_offer: AccountOfferObserver | None
    source_driver: LegDriver | None = None
    membership_change: Membership | None = None
    resume_plan: ForwardPlan | None = None
    pickup_claim: PickupAdmission | None = None
    source_authority: ForwardSourceAuthority | None = None
    configured_number: bool = False

    @property
    def destination(self) -> str:
        return self.selection.destination

    @property
    def initial_deposit(self) -> bool:
        from ..plan.directory import MailboxMode
        from ..plan.routing import RouteAction

        decision = self.resolved_decision
        return bool(
            self.initial_selection
            and self.queue_offer is None
            and decision is not None
            and decision.action is RouteAction.VOICEMAIL
            and decision.entry is not None
            and decision.entry.mailbox is not None
            and decision.entry.mailbox.mode is MailboxMode.DEPOSIT
        )


@dataclass(frozen=True, slots=True)
class ForwardAdmission[Membership = object]:
    """Admit requests only while the endpoint that supplied this route owns the Call."""

    registry: CallRegistryOperations
    current_registry: Callable[[], CallRegistryOperations | None]
    submit: Callable[[ForwardRequest[Membership]], Awaitable[ForwardAdmissionReceipt]]

    def owns(self, session: CallSession) -> bool:
        """Match a live registry, the exact generation and the original entry binding."""
        return (self.registry.active and self.current_registry() is self.registry
                and session.state_runtime is self.registry
                and self.registry.get_session(session.call_id, generation=session.generation) is session)

    async def admit(self, request: ForwardRequest[Membership]) -> ForwardAdmissionReceipt:
        """Reject a request captured before endpoint reload, even when a Call-ID is reused."""
        from ..call.operations import OperationRevoked

        if not self.registry.active or self.current_registry() is not self.registry:
            raise OperationRevoked("The endpoint that admitted this route has changed")
        return await self.submit(request)

    async def forward(self, *, call_id: str, destination: str, on_failure: str = "resume",
                      expected_state: str = "", expected_sequence: int = 0,
                      initial_selection: bool = False, trunk_id: str = "",
                      precondition: CallPrecondition | None = None, control_endpoint_id: str = "",
                      ringing_timeout: float | None = None,
                      selection: DestinationSelection | None = None,
                      configured_number: bool = False) -> asyncio.Task[TransferResult]:
        """Translate an ordinary forward command and return the accepted Call-owned task."""
        destination = destination.strip()
        if configured_number and (selection is None
                or selection != DestinationSelection.configured(
                    destination, number_kind=selection.number_kind, number_owner=selection.number_owner)
                or not destination.removeprefix("+").isascii() or not destination.removeprefix("+").isdigit()):
            raise ValueError("A configured external number must be a literal number")
        request: ForwardRequest[Membership] = ForwardRequest(
            call_id=call_id.strip(),
            selection=selection.require_destination(destination) if selection is not None else DestinationSelection(destination),
            on_failure=(on_failure or "resume").strip().lower(), expected_state=expected_state.strip().lower(),
            expected_sequence=expected_sequence, initial_selection=initial_selection, trunk_id=trunk_id,
            precondition=precondition, control_endpoint_id=control_endpoint_id, resolved_decision=None,
            ring_timeout=ringing_timeout, queue_offer=None, configured_number=configured_number,
        )
        receipt = await self.admit(request)
        return receipt.task
