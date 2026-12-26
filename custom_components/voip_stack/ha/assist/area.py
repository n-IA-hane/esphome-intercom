"""Resolve a spoken HA area to published SIP accounts for one Assist command."""

from __future__ import annotations

from dataclasses import dataclass
import re

from ...pbx.plan.directory import GroupKind
from ...pbx.plan.ring_settings import ForkStrategy, RingSettings
from ...pbx.plan.roster import RosterEntry, RosterError
from ...pbx.plan.routing import RouteAction, RouteDecision
from .transfer_policy import AreaRing, destination_key


_QUALIFIER = re.compile(
    r"^(?:(?:the|il)\s+|l['\u2019]\s*)?(area|contact|contatto)\s+(.+)$", re.IGNORECASE,
)


def spoken_choice(value: str) -> tuple[str, str]:
    """Accept an explicit clarification without keeping conversation-global state."""
    match = _QUALIFIER.fullmatch(value.strip())
    if not match:
        return "", value
    return ("area" if match[1].casefold() == "area" else "contact"), match[2].strip()


@dataclass(frozen=True, slots=True)
class AreaQuestion:
    """One spoken clarification on the same telephone conversation."""

    name: str
    language: str

    def complete(self, reply: str) -> str:
        # Some Italian recognizers transcribe a trailing spoken article
        # as a separate letter, as in "L'area, L.".
        answer = " ".join(reply.casefold().replace("\u2019", "'").strip(" .!?,").split())
        if self.language.startswith("it"):
            if answer in {"area", "l'area", "l'area, l", "l area"}:
                return f"chiama l'area {self.name}"
            if answer in {"contatto", "il contatto"}:
                return f"chiama il contatto {self.name}"
        elif self.language.startswith("en"):
            if answer in {"area", "the area", "contact", "the contact"}:
                return f"call the {answer.removeprefix('the ')} {self.name}"
        return reply


@dataclass(frozen=True, slots=True)
class AreaTarget:
    name: str
    members: tuple[str, ...] = ()
    owners: tuple[str, ...] = ()
    error: str = ""

    def ring_decision(self, hass):
        """Keep the per-call fork out of the public phonebook."""
        from ..configuration.duration_policy import resolve_service_timeout

        group = AreaRing(GroupKind.RING, self.members, owners=self.owners)
        row = RosterEntry(self.name, name=self.name, ha_bridge=True, group=group,
                          metadata={"ring_policy": {"step_timeout": resolve_service_timeout(
                              hass, "contact_step_timeout")}})
        return RouteDecision(RouteAction.GROUP, target=self.name, entry=row)


def resolve_area(hass, runtime, name, entries, *, approved=None):
    """Use the account's HA device and exclude private, stale and unapproved rows."""
    from homeassistant.helpers import area_registry as ar, device_registry as dr

    if not name or not name[0].isalpha() or any(char in name for char in ":@*#+/"):
        return None
    target = " ".join(name.casefold().split())
    areas = {area.id: alias for area in ar.async_get(hass).async_list_areas()
             for alias in (area.name, *area.aliases) if " ".join(alias.casefold().split()) == target}
    if not areas:
        return None
    if len(areas) != 1:
        return AreaTarget(name, error="ambiguous_area")
    (area_id, label), = areas.items()
    devices = dr.async_get(hass)
    members = {}
    for row in entries:
        if (not row.enabled or row.group or row.service or row.mailbox or row.visible_to
                or not row.metadata.get("directory_shared", True) or not runtime.directory.listing_current(row)):
            continue
        endpoint = runtime.endpoints.get(row.reference.endpoint_id)
        if (endpoint is None or not endpoint.sip_account_username
                or not endpoint.ha_device_id or endpoint.endpoint_id in runtime.endpoints.pending_removals):
            continue
        key = destination_key(runtime, row)
        if approved is not None and key not in approved:
            continue
        device = devices.async_get(endpoint.ha_device_id)
        if device and device.area_id == area_id:
            try:
                target_row = runtime.directory.resolve(endpoint.sip_account_username)
            except RosterError:
                continue
            if target_row is not None and target_row.reference.endpoint_id == endpoint.endpoint_id:
                members[endpoint.sip_account_username] = key
    return AreaTarget(label, tuple(members), tuple(members.values()),
                      error="" if members else "area_empty")


def satellite_destination(area, directory, entries):
    """A satellite can originate one public route, including an equivalent ring group."""
    if len(area.members) == 1:
        return area.members[0]
    for row in entries:
        if (row.enabled and not row.visible_to and directory.listing_current(row)
                and row.metadata.get("directory_shared", True)
                and row.group and row.group.kind is GroupKind.RING and not row.fallback
                and isinstance(row.ring_settings, RingSettings)
                and row.ring_settings.strategy is ForkStrategy.PARALLEL
                and not row.ring_settings.member_tiers and not row.ring_settings.tier_strategies
                and set(row.group.members) == set(area.members)):
            destination = row.extension or row.id
            try:
                resolved = directory.resolve(destination)
            except RosterError:
                continue
            if resolved is not None and resolved.id == row.id:
                return destination
    return ""
