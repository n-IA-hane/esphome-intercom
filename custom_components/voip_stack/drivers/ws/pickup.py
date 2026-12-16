# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Stage a document pickup and withdraw only its own participant and grants."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol, TypeVar, TYPE_CHECKING

from ...pbx.call.activity import CallActivityKind
from ...pbx.call.causes import TerminalReason
from ...pbx.call.claims import EndpointClaimReceipt
from ...pbx.call.session import CallLeg, CallSession, SessionHandoff
from ...pbx.dial.offers import LegCloseMode
from ...pbx.dial.pickup_admission import PickupError, pickup_driver_for
from ...pbx.dial.pickup_offers import PickupOfferPreparation, PreparedPickupOffer
from .dial import BrowserOffer, DocumentOffers

if TYPE_CHECKING:
    from ...pbx.call.facts import CallControllers, CallDocumentControllerGrant
    from ...pbx.call.leg_driver import CapturedParticipantResources
    from ...pbx.call.control import CallControl


class ControlledOfferPayload(Protocol):
    """Identity already authenticated by the document offer adapter."""

    endpoint_id: str
    media_client_id: str

    @property
    def candidate_id(self) -> str:
        """Stable identity of this exact candidate in the active Dial."""
        ...


ControlledPayload = TypeVar("ControlledPayload", bound=ControlledOfferPayload)


@dataclass(frozen=True, slots=True)
class _OfferPermissions:
    """Only this offer's installed controller may be removed during withdrawal."""

    before: CallControllers
    installed: CallControllers

    def restore(self, session: CallSession, endpoint_id: str) -> None:
        if session.controllers is self.installed:
            session.set_controllers(self.before)
            return
        if not self.installed.scoped:
            return
        users = dict(session.controllers.endpoint_user_ids)
        installed_user = self.installed.endpoint_user_ids.get(endpoint_id)
        previous_user = self.before.endpoint_user_ids.get(endpoint_id)
        if installed_user == previous_user or users.get(endpoint_id) != installed_user:
            return
        if previous_user is None:
            users.pop(endpoint_id, None)
        else:
            users[endpoint_id] = previous_user
        session.set_controllers(replace(session.controllers, endpoint_users=tuple(sorted(users.items()))))


@dataclass(frozen=True, slots=True)
class _OfferParticipation:
    """Facts captured at publication, rechecked after the technical candidate closes."""

    leg: CallLeg
    resources: CapturedParticipantResources
    document_id: str
    grant: CallDocumentControllerGrant | None
    control: CallControl
    claim: EndpointClaimReceipt

    def may_withdraw(self, preparation: PickupOfferPreparation, payload: ControlledOfferPayload,
                     current_claim: EndpointClaimReceipt | None) -> bool:
        session, dial, token = preparation.session, preparation.dial, preparation.token
        if (preparation.registry.get_session(token.call_id, generation=token.generation) is not session
                or session.artifacts.dial_attempt is not dial or not session.live
                or session.legs.get(self.leg.leg_id) is not self.leg):
            return False
        winner = dial.adoption.result() if dial.adoption.done() and not dial.adoption.cancelled() else None
        retired_by_winner = (winner is not None and winner.current and winner.payload is not payload
                             and winner.leg is not self.leg and current_claim is None)
        return (self.resources.current and self.leg.media_client_id == self.document_id
                and session.controllers.document_grant_for(self.leg.leg_id) is self.grant
                and (current_claim is None or current_claim is self.claim)
                and (session.control is self.control or retired_by_winner))


async def admit_controlled_pickup_offer(
    preparation: PickupOfferPreparation,
    offer: PreparedPickupOffer[ControlledPayload],
    offered: BrowserOffer,
    inventory: list[ControlledPayload],
    *,
    projected_leg_id: str,
    create_participant: Callable[[str], CallLeg],
    bind_controller: Callable[[], None],
    retire_participant: Callable[[CallLeg, TerminalReason], None],
) -> PreparedPickupOffer[ControlledPayload]:
    """Publish and withdraw only the participant and permission this offer adds."""
    session, registry, dial = (
        preparation.session,
        preparation.registry,
        preparation.dial,
    )
    offers = dial.offers
    if not isinstance(offers, DocumentOffers):
        raise PickupError("The Dial has no installed document offers")
    payload = offer.payload
    endpoint_id = payload.endpoint_id
    previous_controllers = session.controllers
    previous_members = session.participants.ring_endpoint_ids
    previous_claim = session.endpoint_claims.get(endpoint_id)
    route = session.artifacts.pending_route
    route_members = (
        route.ring_group_endpoint_ids if route is not None else ()
    )
    try:
        preparation.require_current()
        if projected_leg_id in session.legs:
            projected_leg_id = f"{payload.candidate_id}:pickup:{session.revision}"
        if projected_leg_id in session.legs:
            raise PickupError("The pickup participation identity is already in use")
        with SessionHandoff(registry, session):
            if not registry.claim_endpoint(
                session.call_id, endpoint_id, role="group_candidate"
            ):
                raise PickupError("The pickup account is no longer available")
            inventory.append(payload)
            if route is not None and endpoint_id not in route_members:
                route.ring_group_endpoint_ids = (*route_members, endpoint_id)
            if endpoint_id not in previous_members:
                session.update_participants(
                    ring_endpoint_ids=(*previous_members, endpoint_id)
                )
            projected = create_participant(projected_leg_id)
            offered.participant = projected
            offered.controller_grant = session.controllers.document_grant_for(
                projected_leg_id
            )
            previous_grant = offered.controller_grant
            previous_document = projected.media_client_id
            previous_resources = pickup_driver_for(projected).capture_resources()
            installed_claim = registry.endpoint_claim_receipt(
                session.call_id, endpoint_id
            )
            if installed_claim is None:
                raise PickupError("The pickup account has no current admission")
            preparation.admission.capture_endpoint_claim(installed_claim)
            dial.retain_claim(installed_claim)
            installed_control = session.control
            bind_controller()
            permissions = _OfferPermissions(previous_controllers, session.controllers)
            publication = _OfferParticipation(projected, previous_resources, previous_document,
                previous_grant, installed_control, installed_claim)
            choice = preparation.admission.browser_choice
            if choice is None or not offers.respond(choice):
                raise PickupError("The pickup document offer was not admitted")
    except BaseException:
        if offers.pending.get(
            payload.candidate_id
        ) is offered and not dial.owns_adoption(payload):
            offers.pending.pop(payload.candidate_id)
        if payload in inventory:
            inventory.remove(payload)
        if route is not None and session.artifacts.pending_route is route:
            route.ring_group_endpoint_ids = route_members
        await offer.candidate.close(LegCloseMode.CLOSE)
        raise

    async def close(mode: LegCloseMode) -> None:
        await offer.candidate.close(mode)
        if (
            dial.owns_adoption(payload)
            or offers.pending.get(payload.candidate_id) is not offered
        ):
            return
        offers.pending.pop(payload.candidate_id)
        if payload in inventory:
            inventory.remove(payload)
        current_claim = registry.endpoint_claim_receipt(session.call_id, endpoint_id)
        if not publication.may_withdraw(preparation, payload, current_claim):
            return
        with SessionHandoff(registry, session):
            permissions.restore(session, endpoint_id)
            if (
                endpoint_id not in previous_members
                and endpoint_id in session.participants.ring_endpoint_ids
            ):
                session.update_participants(
                    ring_endpoint_ids=tuple(
                        identity
                        for identity in session.participants.ring_endpoint_ids
                        if identity != endpoint_id
                    )
                )
            if (
                session.artifacts.pending_route is route
                and route is not None
                and endpoint_id not in route_members
            ):
                route.ring_group_endpoint_ids = tuple(
                    identity
                    for identity in route.ring_group_endpoint_ids
                    if identity != endpoint_id
                )
            if (
                previous_claim is None
                and current_claim is installed_claim
                and session.endpoint_claims.get(endpoint_id) == "group_candidate"
            ):
                registry.release_endpoint_claim(
                    session.call_id,
                    endpoint_id,
                    retain_participant=True,
                    receipt=installed_claim,
                )
                session.record_activity(
                    CallActivityKind.PARTICIPANT_RELEASED,
                    endpoint_id=endpoint_id,
                    cause=TerminalReason.CANCELLED,
                )
            registry.restore_leg_state(
                session.call_id, projected, None, generation=session.generation
            )
            retire_participant(projected, TerminalReason.CANCELLED)

    return PreparedPickupOffer(replace(offer.candidate, close=close), payload)
