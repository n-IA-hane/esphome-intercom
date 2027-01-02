# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve the established caller account for an outgoing host request."""

from __future__ import annotations

from collections.abc import Mapping

from ...drivers.sip.inbound_identity import identity_fields
from ...drivers.sip.outbound_identity import CallerIdentity, resolve_trunk_caller


def outbound_identity(
    hass,
    config: Mapping,
    *,
    invite=None,
    endpoint=None,
    caller_user: str = "",
    caller_name: str = "",
    source_call_id: str = "",
) -> CallerIdentity:
    """Project existing call/account owners into the pure caller policy."""
    from ..runtime.entry import runtime_data

    runtime = runtime_data(hass)
    caller_uri = ""
    if invite is not None:
        caller_user = invite.routing_caller or caller_user
        caller_name = invite.caller or caller_name
        if invite.received_via_trunk:
            # Its authenticated link account is a transport principal, not the
            # calling extension. Do not replace the admitted remote originator.
            caller_uri = str(getattr(invite, "caller_uri", "") or "")
            if caller_uri:
                # The local address book is not an outgoing caller-ID source.
                caller_name = identity_fields(invite)["caller_name"] or caller_user
            endpoint = None
        elif endpoint is None and runtime is not None:
            endpoint = runtime.endpoints.get(getattr(invite, "identified_source_endpoint_id", ""))
            if endpoint is None and getattr(invite, "authenticated_username", ""):
                endpoint = runtime.endpoints.by_username(invite.authenticated_username)
    source = runtime.sip.get_session(source_call_id) if (
        source_call_id and runtime is not None and runtime.sip is not None) else None
    if source is not None and source.policy.hide_direct_number:
        config = {**config, "trunk_caller_id_policy": "trunk"}
    if endpoint is None and not caller_uri and runtime is not None:
        if source is not None:
            if not source.routing_origin.inbound_trunk_id:
                endpoint = runtime.endpoints.get(source.participants.source_endpoint_id)
        endpoint = endpoint or runtime.endpoints.by_username(caller_user)
    policy = endpoint.policy if endpoint is not None else None
    return resolve_trunk_caller(
        config,
        caller_user=caller_user,
        caller_name=caller_name,
        caller_uri=caller_uri,
        account_username=(endpoint.username or endpoint.sip_uri_user) if endpoint is not None else "",
        outbound_caller_id=policy.outbound_caller_id if policy is not None else "",
        outbound_caller_name=policy.outbound_caller_name if policy is not None else "",
    )
