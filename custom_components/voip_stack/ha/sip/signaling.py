# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Runtime helpers shared by SIP service and endpoint orchestration."""

from __future__ import annotations

from ..runtime.entry import integration_services as _integration_services


from ...drivers.sip import sip_runtime as wire
from ...drivers.sip.sip_runtime import uri_transport as uri_transport
from .endpoints import inbound_signaling_endpoints
from ...drivers.sip.dialog_observations import connected_callee_identity


from functools import partial
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..runtime.entry import VoipStackRuntime
    from homeassistant.core import HomeAssistant
    from ...drivers.sip.sip_endpoint import SipEndpointManager
    from ...drivers.sip.sip_listener import SipUdpEndpoint

from ..runtime.entry import (
    call_projection,
    endpoint_directory,
    sip_endpoint_manager,
    sip_registrar,
)
from ...pbx.call.termination import TerminationIntent
from ...drivers.sip.termination import prepare_termination, SipTerminalResponse, SipResponseObservation



def _connected_identity_for_call(
    hass: HomeAssistant,
    call_id: str,
) -> tuple[str, str]:
    """Resolve one human name and stable SIP user from canonical call ownership."""

    from ...core.sip import parse_sip_uri

    registry = call_projection(hass)
    if registry is None:
        return "", ""
    session_id = registry.resolve_session_id(call_id)
    session = registry.sessions.get(session_id)
    if session is None:
        return "", ""
    metadata = session.metadata
    connected_uri = str(metadata.get("connected_uri") or "").strip()
    connected_name = str(metadata.get("connected_display_name") or "").strip()
    if not connected_uri:
        observed = connected_callee_identity(registry, session, call_id)
        if observed is not None:
            connected_name, connected_uri = observed
    if connected_name or connected_uri:
        user = ""
        try:
            user = parse_sip_uri(connected_uri).user if connected_uri else ""
        except (TypeError, ValueError):
            pass
        name = connected_name or str(metadata.get("connected_party") or user).strip()
        if name and user:
            return name, user
    endpoints = endpoint_directory(hass)
    source_endpoint_id = session.participants.source_endpoint_id
    for key, endpoint_id in (("dest_endpoint_id", session.participants.dest_endpoint_id),
                             ("target_endpoint_id", session.participants.target_endpoint_id),
                             ("endpoint_id", session.participants.endpoint_id)):
        # A local application retains the caller's endpoint claim. That
        # ownership fallback is not the connected callee's SIP identity.
        if key == "endpoint_id" and endpoint_id == source_endpoint_id:
            continue
        endpoint = endpoints.get(endpoint_id) if endpoint_id else None
        if endpoint is not None:
            return connected_name or str(endpoint.name), str(endpoint.sip_uri_user)
    name = str(
        metadata.get("connected_party")
        or metadata.get("answered_by")
        or session.callee
        or ""
    ).strip()
    user = ""
    try:
        user = parse_sip_uri(str(metadata.get("sip_uri") or "")).user
    except (TypeError, ValueError):
        pass
    return name, str(user or name).strip()


def inbound_sip_dialog(
    runtime: VoipStackRuntime, call_id: str,
) -> tuple[SipEndpointManager | SipUdpEndpoint | None, str, str]:
    from ...drivers.sip.sip_leg_control import resolve_inbound_dialog

    servers = inbound_signaling_endpoints(runtime.services, runtime.trunk_configs)
    return resolve_inbound_dialog(runtime.sip, servers, call_id)


def inbound_server(
    runtime: VoipStackRuntime, call_id: str,
) -> tuple[SipEndpointManager | SipUdpEndpoint | None, str]:
    server, _wire_id, uri = inbound_sip_dialog(runtime, call_id)
    return server, uri


async def send_inbound_dtmf(
    runtime: VoipStackRuntime, call_id: str, digit: str, *, duration_ms: int,
) -> bool:
    from ...drivers.sip.sip_leg_control import send_inbound_digit

    servers = inbound_signaling_endpoints(runtime.services, runtime.trunk_configs)
    return await send_inbound_digit(runtime.sip, servers, call_id, digit, duration_ms=duration_ms)


def sip_servers(hass: HomeAssistant) -> list[SipEndpointManager | SipUdpEndpoint]:
    """Return every signaling endpoint that may own an inbound dialog."""
    from ..runtime.entry import runtime_data
    runtime = runtime_data(hass)
    if runtime is None:
        return []
    return inbound_signaling_endpoints(runtime.services, runtime.trunk_configs)


def send_final_response(
    hass: HomeAssistant,
    call_id: str,
    status: int,
    reason: str,
    *,
    answer_sdp: str = "",
    decline_reason: str = "",
    connected_identity_name: str = "",
    connected_identity_user: str = "",
    expected_generation: int | None = None,
    media_contract=None,
) -> bool:
    return wire.send_final_response(
        call_projection(hass), sip_servers(hass), partial(_connected_identity_for_call, hass),
        call_id, status, reason, answer_sdp=answer_sdp, decline_reason=decline_reason,
        connected_identity_name=connected_identity_name, connected_identity_user=connected_identity_user,
        expected_generation=expected_generation, media_contract=media_contract,
    )


def send_bye(hass: HomeAssistant, call_id: str = "") -> bool:
    return wire.send_bye(sip_servers(hass), call_id)


def prepare_sip_termination(
    hass: HomeAssistant,
    session,
    intent: TerminationIntent,
    *, response: SipTerminalResponse | None = None,
    observation: SipResponseObservation | None = None,
    source_response_delegated: bool = False,
):
    """Capture driver-owned terminal work synchronously before core revocation."""
    return prepare_termination(session, intent, servers=sip_servers(hass),
        response=response, observation=observation,
        source_response_delegated=source_response_delegated)


def select_registered_outbound_flow(hass, uri, *, entry=None, peer=None):
    return wire.select_registered_outbound_flow(sip_registrar(hass), uri, entry=entry, peer=peer)


def enable_reused_signaling_flow(hass: HomeAssistant, client, uri, *, target: str,
                                 default_sip_port: int, selected_flow=None) -> bool:
    return wire.enable_reused_signaling_flow(
        partial(sip_registrar, hass), partial(sip_endpoint_manager, hass), client, uri,
        target=target, default_sip_port=default_sip_port, selected_flow=selected_flow,
    )


enable_reused_tcp_connection = enable_reused_signaling_flow


def configure_local_contact(hass: HomeAssistant, client) -> None:
    """Publish the HA user agent's stable Contact before opening its call leg."""
    registry = call_projection(hass)
    manager = sip_endpoint_manager(hass)
    application = _integration_services(hass).get("sip_application") if registry is not None else None
    if application is None:
        return
    wire.configure_local_contact(client, manager, application)
