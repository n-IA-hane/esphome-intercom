"""Directed pickup joins an identified phone to an existing ringing call."""

import asyncio
from dataclasses import dataclass

from homeassistant.exceptions import ServiceValidationError

from .call_activity import CallActivityKind
from .endpoint_session import CallToken, CleanupStage
from .call_scope import has_ringing_destination
from .call_state import CallPrecondition
from .runtime_data import require_runtime_data
from .sip_listener import SipInviteResult
from .service_endpoints import resolve_service_phone
from .routing_selection import DestinationSelection


@dataclass(slots=True)
class PickupClaim:
    endpoint_id: str
    claimed: bool = False
    token: CallToken | None = None
    browser_endpoint_id: str = ""
    reservation: object | None = None
    selection: DestinationSelection | None = None

    def install(self, registry, session, *, close, stage=CleanupStage.OBSERVER):
        """The sole pickup claim admission, shared by service and SIP offers."""
        if (self.token is None or not session.owns(self.token)
                or registry.resource_for(session.call_id, "pickup") is not None
                or self.reservation is not None and not self.reservation.current):
            raise ServiceValidationError("This call is already being picked up or has changed")
        if not registry.own_resource(session.call_id, f"pickup:{session.call_id}", self,
                close, stage=stage, generation=self.token.generation):
            raise ServiceValidationError("The pickup conversation has ended")

    def require_current(self, registry, session):
        if (self.token is None or not session.owns(self.token)
                or registry.resource_for(session.call_id, "pickup") is not self):
            raise ServiceValidationError("The pickup conversation changed")

    def complete(self, registry, session):
        self.require_current(registry, session)
        self.claimed = True
        if self.reservation is not None and self.reservation.current:
            self.reservation.commit()

    def release(self, registry, session):
        if session.live and self.token is not None:
            registry.release_resource(session.call_id, f"pickup:{session.call_id}",
                value=self, generation=self.token.generation)

    def authorizes_browser_answer(self, session, endpoint_id):
        """One session-owned pickup authorizes only its selected phone."""
        return (session is not None and self.token is not None and session.owns(self.token)
                and bool(self.browser_endpoint_id)
                and self.browser_endpoint_id == endpoint_id)



def pickup_selection(session, *, target_endpoint=None, reservation=None):
    """Retain the replaced destination's admission, without changing origin."""
    if reservation is not None:
        application = session.control.application
        if application is None or getattr(application, "parked", None) is not reservation.parked:
            raise ServiceValidationError("The parking application changed before pickup")
        return application.pickup_selection
    if target_endpoint is None:
        return None
    selections = {leg.selection for leg in session.legs.values()
        if leg.endpoint_id == target_endpoint.endpoint_id and leg.selection is not None
        and leg.state in {"calling", "connecting", "ringing", "remote_ringing"}}
    if len(selections) > 1:
        raise ServiceValidationError("The ringing destination has ambiguous routing authority")
    return next(iter(selections), None)


def ringing_target(hass, target, *, call_id="", generation=None, leg_id=""):
    """Resolve one eligible call, never the phone's latest selected call."""
    runtime = require_runtime_data(hass)
    endpoint = resolve_service_phone(runtime.endpoints, target, allow_internal=True, hass=hass)
    candidates = []
    if endpoint is not None:
        for session in tuple(runtime.sip.sessions.values()):
            if call_id and session.call_id != runtime.sip.resolve_session_id(call_id):
                continue
            if generation is not None and session.generation != generation:
                continue
            if (not session.live
                    or endpoint.endpoint_id == session.metadata.get("source_endpoint_id")
                    or (endpoint.endpoint_id not in session.endpoint_claims
                        and not any(item.endpoint_id == endpoint.endpoint_id
                                    and item.state in {"ringing", "remote_ringing"} for item in session.legs.values()))
                    or not has_ringing_destination(session, endpoint.endpoint_id)):
                continue
            legs = [item for item in session.legs.values() if item.endpoint_id == endpoint.endpoint_id]
            if leg_id and not any(item.leg_id == leg_id and item.state in {"ringing", "remote_ringing"} for item in legs):
                continue
            if legs and not any(item.state in {"ringing", "remote_ringing"} for item in legs):
                continue
            candidates.append(session)
    if len(candidates) != 1:
        raise ServiceValidationError("Choose one ringing call for pickup" if candidates
                                     else "This phone has no ringing call available for pickup")
    return runtime, endpoint, candidates[0]


async def pickup_browser(call, endpoint, target):
    """Translate the browser dial address into the ordinary pickup operation."""
    _runtime, target_endpoint, session = ringing_target(call.hass, target,
        call_id=str(call.data.get("call_id") or ""), generation=call.data.get("expected_generation"),
        leg_id=str(call.data.get("leg_id") or ""))
    return await pickup_phone(call, endpoint, session, target_endpoint=target_endpoint)


async def pickup_phone(call, endpoint, session, *, target_endpoint=None):
    """Translate the selected phone into the common pickup operation."""
    from .pickup_destination import pickup_destination
    return await run_pickup(call, pickup_destination(call, endpoint), session,
        target_endpoint=target_endpoint)


async def run_pickup(call, destination, session, *, reservation=None, target_endpoint=None):
    """One route/receipt/claim transaction for both ringing and parked calls."""
    from .forward_plan import await_forward_result
    from .session_cleanup import async_wait_for_cleanup

    runtime = require_runtime_data(call.hass)
    endpoint = destination.endpoint
    destination.ensure_available()
    if endpoint.endpoint_id in session.endpoint_claims:
        raise ServiceValidationError("Choose an idle phone to pick up another phone")
    gate = runtime.sip.resource_for(session.call_id, "fork_answer")
    if gate is None and runtime.sip.forward_call is None:
        raise ServiceValidationError("Call forwarding is unavailable")
    claim = PickupClaim(endpoint.endpoint_id, token=session.token, reservation=reservation,
        selection=pickup_selection(session, target_endpoint=target_endpoint, reservation=reservation))
    destination.authorize_claim(claim)
    claim.install(runtime.sip, session, close=lambda _reason: None)
    try:
        if gate is not None:
            await destination.pickup_fork(session, selection=claim.selection)
            claim.complete(runtime.sip, session)
            return session
        task = await runtime.sip.forward_call(call_id=session.call_id,
            destination=endpoint.username, on_failure="resume",
            ringing_timeout=call.data.get("answer_timeout"),
            precondition=CallPrecondition.capture(session),
            selection=claim.selection.redirected(endpoint.username) if claim.selection is not None else None,
            **destination.route_arguments())
        try:
            outcome = await await_forward_result(task) if task is not None else None
        except BaseException:
            if task is not None:
                if not task.done():
                    task.cancel()
                await async_wait_for_cleanup(asyncio.gather(task, return_exceptions=True))
            raise
        outcome = await destination.accept_forward(session, claim, outcome)
        claim.require_current(runtime.sip, session)
        if (outcome is None or not outcome.committed_for(session)
                or session.metadata.get("dest_endpoint_id") != endpoint.endpoint_id):
            raise ServiceValidationError("The selected phone did not answer the pickup")
        claim.complete(runtime.sip, session)
        session.record_activity(CallActivityKind.PICKED_UP)
        return session
    finally:
        claim.release(runtime.sip, session)


async def prepare_sip_pickup(hass, incoming, target, local_ip, *, call_id="", generation=None, leg_id=""):
    """Translate an identified ringing destination into the shared pickup."""
    if not incoming.identified_source_endpoint_id:
        return SipInviteResult(403, "Forbidden")
    try:
        _runtime, endpoint, session = ringing_target(hass, target,
            call_id=call_id, generation=generation, leg_id=leg_id)
    except ServiceValidationError:
        return SipInviteResult(480, "Temporarily Unavailable")
    return await session.control.prepare_incoming_pickup(hass, incoming, local_ip,
        target_endpoint=endpoint)


async def async_pickup_call(call):
    """Recover a selected call through the same routing and answer primitives."""
    from .parking import get_parking_lot, pickup_phone_call

    runtime = require_runtime_data(call.hass)
    from .phone_control import PhoneOperation
    phone = await runtime.phones.resolve_source(call,
        PhoneOperation.ORIGINATE if call.data.get("media_client_id") else None)
    endpoint = runtime.endpoints.require(phone.endpoint_id)
    slot = str(call.data.get("slot") or "")
    target = str(call.data.get("target_device_id") or "")
    if bool(slot) == bool(target):
        raise ServiceValidationError("Choose a ringing phone or a parking slot")
    if slot:
        parked = get_parking_lot(call.hass).calls.get(slot)
        if parked is None:
            raise ServiceValidationError("No call is parked in that slot")
        session = parked.session
        if call.data.get("call_id") and call.data["call_id"] != session.call_id:
            raise ServiceValidationError("The parked call changed before pickup")
        if (
            call.data.get("expected_generation", session.generation)
            != session.generation
        ):
            raise ServiceValidationError(
                "The parked call generation changed before pickup"
            )
        await pickup_phone_call(call, endpoint, slot)
    else:
        _runtime, _target, session = ringing_target(
            call.hass,
            target,
            call_id=str(call.data.get("call_id") or ""),
            generation=call.data.get("expected_generation"),
            leg_id=str(call.data.get("leg_id") or ""),
        )
        session = await pickup_phone(call, endpoint, session, target_endpoint=_target)
    return {
        "schema_version": 1,
        "call_id": session.call_id,
        "generation": session.generation,
        "endpoint_id": endpoint.endpoint_id,
        "state": session.state,
    }


async def _pickup_group_phone(call, endpoint, session):
    """Admit one participant through the existing fork operation."""
    from .pickup_destination import pickup_destination
    return await pickup_destination(call, endpoint).pickup_fork(session)
