# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Trunk selection and per-account outbound permissions for the dial plan."""

from __future__ import annotations

from collections.abc import Collection, Mapping
import re
from typing import TYPE_CHECKING

from ..call.origin import CallPermissions

if TYPE_CHECKING:
    from ..call.session import CallSession
    from ..call.registry import CallRegistryOperations


CONF_TRUNK_INBOUND_DEFAULT_TARGET = "trunk_inbound_default_target"


def trunk_default_target(config: Mapping[str, object], *, default: str = "") -> str:
    """Read the selected trunk destination, preserving an explicit empty target."""
    return str(config.get(CONF_TRUNK_INBOUND_DEFAULT_TARGET, default) or "").strip()


def inbound_trunk_destination(config: Mapping[str, object], *, default: str = "HA") -> str:
    """Retain the saved unknown-number decision across older trunk schemas."""
    policy = str(config.get("trunk_inbound_unknown_target") or "fallback").strip()
    if policy not in {"fallback", "reject"}:
        raise ValueError("Invalid legacy trunk unknown-number policy")
    if policy == "reject":
        return ""
    return trunk_default_target(config, default=default)


def outbound_trunk_identity(
    *, requested: str | None, inherited: str, phone_preference: str, default: str
) -> str:
    """Keep the first selected line even when it cannot complete the call."""
    if requested is not None:
        return requested
    return inherited or phone_preference or default


EXTERNAL_CALL_BLOCKED_ENDPOINTS = "external_call_blocked_endpoints"
EXTERNAL_CALL_ALLOWED_NUMBERS = "external_call_allowed_numbers"
_LITERAL_NUMBER = re.compile(r"\+?[0-9]+")


def validate_external_numbers(values: object) -> tuple[str, ...]:
    """Accept individual numbers only. Leading zeros and the plus sign are significant."""
    if not isinstance(values, (tuple, list)) or any(
        not isinstance(value, str) or not _LITERAL_NUMBER.fullmatch(value) for value in values
    ):
        raise ValueError("Expected a list of digits with an optional leading +")
    return tuple(dict.fromkeys(values))


def external_call_denied(
    config: Mapping[str, object], *endpoint_ids: str, session: CallSession | None = None,
    permissions: CallPermissions | None = None, number: str = "",
) -> str:
    """Return a restricted stable phone identity, never match caller display text."""
    blocked = config.get(EXTERNAL_CALL_BLOCKED_ENDPOINTS, ())
    if not isinstance(blocked, Collection):
        raise TypeError("Blocked endpoint identities must be a collection")
    authority = permissions if permissions is not None else CallPermissions.for_session(session)
    exceptions = config.get(EXTERNAL_CALL_ALLOWED_NUMBERS)
    if isinstance(exceptions, Mapping) and number and _LITERAL_NUMBER.fullmatch(number):
        # Exempt only the accounts that explicitly allow this exact destination.
        # Registration-only and every other inherited restriction still apply.
        blocked = tuple(identity for identity in blocked if not (
            isinstance(identity, str) and isinstance(values := exceptions.get(identity), (tuple, list))
            and number in values))
    return authority.denied(tuple(identity for identity in blocked if isinstance(identity, str)), *endpoint_ids)


def registry_external_call_denied(config: Mapping[str, object], calls: CallRegistryOperations | None,
                                  call_id: str, *endpoint_ids: str, number: str = "") -> str:
    """Follow canonical call owners, including source links expressed as legs."""
    if denied := external_call_denied(config, *endpoint_ids, number=number):
        return denied
    seen = set()
    while calls is not None and call_id:
        session_id = calls.resolve_session_id(call_id)
        if session_id in seen:
            break
        seen.add(session_id)
        session = calls.get_session(session_id)
        if session is None:
            break
        if denied := external_call_denied(config, session=session, number=number):
            return denied
        call_id = session.relations.source_call_id
    return ""
