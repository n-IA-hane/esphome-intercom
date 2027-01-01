# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Inbound SIP INVITE route selection and UAS orchestration.

The router chooses a destination and builds the provisional/final SIP result.
It does not own the dialog lifetime: the listener owns UAS transactions and
the PBX session owner owns calls, legs and teardown.  ``InviteRuntime`` makes
the remaining composition dependencies explicit so route-specific code cannot
quietly grow a second registry or cleanup path.
"""

from __future__ import annotations

from ...drivers.sip.admission import (
    automation_rejection,
    pending_invite,
    refuse_invite,
)

from ...drivers.sip.admission import route_refusal_response

from .trunk_access import admit_selection, external_number, is_any_trunk_uri

from ..runtime.entry import integration_services as _integration_services


from dataclasses import dataclass, replace
from functools import partial
import logging
from typing import TYPE_CHECKING, Any, Callable, Protocol
from collections.abc import Awaitable

from homeassistant.core import HomeAssistant

from ...pbx.plan.trunk_policy import external_call_denied
from ...core import sdp as sip_sdp  # noqa: F401 - Preserve the routing adapter's public module export.
from ...pbx.call.call_scope import pending_routes as _pending_routes
from ..runtime.entry import endpoint_directory, preferred_browser_phone, require_runtime_data
from ..directory.account_selection import initial_ha_phone
from ..configuration.destination_visibility import contact_lookup
from ..configuration.const import (
    CONF_AUTOMATION_ROUTING_ENABLED,
)
from ..runtime.entry import call_runtime_artifacts as _call_registry
from ..directory.directory_runtime import roster_from_peers as _roster_from_peers
from .plan_execution import application_sip_result, execute_sip_route
from ...pbx.plan.plan import ApplicationResult
from ...pbx.plan.errors import PlanAdmissionError
from ...drivers.sip.admission import phone_refusal_response, target_failure_response
from ...pbx.plan.targets import external_blocked_route, resolve_phone_target
from ..directory.entries import registered_roster_entries as _registered_roster_entries
from ...core.trace import trace_call
from ...pbx.call.causes import TerminalReason
from ...pbx.plan.routing import RouteAction, RouteDecision, RouteReason
from ...drivers.sip.sip_listener import SipInviteResult

if TYPE_CHECKING:
    from ...drivers.sip.sip_listener import SipInvite
    from ...drivers.sip.sip_registrar import SipRegistrar
    from ...pbx.call.leg_driver import LegDriver
    from ...pbx.call.session import CallSession
    from ...pbx.call.route_selection import RouteChoice
    from ...pbx.plan.roster import RosterEntry
    from ...pbx.park import ParkingLot

_LOGGER = logging.getLogger(__name__)
MAX_PENDING_HA_INVITES = 64


class NativeRouteWindow(Protocol):
    def __call__(self, hass: HomeAssistant, invite: SipInvite, decision: RouteDecision, *, trunk_invite: bool) -> bool: ...


class AutomationRouteWindow(Protocol):
    def __call__(self, *, runtime: InviteRuntime, invite: SipInvite, decision: RouteDecision,
                 authenticated_account: bool, native_override: bool, caller_is_trusted_endpoint: bool,
                 automation_routing_enabled: bool, trunk_invite: bool) -> Awaitable[RouteChoice]: ...


@dataclass(slots=True)
class InviteRuntime:
    """Explicit dependencies used while routing one inbound INVITE."""

    hass: HomeAssistant
    config: dict[str, Any]
    local_ip: str
    registrar: SipRegistrar
    get_trunk_config: Callable[..., dict[str, Any]]
    is_trunk_invite: Callable[..., bool]
    is_ha_target: Callable[..., bool]
    ha_router_decision: Callable[..., Any]
    inbound_route_decision: Callable[..., Any]
    build_peer_snapshot: Callable[..., Any]
    native_route_window: NativeRouteWindow
    request_route_override: AutomationRouteWindow
    trunk_router: Callable[[str, str], Callable[[str, list[RosterEntry]], RouteDecision]]
    parking_lot: Callable[[], ParkingLot]
    application_source: Callable[[CallSession, SipInvite], LegDriver]
    plan: Any = None


async def route_invite(
    runtime: InviteRuntime,
    invite: SipInvite,
) -> SipInviteResult:
    hass = runtime.hass
    local_ip = runtime.local_ip
    registrar = runtime.registrar
    _get_trunk_config = runtime.get_trunk_config
    def _get_inbound_trunk_config(hass):
        return (_get_trunk_config(hass, trunk_id=invite.trunk_id)
                if invite.trunk_id else _get_trunk_config(hass))
    _is_trunk_invite = runtime.is_trunk_invite
    _is_ha_target = runtime.is_ha_target
    _ha_router_decision = runtime.ha_router_decision
    _inbound_route_decision = runtime.inbound_route_decision
    _async_build_peer_snapshot = runtime.build_peer_snapshot
    peers = await _async_build_peer_snapshot(hass)
    application = _integration_services(hass).get("sip_application")
    gruu = dict(invite.request_uri.params).get("gr")
    local_instance = application is not None and gruu and gruu == application.gruu_id
    instance_contacts = (registrar.resolve_gruu(invite.request_uri)
                         if not local_instance and any(key.casefold() == "gr" for key, _value in invite.request_uri.params) else None)
    if instance_contacts is not None:
        if not instance_contacts:
            return refuse_invite(TerminalReason.NOT_FOUND)
        invite = replace(invite, target_route=instance_contacts[0].username)
        registered_entries = registrar.registered_roster_entries(instance_uri=invite.request_uri)
    else:
        registered_entries = _registered_roster_entries(hass)
    roster_entries = _roster_from_peers(hass, peers, registered_entries)
    trunk_invite = _is_trunk_invite(invite)
    from ...pbx.plan.inbound_numbers import match_number
    number_match = (match_number(_get_inbound_trunk_config(hass), invite.called_number, roster_entries)
                    if trunk_invite else None)
    # A deliberate refusal ends admission before fallback, Replaces or route automations.
    if number_match is not None and number_match.rejected:
        return refuse_invite(TerminalReason.FORBIDDEN)
    direct_fallback_target = ""
    registry = _call_registry(hass)
    endpoint_registry = endpoint_directory(hass)
    source_endpoint_id = "" if trunk_invite else invite.identified_source_endpoint_id
    source_endpoint = endpoint_registry.get(source_endpoint_id) if source_endpoint_id else None
    registration_only = invite.authenticated_username if source_endpoint is None and not trunk_invite else ""
    if not trunk_invite and source_endpoint is None and not registration_only:
        return refuse_invite(TerminalReason.FORBIDDEN, detail='unauthorized_caller')
    from .trunk_selection import parse_public_trunk_destination, select_call_trunk

    requested_trunk, dial_target = (parse_public_trunk_destination(hass, invite.routing_target)
                                    if not trunk_invite else ("", invite.routing_target))
    if requested_trunk:
        invite = replace(invite, target_route=dial_target, target=dial_target,
                         outbound_trunk_id=requested_trunk)

        from ...pbx.plan.router import explicit_trunk_route

        # Actual line availability is checked after the automation route window.
        decision = explicit_trunk_route(dial_target, roster_entries, requested_trunk, trunk_ready=True,
                                        contacts=contact_lookup(hass, source_endpoint_id))
    else:
        # The trusted trunk's configured DID owner already selected and
        # normalized its destination. An intentionally empty DID must not
        # fall back to the registration username in the raw Request-URI.
        decision = (_inbound_route_decision(invite, peers, roster_entries,
                                           lookup_target=number_match.destination if number_match else invite.called_number)
                    if trunk_invite else _inbound_route_decision(invite, peers, roster_entries))
        if number_match is not None and (
            not number_match.destination or decision.action is RouteAction.TRUNK
            or (number_match.generated and (
                decision.entry is None or decision.entry.extension != number_match.destination
            ))
        ):
            decision = RouteDecision(RouteAction.REJECT, target=invite.called_number, reason=RouteReason.ROUTE_NOT_FOUND)
    if getattr(decision, "trunk_id", ""):
        invite = replace(invite, outbound_trunk_id=decision.trunk_id)
    if trunk_invite:
        trunk_cfg = _get_inbound_trunk_config(hass)
        from ...pbx.plan.trunk_policy import trunk_default_target

        default_target = trunk_default_target(trunk_cfg)
        # A provider may address the registration login itself. Keep that
        # address for automations without implicitly dialing a namesake phone.
        # Explicit DID rules, alternative headers and rewritten numbers win.
        login = str(trunk_cfg.get("trunk_username") or "").strip().casefold()
        registration_target = (login and not gruu and invite.called_number_source == "request_uri"
            and invite.called_number_raw.casefold() == login and invite.called_number.casefold() == login)
        unmatched = (decision.entry is None and not decision.action.is_local_application
            and not _is_ha_target(invite.called_number))
        if number_match is None and default_target and (registration_target or unmatched):
            direct_fallback_target = default_target
            selected_target = default_target
            if _is_ha_target(default_target):
                from ...pbx.plan.roster import find_entry

                explicit = endpoint_registry.resolve(default_target)
                if explicit is None and find_entry(roster_entries, default_target) is None:
                    initial = initial_ha_phone(hass)
                    selected_target = (initial.username or initial.sip_uri_user) if initial is not None else ""
            decision = (_ha_router_decision(selected_target, roster_entries) if selected_target else
                        RouteDecision(RouteAction.REJECT, target=default_target,
                                      reason=RouteReason.ROUTE_NOT_FOUND))
    if invite.replaces is not None:
        from custom_components.voip_stack.ha.sip.replaces import prepare_replacement

        return await prepare_replacement(hass, invite, local_ip)
    route_bucket = _pending_routes(registry)
    pending = dict(registry.artifact_items("pending_invite"))
    if invite.call_id in route_bucket:
        _LOGGER.debug(
            "SIP INVITE retransmit while route is pending call_id=%s",
            invite.call_id,
        )
        return pending_invite(ringing=False, defer_final=False)
    if invite.call_id in pending:
        _LOGGER.debug(
            "SIP INVITE retransmit while Browser phone is ringing call_id=%s",
            invite.call_id,
        )
        return pending_invite(ringing=True, defer_final=True)
    if len(pending) >= MAX_PENDING_HA_INVITES:
        _LOGGER.warning(
            "SIP pending HA call limit reached; rejecting call_id=%s",
            invite.call_id,
        )
        return refuse_invite(TerminalReason.APPLICATION_FAILED, detail='capacity_exhausted')
    if trunk_invite:
        trace_call(
            _LOGGER, invite.call_id,
            "Trunk %s received number %s, normalized to %s from %s; routing mode=direct",
            trunk_cfg.get("name") or invite.trunk_id or "default",
            getattr(invite, "called_number_raw", "") or "not available",
            getattr(invite, "called_number", "") or "not available",
            getattr(invite, "called_number_source", "") or "none",
        )
        if direct_fallback_target:
            trace_call(
                _LOGGER, invite.call_id,
                "Trunk destination %s; configured fallback is %s",
                invite.routing_target, direct_fallback_target,
            )

    def external_denied(selected: RouteDecision) -> str:
        """Name the account or login whose restriction stops this external route."""
        if selected.action is not RouteAction.TRUNK and not is_any_trunk_uri(require_runtime_data(hass), selected.sip_uri):
            return ""
        return registration_only or external_call_denied(runtime.config, source_endpoint_id,
            session=registry.get_session(invite.call_id), number=external_number(selected))

    native_override = runtime.native_route_window(hass, invite, decision, trunk_invite=trunk_invite)
    automation_route = await runtime.request_route_override(
        runtime=runtime,
        invite=invite,
        decision=decision,
        authenticated_account=bool(invite.authenticated_username) and not trunk_invite,
        native_override=native_override,
        caller_is_trusted_endpoint=bool(source_endpoint or registration_only or trunk_invite),
        automation_routing_enabled=native_override or bool(
            _get_inbound_trunk_config(hass).get(
                CONF_AUTOMATION_ROUTING_ENABLED,
                False,
            )
        ),
        trunk_invite=trunk_invite,
    )
    if rejected := automation_rejection(route=automation_route):
        return rejected
    route_action = automation_route.action
    route_destination = automation_route.destination
    if getattr(automation_route, "trunk_id", ""):
        invite = replace(invite, outbound_trunk_id=automation_route.trunk_id)
        _ha_router_decision = runtime.trunk_router(source_endpoint_id, automation_route.trunk_id)
        decision = _ha_router_decision(route_destination or decision.target, roster_entries)

    if route_action in {"forward", "bridge"} and route_destination:
        decision = _ha_router_decision(route_destination, roster_entries)
        from homeassistant.exceptions import ServiceValidationError

        try:
            decision = admit_selection(hass, automation_route.selection, decision)
        except PlanAdmissionError as error:
            return application_sip_result(
                ApplicationResult.refused(error.cause, error.code or error.detail)
            )
        except ServiceValidationError as error:
            return refuse_invite(TerminalReason.FORBIDDEN, detail=error.translation_key or 'forbidden')

    if route_action != "answer_ha":
        from .linked_number import linked_number_resolver

        resolve_target = partial(resolve_phone_target,
            linked_number_resolver=linked_number_resolver(hass, invite.outbound_trunk_id),
            call_id=invite.call_id,
            endpoint_registry=endpoint_registry,
            roster_entries=roster_entries,
            route_resolver=_ha_router_decision,
        )
        target_resolution = resolve_target(
            decision=decision, apply_policy=not bool(route_action in {"forward", "bridge"} and route_destination))
        if target_resolution.failure is None and (denied := external_denied(target_resolution.decision)):
            alternative = external_blocked_route(source_endpoint, denied, endpoint_registry=endpoint_registry,
                roster_entries=roster_entries, route_resolver=_ha_router_decision)
            if alternative is not None:
                trace_call(_LOGGER, invite.call_id, "External call not allowed for %s; continuing to %s",
                           source_endpoint.name, alternative.target)
                target_resolution = resolve_target(decision=alternative)
        if target_resolution.failure is not None:
            return target_failure_response(target_resolution.failure)
        decision = target_resolution.decision
        decision = replace(decision, ringing_timeout=automation_route.ringing_timeout)
        trace_call(
            _LOGGER, invite.call_id,
            "Target %s selects %s via %s; action=%s, reason=%s",
            route_destination or invite.routing_target,
            decision.entry.display_name if decision.entry is not None else decision.target,
            "routing action" if route_action in {"forward", "bridge"} and route_destination
            else "phone policy" if getattr(target_resolution, "forwarded_endpoint_ids", ()) else "central dialplan",
            decision.action.value, decision.reason,
        )
        forwarded_ids = getattr(target_resolution, "forwarded_endpoint_ids", ())
        if forwarded_ids:
            policy_session = registry.observe_session(invite.call_id)
            from ...pbx.call.origin import CallPermissions
            policy_session.set_routing(permissions=CallPermissions(tuple(sorted({
                *policy_session.routing_permissions.endpoint_ids, *forwarded_ids,
            })), policy_session.routing_permissions.registration_only_caller))
    force_browser_phone = route_action == "answer_ha"
    if force_browser_phone:
        target_endpoint = (
            endpoint_registry.get(automation_route.endpoint_id)
            if automation_route.endpoint_id
            else preferred_browser_phone(hass)
        )
        if target_endpoint is None:
            return refuse_invite(TerminalReason.UNAVAILABLE)
        resolved_callee = target_endpoint.name
        trace_call(_LOGGER, invite.call_id, "Routing action selects browser phone %s", resolved_callee)
    else:
        target_endpoint = target_resolution.endpoint
        resolved_callee = str(
            (
                decision.entry.display_name
                if decision.entry is not None
                else decision.target
            )
            or invite.target
        ).strip()

    if not force_browser_phone and external_denied(decision):
        from ...core.trace import call_progress
        blocked = registry.get_session(invite.call_id)
        call_progress(_LOGGER, blocked.generation if blocked else 0,
                      "Blocked: %s -> %s | External calls disabled",
                      source_endpoint.name if source_endpoint else "Caller", external_number(decision) or "External line")
        return refuse_invite(TerminalReason.FORBIDDEN, detail='external_calls_disabled')
    if invalid_target := phone_refusal_response(target_endpoint, invite.call_id):
        if target_endpoint is not None and invalid_target.decline_reason == "busy":
            # The listener retires this attempt after sending the final response.
            # Bind its identities without claiming or ringing the occupied phone.
            registry.upsert(invite.call_id, state="connecting", owner="router",
                caller=invite.caller, callee=target_endpoint.name, route_kind=decision.action.value,
                ingress="trunk" if trunk_invite else "extension", inbound_trunk_id=invite.trunk_id,
                source_endpoint_id=source_endpoint_id, dest_endpoint_id=target_endpoint.endpoint_id)
            return replace(invalid_target, decline_reason=f"sip_{invalid_target.status}")
        return invalid_target
    if not force_browser_phone:
        _route_session = registry.observe_session(invite.call_id)
        if rejected_route := route_refusal_response(decision):
            return rejected_route
        if decision.action is RouteAction.TRUNK:
            selected = decision.trunk_id or invite.outbound_trunk_id
            if not select_call_trunk(hass, inherited=selected).available:
                return refuse_invite(TerminalReason.APPLICATION_FAILED, detail=RouteReason.TRUNK_UNAVAILABLE.value)
    if force_browser_phone:
        from ...pbx.plan.roster import RosterEntry
        row = next((entry for entry in roster_entries
            if entry.reference.endpoint_id == target_endpoint.endpoint_id), None)
        row = row or RosterEntry(target_endpoint.username or target_endpoint.endpoint_id,
            name=target_endpoint.name, metadata={"endpoint_id": target_endpoint.endpoint_id})
        # An explicit HA answer action selects live documents of this account.
        # It still enters the ordinary Dial and media-ready answer contract.
        row = row.without_sip_contacts()
        decision = RouteDecision(RouteAction.ANSWER_HA,
            target=row.id, entry=row, ringing_timeout=automation_route.ringing_timeout)
    from ..directory.account_dialing import account_dial_decision
    decision = account_dial_decision(hass, decision, all_transports=True)
    if decision.action is RouteAction.ANSWER_HA:
        # No document currently supplies the requested HA contact. A saved
        # binding cannot manufacture an offer or delay unavailable policy.
        return refuse_invite(TerminalReason.UNAVAILABLE, detail=TerminalReason.TRANSPORT_UNREACHABLE.value)
    return await execute_sip_route(runtime, invite, decision, registry, source_endpoint)
