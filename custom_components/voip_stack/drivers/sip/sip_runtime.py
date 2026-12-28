# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Signal current dialogs and bind registered flows to their exact SIP owners."""

from __future__ import annotations

from collections.abc import Callable, Sequence
import logging
from typing import TYPE_CHECKING

from ...core import sip

if TYPE_CHECKING:
    from ...pbx.runtime.registry import CallRegistry
    from .event_methods import SipApplicationMethods
    from .sip_client import SipCallClient
    from .sip_endpoint import SipEndpointManager
    from .sip_listener import SipUdpEndpoint
    from .sip_registrar import SipRegistrar

_LOGGER = logging.getLogger(__name__)


def send_final_response(
    calls: CallRegistry | None,
    servers: Sequence[SipEndpointManager | SipUdpEndpoint],
    connected_identity: Callable[[str], tuple[str, str]],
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
        resolved_name, resolved_user = connected_identity(call_id)
        connected_identity_name = connected_identity_name or resolved_name
        connected_identity_user = connected_identity_user or resolved_user
    for server in servers:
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


def send_bye(servers: Sequence[SipEndpointManager | SipUdpEndpoint], call_id: str = "") -> bool:
    """Send BYE through the endpoint owning ``call_id``."""
    for server in servers:
        send_bye_for_dialog = getattr(server, "send_bye", None)
        if callable(send_bye_for_dialog) and send_bye_for_dialog(call_id):
            return True
    return False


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


def select_registered_outbound_flow(registrar, uri, *, entry=None, peer=None):
    """Rejoin the selected physical Contact with its registrar-owned lifetime."""
    catalog = entry.sip_contacts if entry is not None else None
    username = catalog.account_username if catalog is not None else str(getattr(peer, "sip_uri_user", ""))
    contact = catalog.primary if catalog is not None else None
    if contact is not None and contact.lease is not None and str(uri) == str(contact.uri):
        lease = contact.lease
        if registrar is None or not any(
            row.capability_generation == lease.generation and row.contact_uri == lease.uri
            for row in registrar.registered_contacts(lease.account_username)
        ):
            raise ConnectionError("The selected SIP Contact registration has changed")
    if not username or uri_transport(uri).upper() != "UDP" or registrar is None:
        return None
    return registrar.select_outbound_flow(username, uri, allow_ordinary=True)


def enable_reused_signaling_flow(
    registry_owner: Callable[[], SipRegistrar | None],
    manager_owner: Callable[[], SipEndpointManager | None],
    client,
    uri,
    *,
    target: str,
    default_sip_port: int,
    selected_flow=None,
) -> bool:
    """Use a selected authenticated UDP flow or the existing TCP connection.

    RFC 5626 pins the flow. For ordinary UDP, retain the REGISTER translation
    only for a direct dialog target that repeats the advertised endpoint.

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
        registrar = registry_owner()
        binding = registrar.resolve_outbound_flow(selected_flow) if registrar is selected_flow.registrar else None
        if binding is None or binding.contact_uri != str(uri):
            raise ConnectionError("Selected SIP outbound binding is no longer current")
        manager = manager_owner()
        server = getattr(getattr(manager, "udp_server", None), "endpoint", None)
        if server is None:
            raise ConnectionError("Selected SIP outbound listener is not running")
        address = ((binding.source_host, binding.source_port) if selected_flow.outbound
                   else (uri.host, int(uri.port or default_sip_port)))
        alias = None
        if (not selected_flow.outbound and binding.advertised_contact_uri
                and binding.advertised_contact_uri != binding.contact_uri):
            advertised = sip.parse_sip_uri(binding.advertised_contact_uri)
            if uri_transport(advertised) == "UDP" and not sip.sip_endpoints_equal(
                    advertised.host, advertised.port, *address):
                alias = (advertised, uri)

        udp_transport = server.transport_for_peer(address)
        if udp_transport is None:
            raise ConnectionError("Selected SIP outbound UDP socket is unavailable")

        def flow_active():
            # REGISTER expiry/rebind does not rewrite an existing dialog.
            return (registry_owner() is registrar and manager_owner() is manager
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
            udp_contact_alias=alias,
            registered_udp_transport=True)
        client.local_sip_port = int(udp_transport.get_extra_info("sockname")[1])
        client.bind_signaling_usage = lambda usage_id: server.bind_reused_usage(address,
            client.dialog_ids.call_id, usage_id)
        return True
    if selected_flow is not None:
        raise ConnectionError("Selected SIP outbound binding requires UDP")
    if transport != "TCP":
        return False
    endpoint = manager_owner()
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
    _LOGGER.debug(
        "SIP TCP connection reuse enabled for %s via %s:%s",
        target,
        remote_addr[0],
        remote_addr[1],
    )
    return True


def configure_local_contact(client: SipCallClient, manager: SipEndpointManager | None,
                            application: SipApplicationMethods) -> None:
    """Make this client borrow the installed event server and its GRUU."""
    client.resolve_local_target = application.resolve_local_target
    client.retain_signaling = application.retain_signaling
    client.observe_event_owner = application.observe_event_owner
    client.release_event_owner = application.release_event_owner
    client.archive_responses = application.archive_responses
    application.observe_event_owner(client)
    if manager is not None and application.gruu_id:
        host = client.advertised_ip if client.advertised_ip != client.local_ip else manager.local_ip
        client.local_contact_uri = str(sip.SipUri(client.local_uri_user, host, manager.port,
            params=(("transport", client.signaling_transport.lower()), ("gr", application.gruu_id))))
