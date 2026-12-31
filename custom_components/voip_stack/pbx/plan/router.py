# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve public PBX dial targets against admitted directory destinations."""

from __future__ import annotations

from collections.abc import Callable
import re

from ..call.causes import TerminalReason

from .directory import DirectoryService, ServiceDestination, media_destination
from .feature_address import parse_person_route
from .routing import RouteAction, RouteReason, TargetClass, CallContext, RouteDecision
from ...core.sip_contacts import explicit_sip_target as to_sip_uri, local_directory_uri
from .roster import RosterEntry, RosterError, duplicate_numeric_extensions, entry_matches_extension, find_entry


_PUBLIC_NUMBER_RE = re.compile(r"^\+?\(?[0-9][0-9 .()/-]{2,}$")
_NUMERIC_RE = re.compile(r"^[0-9][0-9 .()/-]*$")
_TRUNK_SERVICE_CODE_RE = re.compile(r"^[*#][0-9*#]+$")


def classify_target(target: str) -> TargetClass:
    raw = (target or "").strip()
    lower = raw.lower()
    if lower.startswith(("sip:", "sips:")):
        return TargetClass.SIP_URI
    if "@" in raw and raw.split("@", 1)[0].strip() and raw.split("@", 1)[1].strip():
        return TargetClass.NAME_AT_HOST
    if _TRUNK_SERVICE_CODE_RE.fullmatch(raw):
        return TargetClass.TRUNK_SERVICE_CODE
    if _NUMERIC_RE.match(raw):
        return TargetClass.NUMERIC
    return TargetClass.NAME


def looks_public_number(target: str) -> bool:
    return bool(_PUBLIC_NUMBER_RE.match((target or "").strip()))


def trunk_number(target: str) -> str:
    """Drop the spacing people type or paste. A provider expects only the dialed digits."""
    return re.sub(r"[ .()/-]", "", target) if looks_public_number(target) else target


# Raises RosterError when the name matches several destinations.
type ContactLookup = Callable[[str], RosterEntry | None]


def _is_person_name(target: str) -> bool:
    return classify_target(target) is TargetClass.NAME and not looks_public_number(target)


def ha_uri_for(target: str, entries: list[RosterEntry], ha_uri: str = "") -> str:
    gateway = next((entry.sip_address for entry in entries
                    if entry.addressing.local_delivery and entry.enabled and entry.address), None)
    return local_directory_uri(target, gateway, ha_uri)


def resolve_esp_origin(target: str, entries: list[RosterEntry], ha_uri: str) -> RouteDecision:
    target = (target or "").strip()
    target_class = classify_target(target)
    if target_class is TargetClass.SIP_URI:
        return RouteDecision(RouteAction.DIRECT, target=target, sip_uri=to_sip_uri(target), reason=RouteReason.DIRECT_URI)
    if target_class == TargetClass.NUMERIC:
        return RouteDecision(RouteAction.BRIDGE, target=target, sip_uri=ha_uri_for(target, entries, ha_uri), reason=RouteReason.NUMBER_VIA_HA)

    try:
        entry = find_entry(entries, target, include_number=False,
                           literal_only=target_class in {TargetClass.NAME_AT_HOST, TargetClass.TRUNK_SERVICE_CODE})
    except RosterError:
        return RouteDecision(RouteAction.REJECT, target=target,
                             reason=RouteReason.AMBIGUOUS_DESTINATION, source="phonebook")
    if entry is None and target_class is TargetClass.NAME_AT_HOST:
        return RouteDecision(RouteAction.DIRECT, target=target, sip_uri=to_sip_uri(target), reason=RouteReason.DIRECT_URI)
    if entry is None:
        return RouteDecision(RouteAction.BRIDGE, target=target, sip_uri=ha_uri, reason=RouteReason.NAME_VIA_HA)
    if not entry.enabled:
        return RouteDecision(RouteAction.REJECT, target=target, reason=RouteReason.TARGET_DISABLED, entry=entry)
    direct_uri = entry.sip_address.request_uri()
    if direct_uri and not entry.ha_bridge:
        return RouteDecision(RouteAction.DIRECT, target=entry.id, sip_uri=direct_uri, source="phonebook", entry=entry)
    bridge_target = entry.extension or entry.id
    return RouteDecision(RouteAction.BRIDGE, target=bridge_target, sip_uri=ha_uri_for(bridge_target, entries, ha_uri), reason=RouteReason.NAME_VIA_HA, source="phonebook", entry=entry)


def resolve_ha_router(target: str, entries: list[RosterEntry], *, trunk_ready: bool = False,
                      contacts: ContactLookup | None = None) -> RouteDecision:
    """Resolve directory rows first, then the phonebook people visible to this caller."""
    target = (target or "").strip()
    if not target.lower().startswith(("sip:", "sips:")):
        # A selected SIP account is authoritative before display aliases,
        # implicit user@host addresses and PBX service prefixes.
        from .directory_aliases import directory_account_matches
        accounts = directory_account_matches(entries, target)
        if len(accounts) == 1:
            return _route_ha_entry(accounts[0], target, trunk_ready=trunk_ready)
        if len(accounts) > 1:
            return RouteDecision(RouteAction.REJECT, target=target,
                                 reason=RouteReason.AMBIGUOUS_DESTINATION, source="phonebook")
    directory_target = None
    if re.fullmatch(r"contact\+[0-9a-f]{20}", target, re.I):
        from .directory_aliases import contact_dial_target, contact_key_reference
        matches = [entry for entry in entries if contact_key_reference(entry) is not None
                   and contact_dial_target(entry) == target.casefold()]
        if len(matches) != 1:
            return RouteDecision(RouteAction.REJECT, target=target, refusal=TerminalReason.AMBIGUOUS_DESTINATION if matches else TerminalReason.NOT_FOUND,
                                 reason=RouteReason.ROUTE_NOT_FOUND, source="phonebook")
        directory_target = matches[0]
    target_class = classify_target(target)
    if target_class is TargetClass.SIP_URI:
        uri = to_sip_uri(target)
        # Only the complete configured address inherits phonebook policy and access.
        matches = [entry for entry in entries if entry.sip_address.matches_uri(uri)]
        if len(matches) > 1:
            return RouteDecision(RouteAction.REJECT, target=target,
                                 reason=RouteReason.AMBIGUOUS_DESTINATION, source="phonebook")
        if matches:
            return _route_ha_entry(matches[0], target, trunk_ready=trunk_ready)
        return RouteDecision(RouteAction.DIRECT, target=target, sip_uri=to_sip_uri(target), reason=RouteReason.DIRECT_URI)
    try:
        entry = directory_target or find_entry(
            entries, target, literal_only=target_class in {TargetClass.NAME_AT_HOST, TargetClass.TRUNK_SERVICE_CODE},
        )
        if entry is None and contacts is not None and _is_person_name(target):
            entry = contacts(target)
    except RosterError:
        return RouteDecision(RouteAction.REJECT, target=target,
                             reason=(RouteReason.AMBIGUOUS_EXTENSION if target.isdigit()
                                     else RouteReason.AMBIGUOUS_DESTINATION), source="phonebook")
    if entry is None and target_class is TargetClass.NAME_AT_HOST:
        return RouteDecision(RouteAction.DIRECT, target=target, sip_uri=to_sip_uri(target), reason=RouteReason.DIRECT_URI)
    if entry is None and target_class is TargetClass.TRUNK_SERVICE_CODE:
        if trunk_ready:
            return RouteDecision(RouteAction.TRUNK, target=target, source="trunk")
        return RouteDecision(
            RouteAction.REJECT,
            target=target,

            reason=RouteReason.TRUNK_UNAVAILABLE,
        )

    if target.isdigit() and target in duplicate_numeric_extensions(entries):
        return RouteDecision(RouteAction.REJECT, target=target,
                             reason=RouteReason.AMBIGUOUS_EXTENSION, source="phonebook")
    if entry is not None:
        return _route_ha_entry(entry, target, trunk_ready=trunk_ready)
    if media := media_destination(target):
        entry = RosterEntry(media, service=ServiceDestination(DirectoryService.MEDIA, media))
        return RouteDecision(RouteAction.MEDIA, target=media, entry=entry, reason=RouteReason.EXPLICIT_ROUTE)
    if looks_public_number(target):
        if trunk_ready:
            return RouteDecision(RouteAction.TRUNK, target=trunk_number(target), source="trunk")
        return RouteDecision(RouteAction.REJECT, target=target, reason=RouteReason.TRUNK_UNAVAILABLE)
    return RouteDecision(RouteAction.REJECT, target=target, reason=RouteReason.ROUTE_NOT_FOUND)


def explicit_trunk_route(
    target: str, entries: list[RosterEntry], trunk_id: str, *, trunk_ready: bool,
    contacts: ContactLookup | None = None,
) -> RouteDecision:
    """Resolve a contact number once before checking or dialing an explicit line."""
    if not trunk_ready:
        return RouteDecision(RouteAction.REJECT, target=target, trunk_id=trunk_id,
                             source="trunk", reason=RouteReason.TRUNK_UNAVAILABLE)
    # Explicit lines also accept short provider numbers and service codes.
    # Only a configured contact alias needs translation.
    if _is_person_name(target):
        # An outside line calls a person's number, even when the name alone calls an extension.
        try:
            person = contacts(target) if contacts is not None else None
        except RosterError:
            return RouteDecision(RouteAction.REJECT, target=target, trunk_id=trunk_id,
                                 reason=RouteReason.AMBIGUOUS_DESTINATION, source="phonebook")
        route = _route_ha_entry(person, target, trunk_ready=True) if person else resolve_ha_router(
            target, entries, trunk_ready=True)
        if route.action is RouteAction.TRUNK:
            target = route.target
        elif route.reason in {RouteReason.AMBIGUOUS_DESTINATION, RouteReason.TARGET_DISABLED}:
            return route
        elif parse_person_route(target) or (route.entry is not None and route.entry.person_aliases):
            return RouteDecision(RouteAction.REJECT, target=target, trunk_id=trunk_id,
                                 reason=RouteReason.ROUTE_NOT_FOUND, source="phonebook")
    return RouteDecision(RouteAction.TRUNK, target=trunk_number(target), trunk_id=trunk_id,
                         source="trunk", reason=RouteReason.EXPLICIT_ROUTE)


def _route_ha_entry(entry: RosterEntry, target: str, *, trunk_ready: bool) -> RouteDecision:
    if not entry.enabled:
        return RouteDecision(RouteAction.REJECT, target=target, reason=RouteReason.TARGET_DISABLED, entry=entry)
    if entry.service is not None:
        action = {
            DirectoryService.QUEUE: RouteAction.QUEUE,
            DirectoryService.PAGING: RouteAction.PAGING,
            DirectoryService.MEDIA: RouteAction.MEDIA,
            DirectoryService.AUTOMATION: RouteAction.AUTOMATION,
            DirectoryService.ASSIST: RouteAction.ASSIST,
        }[entry.service.kind]
        return RouteDecision(action, target=entry.id, reason=RouteReason.EXPLICIT_ROUTE,
            sip_uri=entry.sip_uri if action is RouteAction.ASSIST else "", source="phonebook", entry=entry)
    if entry.group is not None and entry.group.kind is not None:
        return RouteDecision(RouteAction.GROUP, target=entry.id, reason=RouteReason.EXPLICIT_ROUTE, source="phonebook", entry=entry)
    if entry.addressing.local_delivery:
        return RouteDecision(RouteAction.ANSWER_HA, target=entry.id, reason=RouteReason.DEFAULT_HA, source="phonebook", entry=entry)
    if entry.sip_address.unavailable:
        return RouteDecision(RouteAction.REJECT, target=entry.id, reason=RouteReason.TARGET_UNREACHABLE,
                             source="phonebook", entry=entry)
    if entry.choose_number and trunk_number(target) != trunk_number(entry.number):
        return RouteDecision(RouteAction.REJECT, target=target, reason=RouteReason.AMBIGUOUS_DESTINATION,
                             source="phonebook", entry=entry)
    matched_extension = entry_matches_extension(entry, target)
    sip_uri = entry.sip_address.request_uri()
    if entry.number and not sip_uri and not matched_extension:
        if trunk_ready:
            return RouteDecision(RouteAction.TRUNK, target=trunk_number(entry.number), source="trunk", entry=entry)
        return RouteDecision(RouteAction.REJECT, target=entry.number, reason=RouteReason.TRUNK_UNAVAILABLE, entry=entry)
    if not sip_uri and not entry.number:
        return RouteDecision(RouteAction.ANSWER_HA, target=entry.id, reason=RouteReason.NAME_VIA_HA, source="phonebook", entry=entry)
    if sip_uri:
        return RouteDecision(RouteAction.FORWARD, target=entry.id, sip_uri=sip_uri, source="phonebook", entry=entry)
    return RouteDecision(RouteAction.REJECT, target=target, reason=RouteReason.ROUTE_NOT_FOUND, entry=entry)


def route_inbound_trunk(ctx: CallContext, entries: list[RosterEntry], *, trunk_ready: bool = False) -> RouteDecision:
    if not ctx.has_explicit_route_hint:
        return RouteDecision(RouteAction.ANSWER_HA, reason=RouteReason.DEFAULT_HA)
    target_class = classify_target(ctx.route_hint)
    if target_class in {TargetClass.SIP_URI, TargetClass.NAME_AT_HOST}:
        return resolve_ha_router(ctx.route_hint, entries, trunk_ready=trunk_ready)
    if ctx.route_hint.strip() in duplicate_numeric_extensions(entries):
        return resolve_ha_router(ctx.route_hint, entries, trunk_ready=trunk_ready)
    try:
        internal_entry = find_entry(entries, ctx.route_hint, include_number=False,
                                    literal_only=target_class is TargetClass.TRUNK_SERVICE_CODE)
    except RosterError:
        return resolve_ha_router(ctx.route_hint, entries, trunk_ready=trunk_ready)
    if internal_entry is None:
        return RouteDecision(RouteAction.REJECT, target=ctx.route_hint, reason=RouteReason.ROUTE_NOT_FOUND)
    return _route_ha_entry(internal_entry, internal_entry.id, trunk_ready=trunk_ready)
