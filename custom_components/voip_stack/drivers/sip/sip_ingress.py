# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authenticate and classify the source of an incoming SIP dialog."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ...core.sip import SipMessage, SipUri, call_info_icon, make_tag
from .caller_icons import WITHHELD as _WITHHELD, icon_identity
from .sip_server_state import IconUpdates
from ...core.sip_auth import parse_digest_challenge
from ...pbx.account.identity import normalize_roster_key
from ...pbx.call.phases import LegPhase
from . import calls as sip_calls
from .inbound_identity import apply_inbound_identity
from .sip_listener_request import SipRequestResult
from .sip_registrar import REALM
from .trunk_identity import authenticated_inbound_trunk, identify_inbound_trunk, trunk_inbound_source_available

if TYPE_CHECKING:
    from ...pbx.account.endpoint_registry import EndpointRegistry
    from ...pbx.account.phone_endpoint import PhoneEndpoint
    from ...pbx.call.session import CallLeg, CallSession
    from ...pbx.runtime.registry import CallRegistry
    from .sip_server_state import SipInitialInvite, SipInvite
    from .sip_registrar import SipRegistrar
    from .sip_trunk import SipTrunkClient


def owned_local_call_source(
    invite: SipInitialInvite,
    calls: CallRegistry,
    endpoints: EndpointRegistry,
    *,
    document_for: Callable[[CallSession, str], CallLeg | None],
    listener_hosts: set[str] | frozenset[str],
    listener_port: int,
) -> PhoneEndpoint | None:
    """Return the current HA source only when its actual SIP client owns the leg."""
    if invite.received_via_trunk:
        return None
    client = sip_calls.sip_client_for(calls, invite.call_id)
    session = calls.get_session(invite.call_id)
    if (client is None or session is None or not session.live
            or session.routing_origin.inbound_trunk_id):
        return None
    identity = str(session.participants.source_endpoint_id or "")
    leg = sip_calls.client_leg_for(calls, client, call_id=session.call_id)
    browser = document_for(session, identity)
    source = endpoints.get(identity) if identity else None
    if (source is not None and source.supports_ha_client and source.active_call_id == session.call_id
            and session.endpoint_claims.get(identity) == "source"
            and browser is not None
            and browser.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            and leg is not None and leg.dialog is client
            and leg.phase not in {LegPhase.CLOSING, LegPhase.CLOSED}
            and calls.get_session(session.call_id, generation=session.generation) is session
            and client.matches_local_invite_source(
                invite, listener_hosts=listener_hosts, listener_port=listener_port,
            )):
        return source
    return None


def classify_trunk_invite[Invite: (SipInitialInvite, SipInvite)](
    invite: Invite, *, enabled: bool, trunk: SipTrunkClient | None,
    trunks: Mapping[str, SipTrunkClient] | None = None,
) -> Invite:
    """Apply the authoritative trunk source classification."""

    if trunks is not None:
        lines = [value for key, value in invite.request_uri.params if key.casefold() == "line"]
        if len(lines) > 1 or lines and not lines[0]:
            raise ValueError("Invalid Contact line on incoming SIP request")
        identity = identify_inbound_trunk(
            trunks, invite.source_host, invite.source_port, invite.signaling_transport,
            flow_trunk_id=invite.trunk_id if invite.received_via_trunk else "",
            contact_line=str(lines[0]) if lines else "",
        ) if enabled else ""
        return replace(invite, received_via_trunk=bool(identity), trunk_id=identity)
    trusted = False
    if enabled and trunk_inbound_source_available(trunk):
        if invite.received_via_trunk:
            trusted = True
        else:
            accepts_source = getattr(trunk, "accepts_inbound_source", None)
            trusted = bool(
                callable(accepts_source)
                and accepts_source(
                    invite.source_host,
                    invite.source_port,
                    invite.signaling_transport,
                )
            )
    if invite.received_via_trunk == trusted:
        return invite
    return replace(invite, received_via_trunk=trusted)


def authorize_initial_invite(
    request: SipMessage, invite: SipInitialInvite, addr: tuple[str, int], transport: str,
    *, registrar: SipRegistrar, configs: Mapping[str, Mapping[str, Any]], trunks: Mapping[str, SipTrunkClient],
    classify: Callable[[SipInitialInvite], SipInitialInvite],
    owned_source: Callable[[SipInitialInvite], PhoneEndpoint | None],
    account_endpoint: Callable[[str], PhoneEndpoint | None],
) -> SipInitialInvite | SipRequestResult:
    """Bind the initial transaction to its proven registrar, trunk or local participant."""
    auth = parse_digest_challenge(request.header("Authorization"))
    local_digest = auth.get("realm") == REALM
    try:
        classified = classify(invite)
    except ValueError:
        if invite.received_via_trunk:
            return SipRequestResult(403, "Invalid trunk source", to_tag=make_tag())
        classified = None
    if (invite.received_via_trunk and configs.get(invite.trunk_id, {}).get("trunk_local_port")
            and (local_digest or classified is None or not classified.received_via_trunk)):
        # A dedicated provider socket cannot become another phone listener.
        return SipRequestResult(403, "Invalid trunk source", to_tag=make_tag())
    # A bound peer proves its account before source-address or owned-flow
    # trust can admit its presented caller. A shared NAT address is not the
    # peer account, and an explicit local Digest attempt cannot be ignored.
    bound_source = any(
        configs.get(identity, {}).get("trunk_inbound_account")
        and (identity == invite.trunk_id if invite.received_via_trunk else
             client.accepts_inbound_source(invite.source_host, invite.source_port, transport))
        for identity, client in trunks.items()
    )
    if (classified is not None and invite.received_via_trunk and classified.received_via_trunk
            and not local_digest and not bound_source):
        return classified

    source = owned_source(invite)
    if source is not None:
        return replace(invite, identified_source_endpoint_id=source.endpoint_id,
                       caller_route=source.username or source.name)

    if classified is not None and classified.received_via_trunk:
        if not local_digest and not bound_source:
            # A live phone flow on the shared listener takes precedence over
            # address-only trunk trust. It requires Digest, never grants access.
            # A multi-line device can share a flow between several accounts.
            registered = registrar.enabled and (
                registrar.account_for_source(addr, transport) is not None
                or (invite.caller_uri is not None and registrar.registration_matches_source(
                    invite.caller_uri.user, addr[0], addr[1], transport)))
            if not registered:
                return classified
    elif classified is None and not bound_source:
        # A shared signaling address cannot choose a provider. An account
        # on that address can still prove its own identity using Digest.
        claimed = registrar.accounts.get(str(auth.get("username") or
            (invite.caller_uri.user if invite.caller_uri else "")).casefold())
        if not registrar.enabled or claimed is None or not claimed.enabled:
            return SipRequestResult(403, "Ambiguous trunk source", to_tag=make_tag())
    if (refused := registrar.refusal(
            auth.get("username", "") if request.header("Authorization") else None, addr, transport)) is not None:
        return SipRequestResult(refused.status, refused.reason, headers=refused.headers, to_tag=make_tag())
    account, challenge, tag = registrar.authorize_invite(request, addr, transport)
    if account is None:
        if not challenge and (refused := registrar.refusal("", addr, transport)) is not None:
            return SipRequestResult(refused.status, refused.reason, headers=refused.headers, to_tag=tag)
        return SipRequestResult(401, "Unauthorized", headers=(("WWW-Authenticate", challenge),), to_tag=tag)
    try:
        peer_trunk = authenticated_inbound_trunk(configs, account.username)
    except ValueError:
        return SipRequestResult(403, "Invalid incoming trunk account", to_tag=make_tag())
    if peer_trunk:
        if invite.caller_uri is None:
            return SipRequestResult(403, "Forbidden", to_tag=make_tag())
        return replace(invite, received_via_trunk=True, trunk_id=peer_trunk,
                       identified_source_endpoint_id="", authenticated_username=account.username,
                       caller_route=invite.caller_uri.user)
    source = account_endpoint(account.username)
    if (invite.caller_uri is None or invite.caller_uri.user.casefold() != account.username.casefold()
            or (source is None and not registrar.registered_contacts(account.username))):
        return SipRequestResult(403, "Forbidden", to_tag=make_tag())
    return replace(invite, received_via_trunk=False, trunk_id="",
                   identified_source_endpoint_id=source.endpoint_id if source is not None else "",
                   authenticated_username=account.username, caller_route=account.username)



def apply_caller_identity(
    request: SipMessage, classified: SipInitialInvite, *,
    trunk_config: Callable[[str], dict[str, Any]], display_name: Callable[[str, str], str],
    icon_allowed: Callable[[str], bool] | None = None,
) -> SipInitialInvite:
    """Resolve an admitted identity while honoring the peer's SIP privacy headers."""
    if classified.received_via_trunk:
        config = trunk_config(classified.trunk_id)
        classified = apply_inbound_identity(classified, config, request)
    elif not (classified.identified_source_endpoint_id or classified.authenticated_username):
        return classified

    user = classified.caller_number
    display = classified.caller_name
    if (user.casefold() in _WITHHELD
            or (classified.caller_uri and classified.caller_uri.host.casefold() == "anonymous.invalid")
            or any(value.strip().casefold() not in {"", "none"} for value in request.header_values("Privacy"))):
        if classified.received_via_trunk:
            # Retain the source fields on the admitted request for the transaction.
            # All subsequent presentations and forwarded legs use the private identity.
            label = classified.caller if classified.caller.casefold() in _WITHHELD else "Anonymous"
            return replace(classified, caller=label, caller_uri=SipUri("anonymous", "anonymous.invalid"),
                           caller_route="anonymous", icon_updates=IconUpdates(withheld=True))
        return replace(classified, icon_updates=IconUpdates(withheld=True))
    # For local users admission alone does not establish a registered phone.
    # incoming_contact already matched the authenticated account, flow and Contact.
    account = classified.authenticated_username.casefold()
    contact = classified.offer_contact
    local_phone = (account and classified.identified_source_endpoint_id
                   and user.casefold() == account and contact is not None
                   and contact.account_username.casefold() == account and len(contact.contact_leases) == 1
                   and contact.contact_leases[0].account_username.casefold() == account)
    if classified.received_via_trunk or local_phone:
        if user and icon_identity(request, "From"):
            classified = replace(classified, caller_icon_uri=call_info_icon(request, allowed=icon_allowed),
                                 icon_updates=IconUpdates(allowed=icon_allowed))
        else:
            classified = replace(classified, icon_updates=IconUpdates(withheld=True))
    number_key = normalize_roster_key(user)
    # Resolve a trunk's admitted number, never a provider-supplied label.
    # An authenticated local account still owns its explicit display name.
    if not number_key or (display and not (
        number_key.isdecimal() and (classified.received_via_trunk
                                    or normalize_roster_key(display) == number_key)
    )):
        return classified
    name = display_name(classified.identified_source_endpoint_id, user)
    return replace(classified, caller=name) if name else classified
