"""Runtime helpers shared by SIP service and endpoint orchestration."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

from .runtime_data import (
    call_projection,
    endpoint_directory,
    sip_endpoint_manager,
    sip_registrar,
    sip_trunks,
)
from .endpoint_session import SipTerminationDisposition, TerminationIntent
from .fsm import sip_failure_response

_LOGGER = logging.getLogger(__name__)


def _connected_identity_for_call(
    hass: HomeAssistant,
    call_id: str,
) -> tuple[str, str]:
    """Resolve one human name and stable SIP user from canonical call ownership."""

    from .core.sip import parse_sip_uri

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
    destination_id = registry.bridge_link_for(session_id)
    client = registry.sip_client_for(destination_id or call_id)
    if client is not None and not destination_id and not any(
        leg.dialog is client and leg.role == "callee" for leg in session.legs.values()
    ):
        client = None
    if client is not None and client.dialog is not None:
        from .counterpart_display import connected_display_name

        # The client distinguishes a received To display from its initial
        # contact-label fallback. A retained caller is never the callee here.
        display = connected_display_name(client)
        if display and not connected_uri:
            connected_name = display
            connected_uri = client.dialog.remote_uri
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
    source_endpoint_id = str(metadata.get("source_endpoint_id") or "").strip()
    for key in ("dest_endpoint_id", "target_endpoint_id", "endpoint_id"):
        endpoint_id = str(metadata.get(key) or "").strip()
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


def sip_servers(hass: HomeAssistant) -> list[object]:
    """Return every signaling endpoint that may own an inbound dialog."""
    servers: list[object] = []
    endpoint = sip_endpoint_manager(hass)
    if endpoint is not None:
        servers.append(endpoint)
    for trunk in sip_trunks(hass).values():
        trunk_endpoint = getattr(trunk, "inbound_endpoint", None)
        if trunk_endpoint is not None:
            servers.append(trunk_endpoint)
    return servers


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
    """Send a final response through the endpoint owning ``call_id``."""
    if media_contract is not None and answer_sdp:
        from .sip_server_state import answered_media_contract
        media_contract = answered_media_contract(media_contract, answer_sdp)
    calls = call_projection(hass)
    if 200 <= int(status) < 300:
        session_id = calls.resolve_session_id(call_id) if calls is not None else ""
        session = calls.sessions.get(session_id) if calls is not None else None
        if (
            session is None
            or expected_generation is None
            or session.generation != expected_generation
            or not session.answer_committed
        ):
            _LOGGER.error(
                "Rejected unowned SIP answer call_id=%s generation=%s",
                call_id,
                expected_generation,
            )
            return False
    if 200 <= int(status) < 300 and not (
        connected_identity_name and connected_identity_user
    ):
        resolved_name, resolved_user = _connected_identity_for_call(hass, call_id)
        connected_identity_name = connected_identity_name or resolved_name
        connected_identity_user = connected_identity_user or resolved_user
    for server in sip_servers(hass):
        send = getattr(server, "send_final_response", None)
        if callable(send) and send(
            call_id,
            status,
            reason,
            answer_sdp=answer_sdp,
            decline_reason=decline_reason,
            connected_identity_name=connected_identity_name,
            connected_identity_user=connected_identity_user,
            media_contract=media_contract,
        ):
            return True
    return False


def send_bye(hass: HomeAssistant, call_id: str = "") -> bool:
    """Send BYE through the endpoint owning ``call_id``."""
    for server in sip_servers(hass):
        send_bye_for_dialog = getattr(server, "send_bye", None)
        if callable(send_bye_for_dialog) and send_bye_for_dialog(call_id):
            return True
    return False


async def async_signal_termination(
    hass: HomeAssistant,
    call_id: str,
    intent: TerminationIntent,
) -> None:
    """Perform the one SIP terminal action selected by the call owner."""

    disposition = intent.sip_disposition
    if disposition is SipTerminationDisposition.NONE:
        return
    calls = call_projection(hass)
    session = calls.get_session(call_id) if calls is not None else None
    if session is not None and call_id in session.retired_signaling_ids:
        # The public conversation survives its original wire dialog. Its
        # retained legs and detached REFER resource own their own signaling.
        return
    if disposition in {SipTerminationDisposition.AUTO, SipTerminationDisposition.BYE}:
        for server in sip_servers(hass):
            async_send = getattr(server, "async_send_bye", None)
            if callable(async_send):
                if await async_send(call_id):
                    return
                continue
            send = getattr(server, "send_bye", None)
            if callable(send) and send(call_id):
                return
        if disposition is SipTerminationDisposition.BYE:
            return
    if disposition is SipTerminationDisposition.CANCEL:
        # Outbound client legs own CANCEL and are closed by their leg closer.
        return
    status, reason, _, _ = sip_failure_response(intent.reason)
    if intent.response_status:
        status = intent.response_status
    reason = intent.response_reason or reason
    send_final_response(
        hass,
        call_id,
        status,
        reason,
        decline_reason=intent.reason,
    )


def uri_transport(uri) -> str:
    """Return the SIP signaling transport declared by a parsed URI."""
    for key, value in getattr(uri, "params", ()) or ():
        if str(key).lower() == "transport" and str(value or "").lower() in {
            "tcp",
            "tls",
            "udp",
        }:
            return str(value).upper()
    return "TLS" if str(getattr(uri, "scheme", "sip")).lower() == "sips" else "UDP"


def select_registered_outbound_flow(hass, uri, *, entry=None, peer=None):
    """Rejoin the selected physical Contact with its registrar-owned lifetime."""
    username = str(getattr(entry, "id", "") or getattr(peer, "sip_uri_user", ""))
    registrar = sip_registrar(hass)
    if not username or uri_transport(uri).upper() != "UDP" or registrar is None:
        return None
    return registrar.select_outbound_flow(username, uri, allow_ordinary=True)


def enable_reused_signaling_flow(
    hass: HomeAssistant,
    client,
    uri,
    *,
    target: str,
    default_sip_port: int,
    selected_flow=None,
) -> bool:
    """Use a selected authenticated UDP flow or the existing TCP connection.

    Registered Contacts retain their authenticated UDP transport. Ordinary
    Contacts keep standard dialog routing; only RFC 5626 fixes the next hop.

    A registered endpoint behind NAT commonly advertises an unreachable
    Contact.  The registrar therefore normalizes TCP contacts to the observed
    source flow.  Keep the failure path observable: falling back to a new TCP
    connection is valid for an ordinary URI, but is the main interoperability
    clue when a registered door station never sees HA's outbound INVITE.
    """
    transport = uri_transport(uri).upper()
    if transport == "UDP":
        if selected_flow is None:
            return False
        registrar = sip_registrar(hass)
        binding = registrar.resolve_outbound_flow(selected_flow) if registrar is selected_flow.registrar else None
        if binding is None or binding.contact_uri != str(uri):
            raise ConnectionError("Selected SIP outbound binding is no longer current")
        manager = sip_endpoint_manager(hass)
        server = getattr(getattr(manager, "udp_server", None), "endpoint", None)
        if server is None:
            raise ConnectionError("Selected SIP outbound listener is not running")
        if server.transport is None:
            raise ConnectionError("Selected SIP outbound UDP socket is unavailable")
        address = ((binding.source_host, binding.source_port) if selected_flow.outbound
                   else (uri.host, int(uri.port or default_sip_port)))

        def flow_active():
            # REGISTER expiry/rebind does not rewrite an existing dialog.
            return (sip_registrar(hass) is registrar and sip_endpoint_manager(hass) is manager
                and getattr(getattr(manager, "udp_server", None), "endpoint", None) is server)

        reuse = server.open_reused_dialog(address, client.dialog_ids.call_id, flow_active=flow_active,
            routed=not selected_flow.outbound)
        if reuse is None:
            raise ConnectionError("Selected SIP outbound dialog could not acquire its flow")
        send, responses = reuse
        client.use_reused_signaling_flow(send=send, responses=responses,
            close=lambda: server.close_reused_dialog(address, client.dialog_ids.call_id, queue=responses),
            udp_next_hop=address if selected_flow.outbound else None,
            udp_send_to=send if not selected_flow.outbound else None,
            registered_udp_transport=True)
        client.local_sip_port = int(server.transport.get_extra_info("sockname")[1])
        client.bind_signaling_usage = lambda usage_id: server.bind_reused_usage(address,
            client.dialog_ids.call_id, usage_id)
        return True
    if selected_flow is not None:
        raise ConnectionError("Selected SIP outbound binding requires UDP")
    if transport != "TCP":
        return False
    endpoint = sip_endpoint_manager(hass)
    tcp_server = getattr(endpoint, "tcp_server", None)
    if tcp_server is None:
        _LOGGER.debug(
            "SIP TCP flow reuse unavailable for %s: listener is not running",
            target,
        )
        return False
    remote_addr = (uri.host, int(uri.port or default_sip_port))
    reuse = tcp_server.open_reused_dialog(remote_addr, client.dialog_ids.call_id)
    if reuse is None:
        _LOGGER.debug(
            "SIP TCP flow reuse unavailable for %s: no live registered flow "
            "at %s:%s; the client may open a new connection",
            target,
            remote_addr[0],
            remote_addr[1],
        )
        return False
    send, responses = reuse
    client.use_reused_tcp_connection(
        send=send,
        responses=responses,
        close=lambda addr=remote_addr, call_id=client.dialog_ids.call_id: (
            tcp_server.close_reused_dialog(addr, call_id)
        ),
    )
    bind_usage = getattr(tcp_server, "bind_reused_usage", None)
    if bind_usage is not None:
        call_id = client.dialog_ids.call_id
        client.bind_signaling_usage = lambda usage_id: bind_usage(remote_addr, call_id, usage_id)
    _LOGGER.info(
        "SIP TCP connection reuse enabled for %s via %s:%s",
        target,
        remote_addr[0],
        remote_addr[1],
    )
    return True


enable_reused_tcp_connection = enable_reused_signaling_flow


def configure_local_contact(hass: HomeAssistant, client) -> None:
    """Publish the HA user agent's stable Contact before opening its call leg."""
    from .core import sip
    registry = call_projection(hass)
    manager = sip_endpoint_manager(hass)
    application = registry.component("sip_application") if registry is not None else None
    if manager is None or application is None or not application.gruu_id:
        return
    client.local_contact_uri = str(sip.SipUri(client.local_uri_user, manager.local_ip, manager.port,
        params=(("transport", client.signaling_transport.lower()), ("gr", application.gruu_id))))
    client.resolve_local_target = application.resolve_local_target
    client.retain_signaling = application.retain_signaling
    client.observe_event_owner = application.observe_event_owner
    client.release_event_owner = application.release_event_owner
    client.archive_responses = application.archive_responses
    application.observe_event_owner(client)
