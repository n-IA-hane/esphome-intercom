"""Home Assistant browser-phone termination orchestration."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .call_scope import live_browser_sessions, pending_routes, take_pending_route
from .endpoint_lifecycle import call_registry
from .endpoint_termination import EndpointTerminationHandler
from .endpoint_session import TerminationInitiator, TerminationIntent
from .fsm import TerminalReason
from .route_decisions import set_pending_route_decision
from .softphone_commands import BrowserCallCommand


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
    client_present = bool(dest_call_id and registry.sip_client_for(dest_call_id))
    terminated = await EndpointTerminationHandler(hass).terminate(
        source_call_id,
        TerminationIntent.bye(terminal_reason, detail=terminal_detail),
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

    from .local_softphone_bridge import LocalBridgeError
    from .local_softphone_runtime import local_softphone_bridge

    local_bridge = local_softphone_bridge(hass)
    if local_bridge is not None and local_bridge.get_call(call_id) is not None:
        try:
            local_bridge.hangup(call_id, endpoint_id)
        except LocalBridgeError as err:
            raise ServiceValidationError(str(err)) from err
        return

    routes = pending_routes(hass)
    if call_id and call_id in routes:
        session = registry.get_session(call_id)
        if (session is not None
                and session.metadata.get("source_endpoint_id") == endpoint_id
                and session.endpoint_claims.get(endpoint_id) == "source"):
            await EndpointTerminationHandler(hass).terminate(
                call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP,
                                  initiator=TerminationInitiator.LOCAL_USER),
            )
            return
        future = routes[call_id].get("future")
        if future is not None and future.done():
            take_pending_route(hass, call_id)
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
        preanswered_item = registry.resource_for(pending_call_id, "preanswered")
        await terminator.terminate(
            pending_call_id,
            (
                TerminationIntent.bye(TerminalReason.LOCAL_HANGUP)
                if preanswered_item is not None
                else TerminationIntent.final_response(
                    TerminalReason.LOCAL_HANGUP,
                    487,
                    TerminationInitiator.LOCAL_USER,
                )
            ),
        )
        terminated_ids.add(pending_call_id)

    if call_id and call_id not in terminated_ids:
        await terminator.terminate(
            call_id,
            TerminationIntent(
                TerminalReason.LOCAL_HANGUP,
                initiator=TerminationInitiator.LOCAL_USER,
            ),
        )
