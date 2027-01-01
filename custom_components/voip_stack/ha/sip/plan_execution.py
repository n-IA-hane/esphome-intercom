# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""SIP ingress adapter for the transport-independent Plan.

Source admission and SIP responses belong here. Registered applications receive
an existing session and return an application-start outcome only.
"""

from __future__ import annotations

from ...drivers.sip.admission import (
    refuse_invite,
)

from collections.abc import Awaitable, Callable
from dataclasses import replace
from functools import wraps
from typing import TYPE_CHECKING, ParamSpec, Protocol

from ...drivers.sip import calls as sip_calls
from ...drivers.sip.admission import application_sip_result


from ..runtime.entry import active_plan
from ...pbx.call.phases import LegKind
from ...pbx.call.termination import TerminationIntent, TerminationPreparation
from ...pbx.call.causes import TerminalReason
from ...pbx.plan.plan import ApplicationRequest, ApplicationResult, IMMEDIATE_APPLICATIONS, StepKind
from ...pbx.plan.errors import PlanAdmissionError
from ...pbx.call.origin import CallOrigin, CallPermissions
from ...pbx.plan.routing import ParkingMode
from ...pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.pbx.dial.preliminary_pickup import (
    PreliminaryPickupMedia,
    prepare_preliminary_pickup,
)
from custom_components.voip_stack.pbx.dial.pickup_admission import PickupError
from ...drivers.sip.sip_listener import SipInviteResult
from .source_admission import claim_sip_source

if TYPE_CHECKING:
    from ...pbx.call.leg_driver import LegDriver
    from ...pbx.park import ParkingLot
    from homeassistant.core import HomeAssistant
    from ...pbx.plan.plan import Plan
    from ...pbx.account.phone_endpoint import PhoneEndpoint
    from ...pbx.plan.plan import ResolvedExecution
    from ...pbx.call.session import CallSession
    from ...pbx.runtime.registry import CallRegistry
    from ...pbx.plan.routing import RouteDecision
    from ...drivers.sip.sip_listener import SipInvite
    from ...drivers.sip.sip_participation_driver import SipLegDriver

Parameters = ParamSpec("Parameters")


def _translate_plan_admission(
    handler: Callable[Parameters, Awaitable[SipInviteResult]],
) -> Callable[Parameters, Awaitable[SipInviteResult]]:
    @wraps(handler)
    async def translated(*args: Parameters.args, **kwargs: Parameters.kwargs) -> SipInviteResult:
        try:
            return await handler(*args, **kwargs)
        except PlanAdmissionError as error:
            return application_sip_result(ApplicationResult.refused(
                error.cause, error.code or error.detail))
    return translated


class InboundPlanHost(Protocol):
    """Only the native runtime, local address and installed Plan enter execution."""
    @property
    def hass(self) -> HomeAssistant: ...
    @property
    def local_ip(self) -> str: ...
    @property
    def plan(self) -> Plan | None: ...
    def parking_lot(self) -> ParkingLot: ...
    def application_source(self, session: CallSession, invite: SipInvite) -> LegDriver: ...


@_translate_plan_admission
async def execute_sip_route(
    runtime: InboundPlanHost,
    invite: SipInvite,
    decision: RouteDecision,
    registry: CallRegistry,
    source_endpoint: PhoneEndpoint | None,
) -> SipInviteResult:
    """Admit an actual incoming leg and execute the same Step as other ingress."""
    preliminary = registry.get_session(invite.call_id)
    source_id = str(getattr(source_endpoint, "endpoint_id", "") or "")
    trunk = bool(invite.received_via_trunk or invite.trunk_id)
    origin = (preliminary.routing_origin if preliminary is not None
        and preliminary.routing_origin.origin else CallOrigin(
            "trunk" if trunk else "extension", "trunk" if trunk else "extension", invite.trunk_id))
    # Only the registrar's admitted principal may identify the original local
    # caller. A trunk's presented From user can equal an internal extension.
    principal = getattr(invite, "authenticated_username", "")
    if (not trunk and origin.ingress == "extension" and not origin.original_caller_account_username
            and source_endpoint is not None and principal and source_endpoint.username.casefold() == principal.casefold()):
        origin = replace(origin, original_caller_account_username=source_endpoint.username)
    previous_permissions = preliminary.routing_permissions if preliminary is not None else CallPermissions()
    permissions = CallPermissions((*previous_permissions.endpoint_ids, source_id),
        previous_permissions.registration_only_caller or (
            invite.authenticated_username if source_endpoint is None and not trunk else ""))
    plan = runtime.plan if runtime.plan is not None else active_plan(runtime.hass)
    selection = decision.selection or DestinationSelection(decision.target or invite.routing_target)
    execution = plan.resolve(origin, permissions, selection, selection.destination, decision=decision)
    if execution.step.kind is StepKind.PICKUP:
        async def pickup(_execution: ResolvedExecution, request: ApplicationRequest) -> SipInviteResult:
            return await execute_sip_pickup(runtime, invite, request.decision, registry)
        return await plan.execute(execution, ApplicationRequest(preliminary, invite,
            execution.step.decision, source_endpoint_id=source_id, selection=selection), pickup=pickup)
    if busy := await claim_sip_source(hass=runtime.hass, registry=registry, invite=invite,
            source_endpoint=source_endpoint, state="ringing", route_kind=decision.action.value):
        return busy
    preanswered = registry.resource_for(invite.call_id, "preanswered")
    answered = bool(preanswered and preanswered.get("final_response_sent"))
    session = registry.upsert(invite.call_id,
        state="in_call" if answered else "ringing", owner="router",
        caller=invite.caller, callee=decision.entry.display_name if decision.entry
            else DestinationSelection.shown_target(selection, decision.target),
        route_kind=decision.action.value,
        source_endpoint_id=source_id)
    session.set_routing(origin=origin, permissions=permissions)
    session.configure_policy(outbound_trunk_id=decision.trunk_id or invite.outbound_trunk_id)
    registry.set_pending_invite(invite.call_id, invite)
    sip_calls.remember_invite_identity(registry, invite.call_id, invite)
    registry.observe_leg(session.call_id, invite.call_id, kind=LegKind.TRUNK if trunk else LegKind.SIP,
        role="trunk" if trunk else "caller",
        endpoint_id=source_id, sip_call_id=invite.call_id,
        state="in_call" if answered else "ringing",
        generation=session.generation)
    driver = runtime.application_source(session, invite)
    driver.leg.trunk_id = invite.trunk_id
    result = await plan.execute(execution, ApplicationRequest(session, invite,
        execution.step.decision, source_driver=driver, source_endpoint_id=source_id,
        already_answered=answered, selection=selection))
    return application_sip_result(result, ringing=execution.step.application not in IMMEDIATE_APPLICATIONS)


def _offerless_picker_driver(
    preliminary: CallSession, invite: SipInvite,
) -> SipLegDriver | None:
    """Recognize only the exact UAS owner of an already published late offer."""
    ports = preliminary.artifacts.delayed_offer_ports
    if ports is None or ports.released or not invite.initial_response_sent:
        return None
    leg = preliminary.legs.get(invite.call_id)
    if (leg is None or leg.kind is not LegKind.SIP
            or leg.sip_call_id != invite.call_id
            or leg.endpoint_id != invite.identified_source_endpoint_id
            or leg.media is not None
            or leg.driver is None or leg.driver.session is not preliminary
            or not leg.driver.current()
            or ports.audio_socket(ports.ports[0]) is None):
        return None
    from ...drivers.sip.sip_participation_driver import SipLegDriver

    return leg.driver if isinstance(leg.driver, SipLegDriver) else None


async def execute_sip_pickup(
    runtime: InboundPlanHost,
    invite: SipInvite,
    decision: RouteDecision,
    registry: CallRegistry,
) -> SipInviteResult:
    """Join a new picker or its exact preadmitted delayed-offer participation."""
    destination = decision.parking
    if destination is None:
        return refuse_invite(TerminalReason.INVALID_INPUT)
    preliminary = registry.get_session(invite.call_id)
    incoming_driver = (
        _offerless_picker_driver(preliminary, invite)
        if preliminary is not None else None
    )
    media = PreliminaryPickupMedia(
        incoming_driver,
        lambda: incoming_driver.prepare_delayed_offer_media(invite),
    ) if incoming_driver is not None else None

    def prepare_retirement(
        session: CallSession, intent: TerminationIntent,
    ) -> TerminationPreparation:
        from .signaling import prepare_sip_termination

        return prepare_sip_termination(
            runtime.hass, session, intent, source_response_delegated=True
        )

    try:
        await prepare_preliminary_pickup(
            registry, invite.call_id, media=media,
            media_pending=(preliminary is not None
                and preliminary.artifacts.delayed_offer_ports is not None),
            prepare_termination=prepare_retirement,
        )
    except PickupError:
        return refuse_invite(TerminalReason.BUSY)
    if destination.mode is ParkingMode.DIRECTED_PICKUP:
        from custom_components.voip_stack.ha.sip.pickup import prepare_sip_pickup
        return await prepare_sip_pickup(runtime.hass, invite,
            destination.slot, runtime.local_ip,
            incoming_driver=incoming_driver)
    return await prepare_parking_pickup(runtime, invite,
        destination.slot, runtime.local_ip,
        incoming_driver=incoming_driver)


async def prepare_parking_pickup(
    runtime: InboundPlanHost,
    invite: SipInvite,
    slot: str,
    local_ip: str,
    *,
    incoming_driver: SipLegDriver | None = None,
) -> SipInviteResult:
    """Translate SIP admission to the slot reservation and common pickup."""
    from custom_components.voip_stack.ha.sip.pickup import prepare_incoming_pickup
    from ...pbx.park import ParkingError

    if not invite.identified_source_endpoint_id:
        return refuse_invite(TerminalReason.FORBIDDEN)
    try:
        claim = runtime.parking_lot().claim(slot, invite.call_id)
    except ParkingError:
        return refuse_invite(TerminalReason.UNAVAILABLE)
    try:
        return await prepare_incoming_pickup(runtime.hass, claim.parked.session, invite,
            local_ip, reservation=claim, route_kind="parking_pickup",
            incoming_driver=incoming_driver)
    except BaseException:
        claim.rollback()
        raise
