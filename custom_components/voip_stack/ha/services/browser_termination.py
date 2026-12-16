# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant browser-phone termination orchestration."""

from __future__ import annotations

from ...drivers.ws.participants import live_browser_sessions

from ...drivers.sip import calls as sip_calls


from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from ...pbx.call.call_scope import pending_routes
from ..runtime.entry import call_runtime_artifacts as call_registry
from ..sip.endpoint_termination import EndpointTerminationHandler
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from ...drivers.sip.termination import SipTerminalResponse
from ..sip.signaling import prepare_sip_termination
from ...pbx.call.causes import TerminalReason
from ...pbx.call.phases import LegPhase
from ..automation.route_decisions import set_pending_route_decision
from .browser_commands import BrowserCallCommand


async def async_terminate_sip_bridge_session(
    hass: HomeAssistant,
    call_id: str,
    *,
    endpoint_id: str = "",
    session_device_id: str = "",
    terminal_reason: TerminalReason = TerminalReason.LOCAL_HANGUP,
    terminal_detail: str = "",
    expected_generation: int | None = None,
) -> tuple[bool, str, str, bool, bool]:
    """Terminate one B2BUA bridge through the authoritative session owner."""

    del endpoint_id, session_device_id
    registry = call_registry(hass)
    owner = registry.get_session(registry.resolve_session_id(call_id))
    if owner is not None and call_id != owner.call_id and call_id not in owner.legs:
        return False, "", "", False, False
    source_call_id, dest_call_id = registry.bridge_for(call_id)
    if not source_call_id:
        return False, "", "", False, False
    if expected_generation is not None and registry.get_session(
        source_call_id,
        generation=expected_generation,
    ) is None:
        return False, "", "", False, False
    client_present = bool(dest_call_id and sip_calls.sip_client_for(registry, dest_call_id))
    terminated = await EndpointTerminationHandler(hass).terminate(
        source_call_id,
        TerminationIntent(terminal_reason, initiator=TerminationInitiator.LOCAL_USER, detail=terminal_detail),
    )
    return True, source_call_id, dest_call_id, client_present, terminated


async def async_hangup_browser_call(
    hass: HomeAssistant,
    command: BrowserCallCommand,
) -> None:
    """Hang up exactly one browser phone's call and release its resources."""

    endpoint_id = command.endpoint_id
    call_id = command.call_id
    registry = command.registry
    if not call_id:
        sessions = live_browser_sessions(registry, endpoint_id)
        if len(sessions) > 1:
            raise ServiceValidationError("Choose one current call for this phone")
        call_id = sessions[0].call_id if sessions else ""
    if not call_id:
        return

    session = registry.control_session(call_id)
    terminal = TerminationIntent(TerminalReason.LOCAL_HANGUP,
        initiator=TerminationInitiator.LOCAL_USER, actor_endpoint_id=endpoint_id)
    drivers = tuple(leg.driver for leg in session.legs.values()
        if leg.endpoint_id == endpoint_id and leg.driver is not None
        and leg.driver.current()) if session is not None else ()
    dial = session.artifacts.dial_attempt if session is not None else None
    preparing = bool(dial is not None and dial.acceptance_limit == 1 and dial.routing_current and any(
        offer.choice is not None and offer.choice.action == "answer_ha"
        and (participant := offer.current_participant(session)) is not None
        and participant.phase is LegPhase.INVITING and participant.driver in drivers
        for offer in dial.offers.pending.values()))
    if drivers and (session.participants.source_endpoint_id == endpoint_id
            or any(driver.answered for driver in drivers) or preparing):
        # A committed participant outlives the routing mailbox. Answer may
        # return while the old Dial is still draining its losing offers. An
        # admitted Answer also owns its exact document preparation; a later
        # READY cannot commit it after this terminal barrier. Shared fanout
        # sessions retain their own participant-scoped termination policy.
        await EndpointTerminationHandler(hass).terminate(call_id, terminal)
        return

    routes = pending_routes(registry)
    if call_id and call_id in routes:
        dial = session.artifacts.dial_attempt if session is not None else None
        if dial is not None and not dial.accepting:
            # A losing candidate cannot turn a late local cancel into a
            # hangup of another participant's already accepted connection.
            return
        future = routes[call_id].future
        if future is not None and future.done():
            routes[call_id].withdraw()
        else:
            set_pending_route_decision(
                hass,
                {
                    "call_id": call_id,
                    "action": "cancel",
                    "reason": "Request Terminated",
                    "decline_reason": TerminalReason.LOCAL_HANGUP.value,
                    "endpoint_id": endpoint_id,
                },
                termination_intent=terminal,
            )
            return

    pending = dict(registry.artifact_items("pending_invite"))
    pending_ids = [call_id] if call_id in pending else []
    terminated_ids: set[str] = set()
    terminator = EndpointTerminationHandler(hass)
    for pending_call_id in pending_ids:
        invite = pending.get(pending_call_id)
        if invite is None:
            continue
        session = registry.get_session(registry.resolve_session_id(pending_call_id))
        if session is None or not session.live:
            continue
        prepared = prepare_sip_termination(hass, session, terminal,
            response=SipTerminalResponse(487, "Request Terminated"))
        await terminator.terminate(pending_call_id, terminal, preparation=prepared)
        terminated_ids.add(pending_call_id)

    if call_id and call_id not in terminated_ids:
        await terminator.terminate(call_id, terminal)
