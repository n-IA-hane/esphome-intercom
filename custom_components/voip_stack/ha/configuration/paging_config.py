# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Persistent paging groups projected into the existing phone directory."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import uuid4

from ...pbx.account.phone_endpoint import PhoneEndpoint
from ...pbx.plan.directory import DirectoryService, ServiceDestination
from ...pbx.plan.durations import validate_duration
from ...pbx.plan.roster import RosterEntry
from ...pbx.plan.ringing_policy import validate_ringing_timeout
from .group_devices import group_device_enabled
from .group_records import InvalidGroupExtension

MAX_PAGING_TARGETS = 16


def normalize_paging_group(data, *, identity=""):
    name = str(data.get("name") or "").strip()
    extension = str(data.get("extension") or "").strip()
    members = tuple(dict.fromkeys(str(value).strip() for value in data.get("members", ()) if str(value).strip()))
    if extension and (not extension.isdecimal() or len(extension) > 32):
        raise InvalidGroupExtension("The extension must contain at most 32 digits")
    if not name or len(name) > 128:
        raise ValueError("A paging group needs a name of at most 128 characters")
    if len(members) > MAX_PAGING_TARGETS:
        raise ValueError("Select at most sixteen paging phones")
    two_way = data.get("two_way", False)
    if not isinstance(two_way, bool):
        raise ValueError("Two-way paging must be a boolean")
    physical = data.get("physical_phones", ())
    if (not isinstance(physical, (list, tuple)) or len(physical) > MAX_PAGING_TARGETS
            or any(not isinstance(value, str) or not value.strip() for value in physical)
            or (physical and (two_way or members))):
        raise ValueError("Physical paging requires only managed phones and one-way audio")
    answer_timeout = validate_ringing_timeout(data.get("answer_timeout"), inherit=True)
    timeout = validate_duration(data.get("timeout"), "announcement_timeout")
    return {"paging_group_id": str(identity or data.get("paging_group_id") or uuid4().hex),
            "name": name, "extension": extension, "members": list(members),
            "answer_timeout": answer_timeout, "timeout": timeout, "two_way": two_way,
            **({"physical_phones": list(dict.fromkeys(physical))} if physical else {}),
            "enabled": bool(data.get("enabled", True))}


def paging_group_configs(entry):
    return {str(item.data.get("paging_group_id") or item.subentry_id): dict(item.data)
            for item in entry.subentries.values() if item.subentry_type == "paging"}


def paging_group_entries(entry, *, hass=None):
    return [RosterEntry(id=f"paging:{identity}", name=data["name"],
                        extension=str(data.get("extension") or ""), ha_bridge=True,
                        enabled=bool(data.get("enabled", True) and (data.get("members") or data.get("physical_phones"))
                                     and group_device_enabled(hass, f"paging:{identity}")),
                        service=ServiceDestination(DirectoryService.PAGING, identity),
                        metadata={"endpoint_id": f"service:paging:{identity}", "endpoint_kind": "service"})
            for identity, data in paging_group_configs(entry).items()]


def paging_group_memberships(entry):
    """Derive phone memberships from the saved paging groups, never a shadow field."""
    members = {}
    for identity, data in paging_group_configs(entry).items():
        for phone in data.get("members", ()):
            members.setdefault(phone, []).append(identity)
    return members


def update_phone_paging_groups(hass, entry, endpoint_id, selected):
    """Validate the complete membership change before updating canonical groups."""
    if isinstance(selected, str):
        selected = [value.strip() for value in selected.split(",") if value.strip()]
    if not isinstance(selected, (list, tuple)) or any(not isinstance(value, str) for value in selected):
        raise ValueError("Select existing paging groups")
    selected = {value.strip() for value in selected if value.strip()}
    groups = paging_group_configs(entry)
    if selected - groups.keys():
        raise ValueError("Select existing paging groups")
    updates = []
    for record in entry.subentries.values():
        if record.subentry_type != "paging":
            continue
        identity = str(record.data.get("paging_group_id") or record.subentry_id)
        previous = list(record.data.get("members", ()))
        members = [member for member in previous if member != endpoint_id]
        if identity in selected:
            members = previous if endpoint_id in previous else [*previous, endpoint_id]
        if members != previous:
            proposal = {**record.data, "members": members}
            validated = normalize_paging_group(proposal, identity=identity)
            updates.append((record, {**record.data, "members": validated["members"]}))
    # The service holds the existing group reconciliation lock across this batch.
    for record, data in updates:
        hass.config_entries.async_update_subentry(entry, record, data=data)
    return bool(updates)


def sync_paging_devices(hass, entry):
    """Keep each paging service on its existing native config subentry."""
    from homeassistant.helpers import device_registry as dr
    from .const import DOMAIN

    devices = dr.async_get(hass)
    for row in entry.subentries.values():
        if row.subentry_type != "paging":
            continue
        identity = str(row.data.get("paging_group_id") or row.subentry_id)
        devices.async_get_or_create(config_entry_id=entry.entry_id, config_subentry_id=row.subentry_id,
            identifiers={(DOMAIN, f"paging:{identity}")}, name=row.title,
            manufacturer="VoIP Stack", model="Paging group", model_id="paging_group",
            entry_type=dr.DeviceEntryType.SERVICE)


@dataclass(frozen=True, slots=True)
class PagingTarget:
    """One account claim, optionally restricted to selected managed handsets."""

    endpoint: PhoneEndpoint
    physical_phones: tuple[str, ...] = ()


def resolve_paging_targets(runtime, groups, targets, *, hass=None):
    """Expand saved groups once, deduplicating the existing logical phones."""
    from homeassistant.exceptions import ServiceValidationError
    from .account_references import resolve_service_group_reference, resolve_service_phone

    selected = {}
    visiting = set()
    physical = {}

    def add_physical(identity):
        from .physical_phone import physical_phone_records

        manager = runtime.physical_phones
        phone = physical_phone_records(manager.entry).get(identity) if manager and manager.owned() else None
        if not phone or not phone.get("enabled", True) or not phone.get("lines"):
            return
        # A multiline desk is a single speaker. Never try another account
        # to get around DND, an unavailable line or a failed identification.
        endpoint = runtime.endpoints.get(phone["lines"][0]["endpoint_id"])
        if endpoint is None:
            return
        physical.setdefault(endpoint.endpoint_id, {})[identity] = None
        selected[endpoint.endpoint_id] = endpoint

    def expand(target):
        if hass is not None:
            target = resolve_service_group_reference(hass, target, kind="paging")
        identity = str(target).removeprefix("service:paging:").removeprefix("paging:")
        group = groups.get(identity)
        if group is None:
            matches = [value for value in groups.values()
                       if str(target).casefold() in {str(value.get("name", "")).casefold(), str(value.get("extension", "")).casefold()}]
            if len(matches) > 1:
                raise ServiceValidationError("Ambiguous paging group")
            group = matches[0] if matches else None
        if group is not None:
            identity = str(group.get("paging_group_id") or identity)
            if (identity in visiting or not group.get("enabled", True)
                    or not group_device_enabled(hass, f"paging:{identity}")):
                raise ServiceValidationError("Paging group is disabled or recursive")
            if phones := group.get("physical_phones"):
                if group.get("two_way") or group.get("members") or len(targets) != 1 or visiting:
                    raise ServiceValidationError("Select one physical paging group with one-way audio")
                if not isinstance(phones, (tuple, list)) or len(phones) > MAX_PAGING_TARGETS:
                    raise ServiceValidationError("Invalid physical paging targets")
                for phone_id in phones:
                    add_physical(phone_id)
            visiting.add(identity)
            for member in group.get("members", ()):
                expand(member)
            visiting.remove(identity)
        else:
            endpoint = resolve_service_phone(runtime.endpoints, target, allow_internal=True, hass=hass)
            if endpoint is None:
                raise ServiceValidationError(f"Unknown paging phone: {target}")
            selected[endpoint.endpoint_id] = endpoint
        if len(selected) > MAX_PAGING_TARGETS:
            raise ServiceValidationError("A paging job accepts at most sixteen phones")

    for target in targets:
        expand(target)
    if not selected:
        raise ServiceValidationError("Paging has no phone targets")
    return tuple(PagingTarget(endpoint, tuple(physical.get(identity, ())))
                 for identity, endpoint in selected.items())
