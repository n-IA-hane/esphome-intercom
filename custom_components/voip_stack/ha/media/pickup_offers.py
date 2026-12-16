# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare SIP/document candidates for the common pickup admission owner."""

from __future__ import annotations

from ...pbx.call.phases import LegKind
from ...drivers.ws.participants import retire_document_offer

from collections.abc import Callable

from homeassistant.core import HomeAssistant

from ...pbx.call.registry import CallRegistryOperations

from custom_components.voip_stack.pbx.dial.dial_fork import DialCandidate, DialOutcome, LegCloseMode
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.drivers.sip.outbound_attempts import OutboundLeg
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import CallLeg
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError
from custom_components.voip_stack.drivers.ws.pickup import admit_controlled_pickup_offer
from custom_components.voip_stack.pbx.dial.pickup_offers import (
    PickupOfferPreparation,
    PreparedPickupOffer,
    admit_pickup_offer,
)
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime


async def prepare_sip_pickup_offer(
    preparation: PickupOfferPreparation,
    *,
    hass: HomeAssistant,
    endpoint: PhoneEndpoint,
    runtime: VoipStackRuntime,
) -> PreparedPickupOffer[OutboundLeg]:
    """Prepare an outgoing SIP offer; common pickup owns its exact claim."""
    from custom_components.voip_stack.ha.directory.directory_runtime import roster_from_peers
    from custom_components.voip_stack.drivers.sip.outbound_dial import async_dial_outbound_leg
    from custom_components.voip_stack.ha.directory.peer_snapshot import async_build_peer_snapshot
    from custom_components.voip_stack.ha.directory.entries import registered_roster_entries
    from custom_components.voip_stack.drivers.sip.dial_participant import group_leg_closer

    session, registry, owner = (
        preparation.session,
        preparation.registry,
        preparation.dial,
    )
    dialer = runtime.services.get("endpoint_dialer")
    peers = await async_build_peer_snapshot(hass)
    entries = roster_from_peers(hass, peers, registered_roster_entries(hass))
    preparation.require_current()
    if dialer is None:
        raise PickupError("The pickup destination is unavailable")
    attempt = dialer.prepare_outbound_leg(
        member=endpoint.username,
        peers=peers,
        roster_entries=entries,
        local_name=session.caller,
        invite=owner.invite,
        source_capabilities=owner.source_capabilities,
        source_call_id=session.call_id,
        endpoint_id_override=endpoint.endpoint_id,
    )
    if attempt is None:
        raise PickupError("The pickup phone has no reachable SIP destination")
    attempt.pickup = True
    attempt.candidate_id = f"pickup:sip:{attempt.client.dialog_ids.call_id}"
    attempt.selection = (
        preparation.selection.redirected(endpoint.username)
        if preparation.selection is not None
        else None
    )
    close_leg = group_leg_closer(registry, session)

    async def dial() -> DialOutcome:
        def observed(state: str) -> None:
            if owner.on_leg_state is not None:
                owner.on_leg_state(attempt, state)

        return await async_dial_outbound_leg(attempt, on_state=observed)

    async def close(mode: LegCloseMode) -> None:
        await close_leg(attempt, mode)

    candidate = DialCandidate(
        attempt.candidate_id, dial, close, endpoint_id=endpoint.endpoint_id
    )
    return await admit_pickup_offer(
        preparation, PreparedPickupOffer(candidate, attempt), owner.attempts
    )


async def prepare_browser_pickup_offer(
    preparation: PickupOfferPreparation,
    *,
    bind_controller: Callable[[CallRegistryOperations, str], None],
    endpoint: PhoneEndpoint,
    runtime: VoipStackRuntime,
) -> PreparedPickupOffer[BrowserLeg]:
    """Bind a live document and its driver callbacks to common pickup rollback."""
    preparation.require_current()
    session, registry, owner = (
        preparation.session,
        preparation.registry,
        preparation.dial,
    )
    choice = preparation.admission.browser_choice
    if choice is None:
        raise PickupError("The pickup document has no admitted permission")
    document = next(
        (
            row
            for row in runtime.browser_documents.documents_for(endpoint.endpoint_id)
            if row.document_id == choice.media_client_id
            and row.user_id == preparation.admission.browser_user_id
        ),
        None,
    )
    if document is None:
        raise PickupError("The pickup document is no longer connected")
    selected_by = (
        preparation.selection.redirected(endpoint.username)
        if preparation.selection is not None
        else None
    )
    payload = BrowserLeg(
        endpoint.name,
        endpoint.endpoint_id,
        endpoint.name,
        endpoint.device_id,
        pickup=True,
        selection=selected_by,
        media_client_id=document.document_id,
        presence_token=document.token,
        presence_record=document,
    )
    if payload.candidate_id in owner.offers.pending:
        raise PickupError("The pickup document already has an offer on this Dial")
    candidate = owner.offers.candidate(payload)
    offered = owner.offers.pending[payload.candidate_id]

    def create_participant(leg_id: str) -> CallLeg:
        registry.observe_leg(
            session.call_id,
            leg_id,
            kind=LegKind.BROWSER, role='browser_phone',
            projects_account=(leg_id == f"browser:{endpoint.endpoint_id}"),
            endpoint_id=endpoint.endpoint_id,
            state="ringing",
            generation=session.generation,
            selection=selected_by,
        )
        leg = session.legs[leg_id]
        leg.media_client_id = document.document_id
        return leg

    def retire_participant(leg: CallLeg, cause: TerminalReason) -> None:
        retire_document_offer(registry, session, leg, cause.value)

    return await admit_controlled_pickup_offer(
        preparation,
        PreparedPickupOffer(candidate, payload),
        offered,
        owner.offers.legs,
        projected_leg_id=f"browser:{endpoint.endpoint_id}",
        create_participant=create_participant,
        bind_controller=lambda: bind_controller(registry, session.call_id),
        retire_participant=retire_participant,
    )
