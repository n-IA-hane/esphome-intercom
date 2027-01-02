# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Outbound call orchestration for Home Assistant and ESP phone services."""

from __future__ import annotations

from ...drivers.ws.participants import find_document_participant


from ..automation.routing_automation import (
    admit_outgoing_route_choice, prepare_outgoing_route_request, request_route_window,
)

from functools import partial
from dataclasses import dataclass, replace
import logging
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..directory.directory_runtime import routing_snapshot

from ...pbx.plan.trunk_policy import external_call_denied
from ..sip.trunk_access import external_number, is_any_trunk_uri
from ...drivers.sip.trunk_identity import trunk_available
from ..web.authorization import async_require_service_admin
from ..configuration.config import (
    transport_config as _get_transport_config,
    trunk_enabled as _trunk_enabled,
)
from ..configuration.const import CONF_VIDEO_CAMERA_SEND
from ..runtime.entry import active_plan
from ..runtime.entry import call_runtime_artifacts as _call_registry
from ..sip.endpoint_termination import EndpointTerminationHandler
from ...pbx.call.termination import TerminationInitiator, TerminationIntent
from ..device.esphome_actions import async_resolve_target_device as _resolve_target_device
from ...pbx.call.observations import CallState
from ...pbx.call.causes import TerminalReason
from ..sip.outbound_lifecycle import async_prepare_ha_outbound_call as _async_prepare_ha_outbound_call
from ...pbx.account.phone_endpoint import (
    EndpointAvailability,
)
from ...pbx.plan.routing import RouteAction, RouteReason
from ..runtime.entry import endpoint_directory, require_runtime_data
from .service_endpoints import (
    async_require_phone_service_control as _require_phone_service_control,
    browser_endpoint_name as _browser_endpoint_name,
)
from ..runtime.errors import service_error as _service_error
from .browser_commands import (
    bind_service_call_controller as _bind_service_call_controller,
)
from ...core.task_cleanup import async_wait_for_cleanup
from ..presentation.browser_phone_data import _browser_phone_store


if TYPE_CHECKING:
    from ...pbx.call.session import CallSession
    from ...pbx.plan.roster import RosterEntry
    from ...pbx.plan.plan import Plan
    from ...pbx.plan.routing import RouteDecision
    from ..sip.trunk_selection import TrunkSelection


_LOGGER = logging.getLogger(__name__)


def _local_video_receive_requested(call, endpoint) -> bool:
    requested = call.data.get("receive_video", True)
    return bool(requested and endpoint is not None and endpoint.supports("video"))



def _logical_endpoint_for_route(hass: HomeAssistant, route: RouteDecision):
    if route.entry is None:
        return None
    return endpoint_directory(hass).get(route.entry.reference.endpoint_id)


@dataclass(frozen=True, slots=True)
class BrowserOriginationResult:
    """The accepted operation's identity and participant state, independent of UI delivery."""

    call_id: str
    state: str

    @classmethod
    def from_session(cls, session: CallSession, endpoint_id: str):
        participant = find_document_participant(session, endpoint_id) if session.live else None
        state = (participant.state if participant is not None
            and endpoint_id in session.endpoint_claims else CallState.IDLE.value)
        return cls(session.call_id, state)


@dataclass(frozen=True, slots=True)
class _BrowserCallResolution:
    """Resolved routing facts; the existing registry retains any pre-call owner."""

    plan: Plan
    target: str
    dialed_target: str
    local_name: str
    source_device_id: str
    config: dict
    contacts: list[RosterEntry]
    destination_device: dict | None
    trunk_selection: TrunkSelection
    trunk_ready: bool
    route: RouteDecision
    routing_call_id: str | None
    policy_endpoint_ids: tuple[str, ...]


async def _async_resolve_browser_call_route(
    call: ServiceCall, *, endpoint_id: str, browser_endpoint,
    routing_scope: dict,
) -> _BrowserCallResolution:
    """Authorize the caller and resolve native automation, forwarding and policy."""
    hass: HomeAssistant = call.hass
    dest_device = await _resolve_target_device(hass, call)
    target = str(call.data.get("destination") or "").strip()
    if not target and dest_device is not None:
        target = str(dest_device.get("name") or "").strip()
    if not target:
        raise _service_error("destination is required", "destination_required")
    await _require_phone_service_control(
        hass,
        call,
        endpoint=browser_endpoint,
    )
    if (
        browser_endpoint is not None
        and browser_endpoint.availability is EndpointAvailability.UNAVAILABLE
    ):
        raise _service_error(
            f"{browser_endpoint.name} is disabled",
            "phone_disabled",
            phone=browser_endpoint.name,
        )
    if not str(call.data.get("media_client_id") or "").strip():
        raise _service_error(
            "Start this browser call from the account card or popup. For an automated "
            "announcement, choose a Calling Automation contact instead.",
            "browser_call_requires_client",
        )
    local_name = _browser_endpoint_name(hass, endpoint_id, browser_endpoint)
    source_device_id = str(getattr(browser_endpoint, "device_id", ""))
    _browser_phone_store(hass, endpoint_id)["device_id"] = source_device_id
    cfg = _get_transport_config(hass)
    from ..sip.trunk_selection import select_call_trunk

    trunk_selection = select_call_trunk(hass, requested=str(call.data.get("trunk_id") or ""), endpoint_id=endpoint_id)
    trunk = trunk_selection.client
    trunk_cfg = trunk_selection.config
    trunk_ready = _trunk_enabled(trunk_cfg) and bool(
        trunk_available(trunk)
    )
    from ..sip.capabilities import schedule_target_capability_probes
    plan = active_plan(hass)
    schedule_target_capability_probes(hass, target)
    try:
        contacts = routing_snapshot(require_runtime_data(hass))
    except ValueError as error:
        raise _service_error("Phone directory is unavailable", "phone_unavailable", phone=target) from error
    destination_scope = (target, trunk_selection.identity)
    route = plan.lookup(target, contacts, source_endpoint_id=endpoint_id, trunk_id=trunk_selection.identity)
    dialed_target = target
    routing_call_id = None
    explicit_route = False
    username = str(getattr(browser_endpoint, "username", "") or "")
    identity = prepare_outgoing_route_request(hass, route,
        destination=target, caller_name=local_name, source_account_username=username,
        source_extension=str(getattr(browser_endpoint, "extension", "") or ""),
        fallback_number=username or local_name, trunk_id=trunk_selection.identity)
    if identity is not None:
        if getattr(browser_endpoint, "active_call_id", ""):
            raise _service_error("this phone already has an active call", "phone_busy", phone=local_name)
        registry = _call_registry(hass)
        session = registry.upsert(identity.call_id, state=CallState.CONNECTING.value, owner="router",
            caller=local_name, callee=route.target or target, route_kind=route.action.value,
            endpoint_id=endpoint_id, source_endpoint_id=endpoint_id, session_device_id=source_device_id,
            caller_number=identity.caller_number, caller_name=local_name, called_number=identity.called_number,
            direction="outgoing", ingress="extension", dialed_target=dialed_target,
            outbound_trunk_id=trunk_selection.identity)
        routing_scope.update(session=session, control=session.control)
        _bind_service_call_controller(registry, session.call_id, call)
        override = await request_route_window(hass, session, invite=identity, decision=route)
        if override.action in {"decline", "busy", "cancel"}:
            raise _service_error("The routing automation declined this call", "phone_unavailable", phone=target)
        if override.trunk_id:
            trunk_selection = select_call_trunk(hass, requested=override.trunk_id, endpoint_id=endpoint_id)
            trunk, trunk_cfg = trunk_selection.client, trunk_selection.config
            trunk_ready = _trunk_enabled(trunk_cfg) and bool(trunk_available(trunk))
        if override.action in {"forward", "bridge"} and override.destination:
            target = override.destination
            explicit_route = True
        elif override.action == "answer_ha" and override.endpoint_id:
            selected = endpoint_directory(hass).get(override.endpoint_id)
            if selected is None:
                raise _service_error("The selected phone is unavailable", "phone_unavailable", phone=target)
            target = selected.username or selected.sip_uri_user
            explicit_route = True
        if active_plan(hass) is not plan:
            raise _service_error("The routing entry changed during admission", "call_changed_during_operation", call_id=session.call_id)
        if (target, trunk_selection.identity) != destination_scope:
            route = plan.lookup(target, contacts, source_endpoint_id=endpoint_id, trunk_id=trunk_selection.identity)
        route = admit_outgoing_route_choice(hass, route, override)
        routing_call_id = session.call_id
    from ...pbx.plan.targets import external_blocked_route, resolve_phone_target

    from ..sip.linked_number import linked_number_resolver
    endpoints = endpoint_directory(hass)
    route_resolver = partial(plan.lookup, source_endpoint_id=endpoint_id, trunk_id=trunk_selection.identity)
    resolve_target = partial(resolve_phone_target,
        linked_number_resolver=linked_number_resolver(hass, trunk_selection.identity),
        endpoint_registry=endpoints,
        roster_entries=contacts,
        route_resolver=route_resolver,
        call_id=routing_call_id or "",
    )
    resolved = resolve_target(decision=route, apply_policy=not explicit_route)

    def denied(result) -> str:
        """Name the account whose restriction stops this external route."""
        selected = result.decision
        if result.failure is not None or (selected.action is not RouteAction.TRUNK
                and not is_any_trunk_uri(require_runtime_data(hass), selected.sip_uri)):
            return ""
        return external_call_denied(cfg, endpoint_id, *result.forwarded_endpoint_ids, number=external_number(selected))

    if (restricted := denied(resolved)) and (alternative := external_blocked_route(
            endpoints.get(endpoint_id), restricted, endpoint_registry=endpoints, roster_entries=contacts,
            route_resolver=route_resolver)) is not None:
        resolved = resolve_target(decision=alternative)
    if resolved.failure is not None:
        raise _service_error(
            f"Phone routing failed: {resolved.failure.detail}",
            "phone_unavailable",
            phone=target,
        )
    if resolved.decision != route:
        target = resolved.decision.target
    route = replace(resolved.decision, ringing_timeout=route.ringing_timeout)
    if route.reason is RouteReason.TRUNK_UNAVAILABLE:
        raise trunk_selection.unavailable_error()
    policy_endpoint_ids = resolved.forwarded_endpoint_ids
    if denied(resolved):
        from ...core.trace import call_progress
        call_progress(_LOGGER, 0, "Blocked: %s -> %s | External calls disabled", local_name, external_number(route) or target)
        raise _service_error("External calls are disabled for this phone", "external_calls_disabled")
    return _BrowserCallResolution(
        plan=plan, target=target, dialed_target=dialed_target, local_name=local_name,
        source_device_id=source_device_id, config=cfg, contacts=contacts,
        destination_device=dest_device, trunk_selection=trunk_selection,
        trunk_ready=trunk_ready, route=route,
        routing_call_id=routing_call_id, policy_endpoint_ids=policy_endpoint_ids,
    )


async def _async_start_browser_route(call, resolved, *, endpoint_id, browser_endpoint,
                                     routing_scope):
    """Admit one document participant and execute the same PBX Plan."""
    from ..media.document import create_browser_application_source
    from ...core.sip import make_call_id
    from ...pbx.plan.plan import ApplicationDisposition, ApplicationRequest, RouteLaunch, StepKind
    from ...pbx.call.origin import CallOrigin, CallPermissions
    from ...pbx.call.route_selection import DestinationSelection

    hass = call.hass
    await _async_prepare_ha_outbound_call(hass, endpoint_id)
    plan = active_plan(hass)
    if plan is not resolved.plan:
        raise _service_error("The routing entry changed before origination", "call_changed_during_operation",
                             call_id=resolved.routing_call_id or "")
    registry, route = _call_registry(hass), resolved.route
    session = registry.upsert(resolved.routing_call_id or make_call_id("ha"),
        state=CallState.CONNECTING, owner="router", caller=resolved.local_name,
        callee=route.entry.display_name if route.entry is not None
            else DestinationSelection.shown_target(route.selection, resolved.target),
        route_kind=route.action.value, endpoint_id=endpoint_id, source_endpoint_id=endpoint_id,
        session_device_id=resolved.source_device_id, caller_name=resolved.local_name,
        caller_number=browser_endpoint.extension or browser_endpoint.username,
        called_number=DestinationSelection.shown_target(route.selection, resolved.target),
        direction="outgoing", dialed_target=resolved.dialed_target,
        outbound_trunk_id=resolved.trunk_selection.identity)
    session.set_routing(
        origin=CallOrigin(
            ingress="extension", origin="ha"
        ),
        permissions=CallPermissions((endpoint_id, *resolved.policy_endpoint_ids)),
    )
    session.configure_policy(hide_direct_number=not call.data.get("direct_number", True))
    _bind_service_call_controller(registry, session.call_id, call)
    launch_control = session.control
    routing_scope.update(session=session, control=launch_control)
    selection = route.selection or DestinationSelection(resolved.target)
    source = None
    try:
        execution = plan.resolve(session.routing_origin, session.routing_permissions,
            selection, selection.destination, decision=route)

        async def pickup(execution, _request):
            from .pickup import pickup_browser, pickup_phone_call
            from ...pbx.plan.routing import ParkingMode

            destination = execution.step.decision.parking
            if destination is None:
                raise ServiceValidationError("The pickup Plan has no admitted destination")
            pick = (pickup_browser if destination.mode is ParkingMode.DIRECTED_PICKUP
                    else pickup_phone_call)
            recovered = await pick(call, browser_endpoint, destination.slot)
            if recovered is not session and session.live and session.control is launch_control:
                barrier = registry.request_termination(session.call_id,
                    TerminationIntent(TerminalReason.FORWARDED, initiator=TerminationInitiator.ROUTING),
                    generation=session.generation)
                if barrier is not None:
                    await async_wait_for_cleanup(barrier)
            return BrowserOriginationResult.from_session(recovered, endpoint_id)

        # Pickup supplies its participant to the retained call; creating another
        # source here would claim the picker before that atomic admission.
        if execution.step.kind is not StepKind.PICKUP:
            source = create_browser_application_source(hass, session, browser_endpoint,
                str(call.data.get("media_client_id") or ""),
                send_video=bool(resolved.config.get(CONF_VIDEO_CAMERA_SEND, False)
                    and call.data.get("send_video", False)),
                accept_video=_local_video_receive_requested(call, browser_endpoint))
        driver = session.legs[source.owner_leg_id].driver if source is not None else None
        result = await plan.execute(execution, ApplicationRequest(session,
            source.invite if source is not None else None, execution.step.decision,
            participant=source, source_driver=driver, source_endpoint_id=endpoint_id,
            selection=selection), pickup=pickup)
        if isinstance(result, BrowserOriginationResult):
            return result
        if isinstance(result, RouteLaunch):
            return BrowserOriginationResult.from_session(result.session, endpoint_id)
        if result.disposition is ApplicationDisposition.REFUSED:
            if route.reason is RouteReason.ROUTE_NOT_FOUND:
                raise _service_error("Number not found", "route_not_found")
            if result.cause is TerminalReason.AMBIGUOUS_DESTINATION:
                raise _service_error(f"{resolved.target} matches more than one number",
                                     "destination_ambiguous", destination=resolved.target)
            raise _service_error(result.detail or result.cause.value,
                "phone_unavailable", phone=resolved.target)
        return BrowserOriginationResult.from_session(session, endpoint_id)
    except BaseException:
        if (registry.get_session(session.call_id) is session and session.live
                and not session.answer_committed and session.control is launch_control):
            barrier = registry.request_termination(session.call_id,
                TerminationIntent(TerminalReason.CANCELLED, initiator=TerminationInitiator.ROUTING),
                generation=session.generation)
            if barrier is not None:
                await async_wait_for_cleanup(barrier)
        raise


async def _record_busy_attempt(call, resolved, endpoint_id, destination, routing_scope):
    """Retire the authorized attempt without claiming either phone or its media."""
    from ...core.sip import make_call_id

    runtime = require_runtime_data(call.hass)
    source = runtime.endpoints.get(endpoint_id)
    if active_plan(call.hass) is not resolved.plan or source is None or source.active_call_id:
        return
    document = call.data.get("media_client_id")
    if not any(contact.document_id == document and contact.user_id == call.context.user_id
               for contact in runtime.browser_documents.documents_for(endpoint_id)):
        return

    registry = _call_registry(call.hass)
    if resolved.routing_call_id:
        # A routing automation may have opened this occurrence already.
        # Its original control and generation must still be authoritative.
        session = routing_scope.get("session")
        if (session is None or session.call_id != resolved.routing_call_id
                or session.answer_committed or session.control is not routing_scope.get("control")):
            return
        session = registry.transition(session.call_id, expected_generation=session.generation,
            expected_control=session.control, callee=destination.name,
            dest_endpoint_id=destination.endpoint_id, route_kind=resolved.route.action.value)
        if session is None:
            return
    else:
        session = registry.upsert(make_call_id("ha"), state=CallState.CONNECTING, owner="router",
            caller=resolved.local_name, callee=destination.name, route_kind=resolved.route.action.value,
            ingress="extension", origin="ha", source_endpoint_id=endpoint_id,
            caller_name=resolved.local_name, caller_number=source.extension or source.username,
            called_number=resolved.target,
            dest_endpoint_id=destination.endpoint_id, direction="outgoing",
            dialed_target=resolved.dialed_target)
        routing_scope.update(session=session, control=session.control)
        _bind_service_call_controller(registry, session.call_id, call)
    await EndpointTerminationHandler(call.hass).terminate_reason(
        session.call_id, TerminalReason.BUSY, TerminationInitiator.ROUTING, generation=session.generation)


async def _async_dispatch_browser_call_route(call, resolved, *, endpoint_id,
        browser_endpoint, force_ha_bridge=False, routing_scope=None):
    """Translate HA admission; Plan alone dispatches the selected destination."""
    from ..directory.account_dialing import account_dial_decision

    route = account_dial_decision(call.hass, resolved.route, all_transports=True)
    if route.reason is RouteReason.DIRECT_URI:
        await async_require_service_admin(call.hass, call)
    if route.action is RouteAction.TRUNK and not resolved.trunk_ready:
        raise resolved.trunk_selection.unavailable_error()
    resolved = replace(resolved, route=route)
    if routing_scope is None:
        routing_scope = {}
    endpoint = _logical_endpoint_for_route(call.hass, route)
    if endpoint is not None:
        if endpoint.endpoint_id == endpoint_id:
            raise _service_error("An account cannot call itself", "phone_self_target")
        if endpoint.dnd or endpoint.active_call_id:
            if not endpoint.dnd and endpoint.active_call_id != resolved.routing_call_id:
                await _record_busy_attempt(call, resolved, endpoint_id, endpoint, routing_scope)
            raise _service_error(f"{endpoint.name} is busy", "phone_busy", phone=endpoint.name)
        if endpoint.availability is not EndpointAvailability.AVAILABLE:
            raise _service_error(f"{endpoint.name} is unavailable", "phone_unavailable", phone=endpoint.name)
    return await _async_start_browser_route(call, resolved,
        endpoint_id=endpoint_id, browser_endpoint=browser_endpoint,
        routing_scope=routing_scope)


async def _async_originate_browser_call(call, *, endpoint_id, browser_endpoint,
        force_ha_bridge=False, routing_scope):
    resolved = await _async_resolve_browser_call_route(call, endpoint_id=endpoint_id,
        browser_endpoint=browser_endpoint, routing_scope=routing_scope)
    return await _async_dispatch_browser_call_route(call, resolved,
        endpoint_id=endpoint_id, browser_endpoint=browser_endpoint,
        force_ha_bridge=force_ha_bridge, routing_scope=routing_scope)


async def async_originate_browser_call(call, *, endpoint_id, browser_endpoint, force_ha_bridge=False):
    """Retire the existing pre-call owner when routing cannot reach a call leg."""
    routing_scope = {}
    try:
        return await _async_originate_browser_call(call, endpoint_id=endpoint_id,
            browser_endpoint=browser_endpoint, force_ha_bridge=force_ha_bridge, routing_scope=routing_scope)
    except BaseException:
        session = routing_scope.get("session")
        if (session is not None and session.live and not session.answer_committed
                and session.control is routing_scope.get("control", session.control)):
            await EndpointTerminationHandler(call.hass).terminate_reason(
                session.call_id, TerminalReason.CANCELLED, TerminationInitiator.ROUTING)
        raise
