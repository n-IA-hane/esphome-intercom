# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Select one outbound caller independently of credentials, Contact and routing.

The selected identity is carried in the standard SIP From header. An admitted
trunk originator can be preserved, but arbitrary incoming identity headers are
never copied. Authentication remains the responsibility of the trunk client.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from ...core import sip
from ...pbx.account.identity import identity_text
from ...pbx.plan.inbound_numbers import owns_number


CALLER_ID_POLICIES = ("trunk", "direct", "caller", "account")


def normalized_outbound_identity_config(data: Mapping) -> dict:
    """Keep the former trunk identity policy until an administrator changes it."""
    policy = identity_text(data.get("trunk_caller_id_policy") or "trunk", "caller ID policy").lower()
    if policy not in CALLER_ID_POLICIES:
        raise ValueError("Invalid trunk caller ID policy")
    return {
        "trunk_caller_id_policy": policy,
        "trunk_caller_id": identity_text(data.get("trunk_caller_id", ""), "trunk caller ID", user=True),
        "trunk_caller_name": identity_text(data.get("trunk_caller_name", ""), "trunk caller name"),
    }


@dataclass(frozen=True, slots=True)
class CallerIdentity:
    """The logical identity for one SIP leg, with no resource ownership."""

    user: str
    name: str
    uri: str
    # A forced presentation stays with this leg when a transfer retains it.
    fixed: bool = False


def resolve_trunk_caller(
    config: Mapping,
    *,
    caller_user: str,
    caller_name: str,
    caller_uri: str = "",
    account_username: str = "",
    outbound_caller_id: str = "",
    outbound_caller_name: str = "",
) -> CallerIdentity:
    """Apply the trunk choice once; an account's public number is optional.

    ``caller_uri`` belongs only to a caller admitted as an incoming trunk.
    Local accounts are selected by their authenticated canonical username.
    The ``account`` mode deliberately ignores the account's public number so
    an inter-PBX extension remains callable in the private numbering plan.
    The ``direct`` mode shows an account's number only when this line owns it.
    Everyone else, including a forwarded outside caller, shows the line.
    """
    policy = normalized_outbound_identity_config(config)
    mode = policy["trunk_caller_id_policy"]
    if mode == "direct" and not caller_uri and owns_number(config, outbound_caller_id):
        user, name = outbound_caller_id, outbound_caller_name or caller_name or outbound_caller_id
    elif mode in {"trunk", "direct"}:
        user = str(policy["trunk_caller_id"] or config.get("trunk_username") or caller_user).strip()
        name = policy["trunk_caller_name"] or user
    elif caller_uri:
        uri = sip.parse_sip_uri(caller_uri)
        return CallerIdentity(uri.user, caller_name or uri.user, str(uri))
    else:
        user = account_username or caller_user
        name = caller_name or user
        if mode == "caller":
            user = outbound_caller_id or user
            name = outbound_caller_name or name
    domain = str(config.get("trunk_domain") or config.get("trunk_server") or "").strip()
    # The client's reachable Contact is the fallback only for incomplete legacy
    # static-line configurations. It is never built from a public caller number.
    uri = str(sip.SipUri(user, domain)) if user and domain else ""
    return CallerIdentity(user, name, uri, fixed=mode in {"trunk", "direct"})
