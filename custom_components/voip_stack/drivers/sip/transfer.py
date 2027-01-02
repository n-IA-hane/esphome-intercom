# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""REFER ingress, dialog authorization and wire outcome translation.

The PBX transfers canonical participants. Only a genuinely remote Replaces
target delegates a REFER to a peer; that boundary retains the origin policy
which would otherwise be lost by the peer's new call.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import calls as sip_calls

from ...core import sip
from ...core.sip_transfer import SipTransferResult
from .listener_address import is_local_listener_uri
from ...pbx.call.leg_driver import DriverCapability
from ...pbx.bridge.participation import select_participant
from ...pbx.call.causes import TerminalReason
from ...pbx.transfer import TransferOutcome, attended_transfer, blind_transfer
from ...pbx.plan.roster import find_entry
from ...pbx.plan.routing import RouteAction
from ...pbx.plan.router import resolve_ha_router
if TYPE_CHECKING:
    from ...pbx.plan.roster import RosterEntry
    from ...pbx.transfer import BlindTransferRouting
    from .sip_listener import SipUdpEndpoint
    from .sip_endpoint import SipEndpointManager


@dataclass(frozen=True, slots=True)
class SipTransferPorts:
    """Signaling owners and permissions supplied for this REFER."""

    servers: Sequence[SipEndpointManager | SipUdpEndpoint]
    listener_address: tuple[str, int] | None
    routing: BlindTransferRouting | None
    restricted: Callable[[str, str], bool]
    is_trunk_uri: Callable[[str], bool]
    directory: Callable[[], Sequence[RosterEntry]]


_CAUSE_STATUS = {
    TerminalReason.NOT_FOUND: 481,
    TerminalReason.BUSY: 486,
    TerminalReason.DND: 486,
    TerminalReason.DECLINED: 603,
    TerminalReason.CANCELLED: 487,
    TerminalReason.FORBIDDEN: 403,
    TerminalReason.INVALID_INPUT: 400,
    TerminalReason.AMBIGUOUS_DESTINATION: 485,
    TerminalReason.MEDIA_INCOMPATIBLE: 488,
    TerminalReason.TIMEOUT: 408,
    TerminalReason.UNAVAILABLE: 480,
}


def transfer_result(outcome: TransferOutcome) -> SipTransferResult:
    """Preserve the existing public service envelope at the HA/wire boundary."""
    if outcome.accepted:
        return SipTransferResult(True, 200, "transferred", retained_call=True)
    return SipTransferResult(False, _CAUSE_STATUS.get(outcome.cause, 503),
        outcome.detail or outcome.cause.value)


def dialed_target(listener_address: tuple[str, int] | None, target_uri: str) -> str:
    """Decode only SIP addressing; Plan owns all destination precedence."""
    uri = sip.parse_sip_uri(target_uri)
    if listener_address is not None and is_local_listener_uri(
        uri, local_ip=listener_address[0], sip_port=listener_address[1],
    ):
        return uri.user
    return str(uri)


def external_transfer_denied(ports: SipTransferPorts, call_id, target, remote_uri, local_uri=""):
    """Restrict an actual delegated REFER, which cannot carry local authority."""
    if not ports.restricted(call_id, ""):
        return False
    uri = sip.parse_sip_uri(target.uri)
    if ports.is_trunk_uri(target.uri):
        return ports.restricted(call_id, uri.user)
    entries = ports.directory()
    local = sip.parse_sip_uri(local_uri) if local_uri else None
    local_target = bool(local and sip.sip_endpoints_equal(uri.host, uri.port, local.host, local.port))
    if local_target:
        route = resolve_ha_router(uri.user, entries, trunk_ready=True)
        if route.action is RouteAction.TRUNK:
            return ports.restricted(call_id, route.target)
        # A delegated REFER loses the original caller's policy. An unresolved
        # PBX alias can be dialable by the peer through another named line.
        if route.action in {RouteAction.GROUP, RouteAction.REJECT} or route.action.is_local_application:
            return True
        return ports.is_trunk_uri(route.sip_uri) and ports.restricted(
            call_id, sip.parse_sip_uri(route.sip_uri).user)
    if not ports.is_trunk_uri(remote_uri):
        return False
    entry = find_entry(entries, uri.user)
    if entry is not None:
        known = sip.parse_sip_uri(entry.sip_uri) if entry.sip_uri else None
        if known is not None and sip.sip_endpoints_equal(uri.host, uri.port, known.host, known.port):
            return False
        if entry.address and sip.sip_endpoints_equal(uri.host, uri.port, entry.address, entry.port):
            return False
    return True


def leaves_directory(ports: SipTransferPorts, destination: str) -> bool:
    """Tell whether a target is anything but a known phone, service or direct contact."""
    route = resolve_ha_router(destination, ports.directory(), trunk_ready=True)
    return (route.action is RouteAction.TRUNK or route.entry is None
            or bool(route.sip_uri and ports.is_trunk_uri(route.sip_uri)))


def referring_participant(registry, session, call_id, source_client=None):
    """Translate the exact UAC/UAS protocol identity once at ingress."""
    if source_client is not None:
        leg = sip_calls.client_leg_for(registry, source_client, call_id=session.call_id)
        if leg is None:
            raise RuntimeError("The referring SIP leg no longer belongs to the call")
        return select_participant(session, leg_id=leg.leg_id)
    matches = tuple(leg for leg in session.legs.values()
        if call_id in {leg.sip_call_id, leg.leg_id})
    if len(matches) != 1:
        raise RuntimeError("The referring SIP dialog is no longer unique")
    return select_participant(session, leg_id=matches[0].leg_id)


def consultation_for_replaces(registry, servers, replaces):
    """Resolve an owned dialog only after checking its exact RFC 3891 tags."""
    from .replaces import ReplacementRejected, matching_invite

    consultation = registry.control_session(replaces.call_id)
    if consultation is None:
        if registry.absorbed_into_call_id(replaces.call_id):
            raise ReplacementRejected(481)
        return None
    if not consultation.live or replaces.call_id in consultation.retired_signaling_ids:
        raise ReplacementRejected(481)
    client = sip_calls.sip_client_for(registry, replaces.call_id)
    if client is not None:
        ids = client.dialog_ids
        if (replaces.to_tag, replaces.from_tag) != (ids.local_tag, ids.remote_tag):
            raise ReplacementRejected(481)
        if client.dialog is None or replaces.early_only:
            raise ReplacementRejected(486)
    elif matching_invite(registry, servers, replaces) is None:
        raise ReplacementRejected(481)
    elif replaces.early_only:
        raise ReplacementRejected(486)
    return consultation


async def _delegate_remote_replaces(ports, session, operator, target):
    if not session.routing_permissions.permits_replacement():
        return SipTransferResult(False, 403, "destination_not_allowed")
    retained = select_participant(session, peer_of=operator.leg_id)
    if operator.trunk_id and retained.trunk_id:
        # The far end of one line must not make the other line place a call.
        return SipTransferResult(False, 403, "destination_not_allowed")
    driver = retained.driver
    if DriverCapability.REFER not in driver.capabilities:
        return SipTransferResult(False, 488, "remote_replacement_unsupported")
    control = driver.signaling_control()
    remote_uri = (str(control.dialog.caller_uri) if control.server is not None
        else control.dialog.remote_uri)
    local_uri = (control.server.local_uri_for_call(control.wire_id) if control.server is not None
        else control.dialog.local_uri)
    if external_transfer_denied(ports, session.call_id, target, remote_uri, local_uri):
        return SipTransferResult(False, 403, "external_calls_disabled")
    return await control.refer(target)


async def async_transfer_target(registry, ports: SipTransferPorts, call_id, target, *, source_client=None):
    """Admit REFER then invoke the same blind/attended operations as HA."""
    from .replaces import ReplacementRejected

    session = registry.control_session(call_id) if registry is not None else None
    if session is None or not session.live:
        return SipTransferResult(False, 481, "call_not_found")
    try:
        operator = referring_participant(registry, session, call_id, source_client)
    except RuntimeError:
        return SipTransferResult(False, 481, "referring_participant_not_found")
    # A queue, mailbox or assistant owns this caller until a peer has
    # actually answered. Ringing candidates are not transferable parties.
    if session.control.application is not None:
        return SipTransferResult(False, 403, "transfer_not_allowed")
    transaction = asyncio.current_task()
    if target.replaces is not None:
        try:
            consultation = consultation_for_replaces(registry, ports.servers, target.replaces)
        except ReplacementRejected as error:
            return SipTransferResult(False, error.status, "replacement_rejected")
        if consultation is None:
            return await _delegate_remote_replaces(ports, session, operator, target)
        if consultation is session or consultation.control.application is not None or not operator.endpoint_id:
            return SipTransferResult(False, 403, "replacement_rejected")
        try:
            consultation_operator = select_participant(consultation, endpoint_id=operator.endpoint_id)
        except RuntimeError:
            return SipTransferResult(False, 403, "replacement_rejected")
        outcome = await attended_transfer(session, operator, consultation,
            consultation_operator=consultation_operator, transaction=transaction)
    else:
        destination = dialed_target(ports.listener_address, target.uri)
        if operator.trunk_id and leaves_directory(ports, destination):
            # The far end of a line may move the call between our phones.
            # It never gets to place a paid call on our account. The phone that
            # answers keeps its own rights, so nothing is stored on its leg.
            outcome = TransferOutcome(False, TerminalReason.FORBIDDEN, detail="destination_not_allowed")
        else:
            outcome = await blind_transfer(session, operator, destination,
                routing=ports.routing, selection=operator.selection, transaction=transaction)
        if not outcome.accepted and session.live and session.legs.get(operator.leg_id) is operator:
            # BYE has been acknowledged. Its cleanup already waits on this REFER.
            # If the operator stayed, the existing conversation resumes instead.
            left = (source_client.dialog is None if source_client is not None else any(
                server.refer_operation_for(call_id) is transaction and server.dialog_key(call_id) is None
                for server in ports.servers))
            if left:
                from ...pbx.bridge.conversation_wait import failed_transfer
                await failed_transfer(session, operator)
    return transfer_result(outcome)
