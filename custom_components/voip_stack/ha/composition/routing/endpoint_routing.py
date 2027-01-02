# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Pure routing helpers used by the HA SIP endpoint."""

from __future__ import annotations

from dataclasses import dataclass, replace
import logging

from homeassistant.core import HomeAssistant

from ....drivers.sip.trunk_identity import trunk_available
from ...configuration.config import configured_number_route, trunk_config, trunk_enabled
from ...configuration.destination_visibility import contact_lookup
from ...configuration.queue_config import resolve_queue_agent_route
from ...sip.direct_number import is_direct_number_key
from ....pbx.plan.feature_address import Feature
from ....pbx.plan.peer import Peer
from ....pbx.plan.roster import RosterEntry, find_entry
from ....pbx.plan.directory_aliases import peer_for_target, same_route_name
from ....pbx.plan.routing import RouteAction, RouteDecision, RouteReason
from ....pbx.plan.router import explicit_trunk_route, resolve_ha_router
from ...runtime.entry import endpoint_directory, preferred_browser_phone, sip_trunk, runtime_data

_LOGGER = logging.getLogger(__name__)


def is_ha_target(hass: HomeAssistant, value: str) -> bool:
    """Return whether a dial token names the configured HA browser phone."""

    # Kept deferred because websocket_api imports routing helpers during setup.
    from ...runtime.local_identity import home_phone_name as _ha_peer_name

    return same_route_name(value, _ha_peer_name(hass)) or same_route_name(value, "ha")


def ha_router_decision(hass: HomeAssistant, target: str, entries: list, *, source_endpoint_id: str = "",
                       trunk_id: str = "", incoming_trunk: bool = False):
    """Resolve one target against the canonical HA dial plan."""

    if agent := resolve_queue_agent_route(hass, target):
        return agent
    if is_direct_number_key(target):
        return RouteDecision(RouteAction.DIRECT_NUMBER, target=Feature.DIRECT_NUMBER,
                             entry=RosterEntry("direct_number", name="Direct number"), reason=RouteReason.EXPLICIT_ROUTE)

    if source_endpoint_id or trunk_id:
        from ...sip.trunk_selection import parse_public_trunk_destination, select_call_trunk

        explicit, dial_target = parse_public_trunk_destination(hass, target)
        if explicit:
            selected = select_call_trunk(hass, requested=explicit, endpoint_id=source_endpoint_id)
            return explicit_trunk_route(dial_target, entries, selected.identity, trunk_ready=selected.available,
                                        contacts=contact_lookup(hass, source_endpoint_id))

    local = configured_number_route(hass, target, entries, source_endpoint_id=source_endpoint_id,
                                    incoming_trunk=incoming_trunk and not trunk_id)
    if local is not None:
        return local
    runtime = runtime_data(hass)
    # A caller on an outside line never selects a private person by name.
    contacts = None if incoming_trunk else contact_lookup(hass, source_endpoint_id)
    if source_endpoint_id or trunk_id or (runtime is not None and runtime.trunk_configs):
        from ...sip.trunk_selection import select_call_trunk

        selected = select_call_trunk(hass, endpoint_id=source_endpoint_id, inherited=trunk_id)
        decision = resolve_ha_router(target, entries, trunk_ready=selected.available, contacts=contacts)
        return replace(decision, trunk_id=selected.identity)
    trunk = sip_trunk(hass)
    configured_trunk = trunk_config(hass)
    trunk_ready = trunk_enabled(configured_trunk) and bool(
        trunk_available(trunk)
    )
    return resolve_ha_router(target, entries, trunk_ready=trunk_ready, contacts=contacts)


def logical_endpoint_for_member(
    hass: HomeAssistant,
    member: str,
    peers: list[Peer],
    entries: list,
):
    """Resolve a dial-plan member to its transport-independent endpoint."""

    endpoint_registry = endpoint_directory(hass)
    entry = find_entry(entries, member, include_number=False)
    endpoint_id = str(
        ((getattr(entry, "metadata", None) if entry is not None else {}) or {}).get(
            "endpoint_id"
        )
        or ""
    ).strip()
    if not endpoint_id:
        peer = peer_for_target(member, peers)
        endpoint_id = str(getattr(peer, "endpoint_id", "") or "").strip()
    if not endpoint_id and is_ha_target(hass, member):
        endpoint = preferred_browser_phone(hass)
        endpoint_id = endpoint.endpoint_id if endpoint is not None else ""
    return endpoint_registry.get(endpoint_id) if endpoint_id else None


@dataclass(frozen=True, slots=True)
class EndpointRouteResolver:
    """Runtime-bound routing helpers shared by endpoint orchestrators."""

    hass: HomeAssistant
    local_ip: str
    sip_port: int
    source_endpoint_id: str = ""
    trunk_id: str = ""
    incoming_trunk: bool = False

    def for_call(self, call_id: str, *, trunk_id: str = ""):
        from ...runtime.entry import call_runtime_artifacts as call_registry
        from ...sip.trunk_selection import select_call_trunk

        session = call_registry(self.hass).get_session(call_id)
        source_id = (session.participants.source_endpoint_id if session is not None else "") or self.source_endpoint_id
        selection = select_call_trunk(self.hass, requested=trunk_id, endpoint_id=source_id,
                                      inherited=(session.policy.outbound_trunk_id if session is not None else "") or self.trunk_id)
        return replace(self, source_endpoint_id=source_id, trunk_id=selection.identity)

    def route(
        self, target: str, entries, source_endpoint_id: str | None = None,
        trunk_id: str | None = None,
    ) -> RouteDecision:
        return ha_router_decision(
            self.hass, target, entries,
            source_endpoint_id=self.source_endpoint_id if source_endpoint_id is None else source_endpoint_id,
            trunk_id=self.trunk_id if trunk_id is None else trunk_id,
            incoming_trunk=self.incoming_trunk,
        )
