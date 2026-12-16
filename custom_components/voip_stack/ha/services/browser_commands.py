# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Shared command boundary for Home Assistant phone call services."""

from __future__ import annotations

from ...drivers.ws.participants import live_browser_sessions

from dataclasses import dataclass
import logging
from typing import Any

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ...pbx.call.call_scope import (
    call_belongs_to_endpoint,
    endpoint_call_ids,
    pending_routes,
    single_pending_route_call_id,
)
from ..runtime.entry import call_runtime_artifacts as call_registry
from ..sip.endpoint_termination import EndpointTerminationHandler
from ...pbx.call.termination import TerminationInitiator
from .terminal_inputs import command_termination
from ...drivers.sip.termination import SipTerminalResponse
from ..sip.signaling import prepare_sip_termination
from .service_endpoints import (
    async_require_phone_service_control,
    browser_endpoint_name,
    service_browser_endpoint,
)
from ...pbx.call.causes import TerminalReason
from ..automation.route_decisions import set_pending_route_decision
from ..runtime.errors import service_error
from ..presentation.browser_phone_data import _browser_phone_store


_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BrowserCallCommand:
    """Resolved browser-phone command and its authoritative call scope."""

    endpoint_id: str
    endpoint: Any
    endpoint_name: str
    device_id: str
    call_id: str
    registry: Any
    already_terminated: bool = False


def bind_service_call_controller(
    registry: Any,
    call_id: str,
    call: ServiceCall,
    *,
    endpoint_id: str = "",
) -> None:
    """Bind the initiating HA context before any call events are published."""

    try:
        registry.bind_controller(
            call_id,
            context=getattr(call, "context", None),
            endpoint_id=endpoint_id,
        )
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err


async def async_resolve_browser_call_command(
    hass: HomeAssistant,
    call: ServiceCall,
    *,
    endpoint_id: str = "",
    endpoint=None,
    allow_terminated: bool = False,
) -> BrowserCallCommand:
    """Resolve, authorize and scope one browser-phone call command."""

    if not endpoint_id:
        endpoint_id, endpoint = service_browser_endpoint(hass, call, strict=True)
    await async_require_phone_service_control(hass, call, endpoint=endpoint)
    registry = call_registry(hass)
    call_id = str(call.data.get("call_id") or "").strip()
    if not call_id:
        sessions = live_browser_sessions(registry, endpoint_id)
        if len(sessions) > 1:
            raise ServiceValidationError("Choose one current call for this phone")
        call_id = sessions[0].call_id if sessions else single_pending_route_call_id(registry, endpoint_id)
    already_terminated = bool(
        call_id and allow_terminated
        and registry.is_terminated_for_endpoint(call_id, endpoint_id)
    )
    if call_id and not already_terminated and not call_belongs_to_endpoint(registry, call_id, endpoint_id):
        if getattr(call, "service", "") == "answer":
            projection = _browser_phone_store(hass, endpoint_id)
            projected_call_id = str(
                projection.get("call_id") or projection.get("last_terminal_call_id") or ""
            ).strip()
            # A forward retires this callee without ending the caller's session.
            # Its last projection refines the error, never call ownership.
            if (
                projected_call_id == call_id
                and projection.get("state") == "idle"
                and projection.get("terminal_reason") == "forwarded"
            ):
                raise service_error(
                    f"Call {call_id} is no longer ringing on this phone",
                    "call_not_ringing",
                    call_id=call_id,
                )
        raise ServiceValidationError(
            f"call_id {call_id} belongs to another phone endpoint"
        )
    session = registry.control_session(call_id) if call_id and not already_terminated else None
    if session is not None:
        if ("expected_generation" in call.data
                and call.data["expected_generation"] != session.generation):
            raise ServiceValidationError("The call generation changed before the command")
        expected_dial = call.data.get("dial_id")
        dial = session.artifacts.dial_attempt
        if expected_dial and (dial is None or dial.operation.operation_id != expected_dial):
            raise ServiceValidationError("The Dial attempt changed before the command")
    return BrowserCallCommand(
        endpoint_id=endpoint_id,
        endpoint=endpoint,
        endpoint_name=browser_endpoint_name(hass, endpoint_id, endpoint),
        device_id=str(getattr(endpoint, "device_id", "")),
        call_id=call_id,
        registry=registry,
        already_terminated=already_terminated,
    )


async def async_decline_browser_call(
    hass: HomeAssistant,
    call: ServiceCall,
    command: BrowserCallCommand,
) -> None:
    """Decline one browser-phone leg without affecting sibling fork legs."""

    endpoint_id = command.endpoint_id
    call_id = command.call_id
    registry = command.registry
    status = int(call.data.get("status") or 486)
    reason = str(call.data.get("reason") or "Busy Here").strip() or "Busy Here"
    app_reason = str(call.data.get("decline_reason") or "").strip()
    if not app_reason:
        if status == 486:
            app_reason = TerminalReason.BUSY.value
        elif status == 487:
            app_reason = TerminalReason.CANCELLED.value
        elif status == 603:
            app_reason = TerminalReason.DECLINED.value
        else:
            app_reason = reason or TerminalReason.DECLINED.value

    # The HA action is the text boundary; core and conference receive the cause.
    terminal = command_termination(app_reason,
        initiator=TerminationInitiator.LOCAL_USER, status=status, actor_endpoint_id=endpoint_id)

    document_id = str(call.data.get("media_client_id") or "").strip()
    if document_id:
        session = registry.get_session(call_id)
        dial = session.artifacts.dial_attempt if session is not None else None
        if (dial is None or not dial.accepting
                or call.data.get("dial_id") != dial.operation.operation_id
                or call.data.get("expected_generation") != session.generation):
            raise ServiceValidationError("The document's pending Dial candidate has ended")
        from ...pbx.call.route_selection import RouteChoice
        try:
            dial.offers.require_user(endpoint_id, document_id,
                str(getattr(call.context, "user_id", "") or ""))
        except RuntimeError as error:
            raise ServiceValidationError(str(error)) from error
        if not dial.offers.respond(RouteChoice(action="decline", endpoint_id=endpoint_id,
                media_client_id=document_id, status=status, reason=reason,
                decline_reason=terminal.reason.value, termination_intent=terminal)):
            raise ServiceValidationError("The document's pending Dial candidate has ended")
        registry.record_route(call_id, action="decline", source=f"document:{document_id}")
        return

    session = registry.get_session(call_id)
    dial = session.artifacts.dial_attempt if session is not None else None
    if dial is not None and dial.accepting and any(
            offer.leg.endpoint_id == endpoint_id for offer in dial.offers.pending.values()):
        from ...pbx.call.route_selection import RouteChoice
        if not dial.offers.respond(RouteChoice(action="decline", endpoint_id=endpoint_id,
                status=status, reason=reason, decline_reason=terminal.reason.value,
                termination_intent=terminal)):
            raise ServiceValidationError("This account has no pending document offer")
        registry.record_route(call_id, action="decline", source=f"phone:{endpoint_id}")
        return

    # A browser member declining a ring group rejects only that B-leg. The
    # fork controller remains authoritative until another leg wins or every
    # candidate has completed.
    if call_id and call_id in pending_routes(registry):
        set_pending_route_decision(
            hass,
            {
                "call_id": call_id,
                "action": (
                    "busy"
                    if status == 486
                    else "cancel"
                    if status == 487
                    else "decline"
                ),
                "status": status,
                "reason": reason,
                "decline_reason": app_reason,
                "endpoint_id": endpoint_id,
                "media_client_id": document_id,
            },
            termination_intent=terminal,
        )
        return

    pending = dict(registry.artifact_items("pending_invite"))
    endpoint_pending = endpoint_call_ids(registry, pending, endpoint_id)
    if not call_id and len(endpoint_pending) == 1:
        call_id = endpoint_pending[0]
    preanswered_item = (
        registry.resource_for(call_id, "preanswered") if call_id else None
    )
    if preanswered_item is not None:
        final_response_sent = bool(preanswered_item.get("final_response_sent", True))
        _LOGGER.debug(
            "SIP declined %s trunk call_id=%s reason=%s",
            "answered" if final_response_sent else "early-media",
            call_id,
            app_reason,
        )
        session = registry.get_session(registry.resolve_session_id(call_id))
        if session is not None and session.live:
            prepared = prepare_sip_termination(hass, session, terminal,
                response=SipTerminalResponse(status, reason))
            await EndpointTerminationHandler(hass).terminate(call_id, terminal, preparation=prepared)
        return
    if (
        not call_id
        or registry.sessions.get(registry.resolve_session_id(call_id)) is None
    ):
        _LOGGER.warning("sip_decline: no pending SIP call %s", call_id or "(current)")
        return

    _LOGGER.debug(
        "SIP declined call_id=%s status=%s reason=%s app_reason=%s",
        call_id,
        status,
        reason,
        app_reason,
    )
    session = registry.get_session(registry.resolve_session_id(call_id))
    if session is not None and session.live:
        prepared = prepare_sip_termination(hass, session, terminal,
            response=SipTerminalResponse(status, reason))
        await EndpointTerminationHandler(hass).terminate(call_id, terminal, preparation=prepared)
