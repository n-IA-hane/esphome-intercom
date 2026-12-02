"""Established-call transfer through the session-owned SIP dialog."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace

from .core import sip, sip_transfer
from .phone_endpoint import PhoneEndpoint, EndpointAvailability
from .runtime_data import VoipStackRuntime
from .roster import find_entry
from .directory_runtime import routing_snapshot
from .sip_client import SipCallClient, SipTransferResult
from .router import RouteAction, RouteReason, ha_uri_for, resolve_ha_router
from .trunk_policy import call_external_call_denied
from .sip_leg_control import (
    transfer_peer,
    TransferAdmissionError,
)


@dataclass(frozen=True, slots=True)
class CallTransferRequest:
    """One blind or attended transfer request."""

    call_id: str
    destination: str
    replaces_call_id: str = ""
    endpoint_id: str = ""


def _endpoint_user(endpoint: PhoneEndpoint | None, fallback: str) -> str:
    return str(
        (endpoint.username if endpoint is not None else "")
        or (endpoint.extension if endpoint is not None else "")
        or fallback
    ).strip()


def _blind_target(
    runtime: VoipStackRuntime,
    remote_uri: str,
    destination: str,
    *,
    entries=None,
    hass=None,
) -> sip_transfer.SipReferTarget:
    raw = str(destination or "").strip()
    if raw.lower().startswith(("sip:", "sips:")):
        return sip_transfer.SipReferTarget(str(sip.parse_sip_uri(raw)))
    if entries is None:
        entries = routing_snapshot(runtime)
    if hass is not None:
        from .mailbox import resolve_mailbox_route
        from .parking import resolve_parking_route

        parking = resolve_parking_route(hass, raw)
        if parking is not None:
            return _local_transfer_target(runtime, parking.target, entries)
        mailbox = resolve_mailbox_route(hass, raw, entries)
        if mailbox is not None:
            return _local_transfer_target(runtime, mailbox.target, entries)
    entry = find_entry(entries, raw)
    if entry is None and "@" in raw:
        return sip_transfer.SipReferTarget(str(sip.parse_sip_uri(f"sip:{raw}")))
    if entry is not None:
        route = resolve_ha_router(raw, entries, trunk_ready=True)
        if route.action is RouteAction.REJECT:
            endpoint = (runtime.endpoints.get(entry.metadata.get("endpoint_id", ""))
                        if route.reason is RouteReason.TARGET_UNREACHABLE else None)
            if not (entry.enabled and endpoint is not None
                    and entry.metadata.get("endpoint_id") == endpoint.endpoint_id
                    and endpoint.availability is not EndpointAvailability.UNAVAILABLE):
                raise sip.SipError("transfer destination is unavailable or disabled")
            # A configured offline phone is still a local dial-plan identity.
            # Its policy belongs to the PBX handling the referred INVITE.
        if route.action is RouteAction.GROUP or route.action.is_local_application:
            return _local_transfer_target(runtime, entry.extension or entry.id, entries)
    endpoint = runtime.endpoints.get(entry.metadata.get("endpoint_id", "")) if entry is not None else None
    if endpoint is not None:
        # A logical phone belongs to this PBX's dial plan. Its current
        # transport address does not carry routing policy, registration flow
        # ownership or the media negotiation performed by the PBX.
        return _local_transfer_target(runtime, _endpoint_user(endpoint, raw), entries)
    if entry is not None and entry.address:
        if route.sip_uri:
            return sip_transfer.SipReferTarget(str(sip.parse_sip_uri(route.sip_uri)))
    if entry is not None and entry.sip_uri:
        return sip_transfer.SipReferTarget(str(sip.parse_sip_uri(entry.sip_uri)))
    if not remote_uri:
        raise sip.SipError("call dialog is unavailable")
    remote = sip.parse_sip_uri(remote_uri)
    user = _endpoint_user(endpoint, entry.number if entry is not None and entry.number else raw)
    if not user:
        raise sip.SipError("transfer destination is empty")
    return sip_transfer.SipReferTarget(
        str(sip.SipUri(user, remote.host, remote.port, remote.params))
    )


def _local_transfer_target(runtime, target, entries):
    """Address a local extension through the PBX that owns its dial plan."""
    uri = ha_uri_for("HA", entries)
    if not uri:
        config = runtime.transport_config
        server = runtime.sip.component("udp_listener") if runtime.sip is not None else None
        host = str(config.get("advertise_host") or getattr(server, "local_ip", "") or "")
        if not host or host in {"0.0.0.0", "::"}:
            raise sip.SipError("Home Assistant SIP address is unavailable for transfer")
        port = int(config.get("sip_port") or getattr(server, "local_sip_port", 5060))
        uri = ha_uri_for("HA", entries, str(sip.SipUri("HA", host, port)))
    # Resolve the PBX authority once, then let the SIP URI encoder preserve the
    # exact dial-plan identity (including queue:/paging: IDs and named groups).
    return sip_transfer.SipReferTarget(str(replace(sip.parse_sip_uri(uri), user=target)))


def _external_transfer_denied(runtime, call_id, target, remote_uri, local_uri="", *, entries=None) -> bool:
    """Apply the existing call's access policy before delegating a REFER."""
    if not call_external_call_denied(runtime, call_id):
        return False
    from .trunk_policy import is_any_trunk_uri

    if is_any_trunk_uri(runtime, target.uri):
        return True
    uri = sip.parse_sip_uri(target.uri)
    if entries is None:
        entries = routing_snapshot(runtime)
    local = sip.parse_sip_uri(local_uri) if local_uri else None
    local_target = bool(local and sip.sip_endpoints_equal(
        uri.host, uri.port, local.host, local.port
    ))
    if local_target:
        # Follow HA's own dial plan; an extension is not necessarily external.
        route = resolve_ha_router(uri.user, entries, trunk_ready=True)
        # REFER delegates a new call to the peer, losing this session's
        # restricted origin. Groups and automation can create later trunk legs;
        # only HA-owned forwarding can retain the origin across those routes.
        return (route.action in {RouteAction.TRUNK, RouteAction.GROUP}
                or route.action.is_local_application or is_any_trunk_uri(runtime, route.sip_uri))
    if not is_any_trunk_uri(runtime, remote_uri):
        return False
    # A provider executes REFER itself. Only a known direct local destination
    # is safe here; an unknown remote target could create another trunk call.
    entry = find_entry(entries, uri.user)
    if entry is not None:
        known_uri = sip.parse_sip_uri(entry.sip_uri) if entry.sip_uri else None
        if known_uri is not None and sip.sip_endpoints_equal(
            uri.host, uri.port, known_uri.host, known_uri.port
        ):
            return False
        if entry.address and sip.sip_endpoints_equal(
            uri.host, uri.port, entry.address, entry.port
        ):
            return False
    return True


async def _try_local_blind_transfer(hass, runtime, session, target, peer, *, refer_operation=None, selection=None):
    """Keep a local destination under the retained call's operation owner."""
    from .endpoint_routing import is_local_listener_uri
    if session is None or not session.live or runtime.sip.forward_call is None:
        return None
    uri = sip.parse_sip_uri(target.uri)
    listener = runtime.sip.component("udp_listener")
    if listener is None or not is_local_listener_uri(uri, local_ip=str(listener.local_ip),
            sip_port=int(runtime.transport_config["sip_port"])):
        return None
    operation = await peer.prepare_retained(hass, transaction=refer_operation)
    if operation is None:
        return None
    if selection is not None and selection.destination != uri.user:
        selection = selection.redirected(uri.user)
    return await operation.run(uri.user, selection=selection)


def _admit_transfer_selection(hass, runtime, session, selection, destination):
    """Both command and REFER ingress retain the selected participant's scope."""
    if selection is None:
        return None
    from .endpoint_routing import EndpointRouteResolver, is_local_listener_uri
    from homeassistant.exceptions import ServiceValidationError

    if hass is None:
        raise TransferAdmissionError(503, "routing_unavailable")
    listener = runtime.sip.component("udp_listener")
    local_ip = str(getattr(listener, "local_ip", ""))
    local_port = int(runtime.transport_config["sip_port"])
    if destination.lower().startswith(("sip:", "sips:")):
        uri = sip.parse_sip_uri(destination)
        if is_local_listener_uri(uri, local_ip=local_ip, sip_port=local_port):
            destination = uri.user
    selected = selection.redirected(destination)
    try:
        resolver = EndpointRouteResolver(hass, local_ip, local_port).for_call(session.call_id)
        selected.check(hass, lambda: resolver.route(destination, routing_snapshot(runtime)))
    except ServiceValidationError as error:
        raise TransferAdmissionError(403, error.translation_key or "forbidden") from error
    return selected


async def async_transfer_call(
    runtime: VoipStackRuntime,
    request: CallTransferRequest,
    *, hass=None,
) -> SipTransferResult:
    """Transfer one established call without creating another lifecycle owner."""

    calls = runtime.sip
    if calls is not None:
        if calls.absorbed_into_call_id(request.call_id):
            return SipTransferResult(False, 481, "call_not_found")
        if request.replaces_call_id and calls.absorbed_into_call_id(request.replaces_call_id):
            return SipTransferResult(False, 481, "replacement_not_found")
    session = calls.control_session(request.call_id) if hass is not None and calls is not None else None
    entries = routing_snapshot(runtime) if getattr(runtime, "directory", None) is not None else None
    try:
        selection = (session.control.participant_selection(request.endpoint_id, request.call_id)
                     if session is not None else None)
        if session is not None and not request.replaces_call_id:
            selection = _admit_transfer_selection(hass, runtime, session, selection, request.destination)
        if session is not None and hass is not None:
            local = await session.control.transfer_frames(hass, request, runtime=runtime, selection=selection)
            if local is not None:
                return local
        peer = transfer_peer(runtime, request.call_id, endpoint_id=request.endpoint_id)
        target = (peer.consultation_target(request.replaces_call_id) if request.replaces_call_id
                  else peer.blind_target(request.destination, entries=entries, hass=hass))
        if request.replaces_call_id and session is not None:
            selection = _admit_transfer_selection(hass, runtime, session, selection, target.uri)
        if hass is not None and not request.replaces_call_id and session is not None:
            local = await _try_local_blind_transfer(hass, runtime, session, target, peer, selection=selection)
            if local is not None:
                return local
        peer.admit(target, entries=entries)
        return await peer.refer(target)
    except TransferAdmissionError as error:
        return SipTransferResult(False, error.status, error.reason)


async def async_transfer_target(
    runtime: VoipStackRuntime,
    call_id: str,
    target: sip_transfer.SipReferTarget,
    *,
    source_client: SipCallClient | None = None,
    hass=None,
) -> SipTransferResult:
    """Relay an inbound REFER to the unique opposite SIP leg."""

    selection = None
    registry = runtime.sip
    session = registry.get_session(registry.resolve_session_id(call_id)) if registry else None
    leg = (registry.client_leg_for(source_client, call_id=session.call_id)
           if session is not None and source_client is not None
           else session.legs.get(call_id) if session is not None else None)
    try:
        selection = _admit_transfer_selection(hass, runtime, session,
            leg.selection if leg is not None else None, target.uri)
    except TransferAdmissionError as error:
        return SipTransferResult(False, error.status, error.reason)

    if hass is not None and target.replaces is None and runtime.sip is not None:
        from .parking import parking_address, park_call, ParkingError
        from .endpoint_routing import is_local_listener_uri

        uri = sip.parse_sip_uri(target.uri)
        listener = runtime.sip.component("udp_listener")
        local_host = str(getattr(listener, "local_ip", ""))
        if is_local_listener_uri(uri, local_ip=local_host, sip_port=int(runtime.transport_config["sip_port"])):
            address = parking_address(hass, uri.user)
            if address is not None:
                session = runtime.sip.get_session(runtime.sip.resolve_session_id(call_id))
                if session is None:
                    return SipTransferResult(False, 481, "call_not_found")
                try:
                    await park_call(hass, call_id, "", slot=address[1], referrer=source_client,
                                                   refer_transaction=asyncio.current_task())
                except ParkingError:
                    return SipTransferResult(False, 486, "parking_unavailable")
                return SipTransferResult(True, 200, "parked", retained_call=True)

    calls = runtime.sip
    session = calls.get_session(calls.resolve_session_id(call_id)) if calls is not None else None
    if hass is not None and session is not None and session.live:
        retained = await session.control.transfer_browser_referral(hass, target,
            referrer=source_client, wire_id=call_id, selection=selection)
        if retained is not None:
            return retained

    from .call_replaces import ReplacementRejected
    try:
        peer = transfer_peer(runtime, call_id, referrer=source_client, inbound=True)
        if hass is not None and target.replaces is None:
            local = await _try_local_blind_transfer(hass, runtime, session, target, peer,
                refer_operation=asyncio.current_task(), selection=selection)
            if local is not None:
                return local
        peer.admit(target)
        grant = peer.replacement_grant(target)
    except TransferAdmissionError as error:
        return SipTransferResult(False, error.status, error.reason)
    except ReplacementRejected as error:
        return SipTransferResult(False, error.status, "replacement_rejected")
    try:
        if grant is not None and not grant.endpoint_id:
            # A trunk or unrepresented SIP caller has no endpoint identity
            # for a replacement INVITE. Keep its existing dialog in HA.
            local = await peer.local_audio_transfer(hass, grant) if hass is not None else None
            return local or SipTransferResult(False, 488, "local_transfer_unavailable")
        result = await peer.refer(target)
        if result.status in {405, 501} and grant is not None and hass is not None:
            local = await peer.local_audio_transfer(hass, grant)
            if local is not None:
                return local
        return result
    finally:
        # Once Replaces claims this grant, its existing commit/rollback owner
        # retains authorization through media publication. The REFER result
        # can arrive before that commit has finished.
        if grant is not None and not grant.pending_call_id:
            grant.release()
