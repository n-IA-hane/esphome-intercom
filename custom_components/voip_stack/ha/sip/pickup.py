# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Translate one SIP pickup transaction to the common PBX operation."""

from __future__ import annotations

from ...drivers.sip.admission import (
    accepted_pickup,
    pickup_rejection,
    refuse_invite,
)
from ...pbx.call.causes import TerminalReason

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.diagnostics.media_route import publish_media_route
from custom_components.voip_stack.pbx.bridge.connection import ConnectionCommitReceipt
from custom_components.voip_stack.pbx.call.observations import CallState
from custom_components.voip_stack.pbx.call.phases import LegKind, LegPhase
from custom_components.voip_stack.pbx.call.session import CallLeg, CallSession
from custom_components.voip_stack.pbx.bridge.pickup_connection import (
    IncomingPickupParticipant,
    PreparedIncomingPickup,
)
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite, SipInviteResult
from custom_components.voip_stack.drivers.sip.sip_participation_driver import SipLegDriver

if TYPE_CHECKING:
    from custom_components.voip_stack.pbx.park import PickupClaim as ParkingSlotClaim


@dataclass(frozen=True, slots=True)
class SipPickupCallbacks:
    """Translate PBX refusal at the existing SIP result callback boundary."""

    prepared: PreparedIncomingPickup
    bind_accepted_contract: Callable[[], None]

    def validate(self) -> None:
        """Preserve the public validation error without changing its cause."""
        try:
            self.prepared.validate()
        except PickupError as error:
            raise ServiceValidationError(str(error)) from error

    async def commit(self) -> None:
        """Apply the accepted wire contract and join the common commit owner."""
        try:
            self.prepared.validate()
            self.bind_accepted_contract()
            await self.prepared.commit()
        except PickupError as error:
            raise ServiceValidationError(str(error)) from error


async def prepare_incoming_pickup(
    hass: HomeAssistant,
    session: CallSession,
    incoming: SipInvite,
    local_ip: str,
    *,
    target_endpoint: PhoneEndpoint | None = None,
    reservation: ParkingSlotClaim | None = None,
    route_kind: str = "pickup",
    incoming_driver: SipLegDriver | None = None,
) -> SipInviteResult:
    """Bind SIP identity/contract callbacks around the prepared PBX pickup."""
    picker = incoming.identified_source_endpoint_id
    if not picker:
        if reservation is not None:
            reservation.rollback()
        return refuse_invite(TerminalReason.FORBIDDEN)
    registry = session.state_runtime
    preliminary = registry.get_session(incoming.call_id)
    if incoming_driver is not None and (
        incoming_driver.leg.sip_call_id != incoming.call_id
        or incoming_driver.endpoint_id != picker
    ):
        if reservation is not None:
            reservation.rollback()
        return refuse_invite(TerminalReason.BUSY)
    leg = (
        incoming_driver.leg
        if incoming_driver is not None
        else CallLeg(
            incoming.call_id,
            LegKind.SIP,
            endpoint_id=picker,
            sip_call_id=incoming.call_id,
            role="candidate",
            phase=LegPhase.NEW,
            trunk_id=incoming.trunk_id,
        )
    )
    if incoming_driver is None:
        leg.observe(CallState.CONNECTING, LegPhase.NEW)
    server = sip_endpoint_manager(hass)

    def bind_contract(*, accepted: bool = False) -> None:
        driver = leg.driver
        if not isinstance(driver, SipLegDriver):
            raise RuntimeError("The incoming SIP participation has no SIP driver")
        contract = (
            replace(incoming, initial_response_sent=True) if accepted else incoming
        )
        driver.bind_incoming_contract(contract)

    async def close(_reason: str) -> None:
        await server.async_send_bye(incoming.call_id)

    def connected(receipt: ConnectionCommitReceipt) -> None:
        publish_media_route(hass, session.call_id, receipt.connection.media_route)

    prepared = None
    slot = None
    try:
        application = session.control.application
        if reservation is not None:
            from custom_components.voip_stack.pbx.park import pickup_reservation

            slot = pickup_reservation(reservation, require_answered=True)
        prepared = PreparedIncomingPickup(
            session,
            IncomingPickupParticipant(
                leg,
                incoming.caller,
                bind_contract,
                close,
                preliminary,
                incoming_driver,
            ),
            target_endpoint_id=target_endpoint.endpoint_id if target_endpoint else "",
            reservation=slot,
            route_kind=route_kind,
            retire_application=(application.retire_for_route if application else None),
            on_connected=connected,
        )
        await prepared.prepare()
        assert prepared.prepared is not None
        answer = prepared.prepared.backend.answer_sdp(local_ip)
    except asyncio.CancelledError:
        if prepared is None and reservation is not None:
            reservation.rollback()
        if not session.live:
            return refuse_invite(TerminalReason.UNAVAILABLE)
        raise
    except (PickupError, ValueError, RuntimeError, OSError) as error:
        if prepared is not None:
            await prepared.rollback()
        elif reservation is not None:
            reservation.rollback()
        return pickup_rejection(error)
    except BaseException:
        if prepared is not None:
            await prepared.rollback()
        elif reservation is not None:
            reservation.rollback()
        raise

    callbacks = SipPickupCallbacks(prepared, lambda: bind_contract(accepted=True))

    source_driver = prepared.source.driver
    if source_driver is None:
        await prepared.rollback()
        return refuse_invite(TerminalReason.UNAVAILABLE)
    return accepted_pickup(
        incoming, answer, prepared, commit=callbacks.commit, validate=callbacks.validate,
        connected_name=session.caller, connected_user=source_driver.media_source().invite.routing_caller,
    )


async def prepare_sip_pickup(
    hass: HomeAssistant,
    incoming: SipInvite,
    target: str,
    local_ip: str,
    *,
    call_id: str = "",
    generation: int | None = None,
    leg_id: str = "",
    incoming_driver: SipLegDriver | None = None,
) -> SipInviteResult:
    """Translate an identified ringing destination into the shared pickup."""
    from ..directory.pickup_target import ringing_target

    if not incoming.identified_source_endpoint_id:
        return refuse_invite(TerminalReason.FORBIDDEN)
    try:
        _runtime, endpoint, session = ringing_target(
            hass, target, call_id=call_id, generation=generation, leg_id=leg_id
        )
    except ServiceValidationError:
        return refuse_invite(TerminalReason.UNAVAILABLE)
    return await prepare_incoming_pickup(
        hass,
        session,
        incoming,
        local_ip,
        target_endpoint=endpoint,
        incoming_driver=incoming_driver,
    )
