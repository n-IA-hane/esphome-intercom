# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Read native ESPHome identity, action inventory and connection references.

ESPHome's entry runtime owns the API client and advertised actions. Keep its
version-specific fields here so discovery, Repairs and provisioning use the
same inventory. Provisioning borrows those exact references for a delivery.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aioesphomeapi import APIClient, DeviceInfo, UserService
    from homeassistant.components.esphome.entry_data import RuntimeEntryData as RuntimeEntryData


def normalize_mac(value: object) -> str:
    """Accept only a complete MAC, independently of its presentation."""
    mac = str(value or "").replace(":", "").replace("-", "").casefold()
    if re.fullmatch(r"[0-9a-f]{12}", mac) is None:
        raise ValueError("Managed phones require a complete MAC")
    return mac


def runtime_for_entry(origin) -> RuntimeEntryData | None:
    return getattr(origin, "runtime_data", None)


def device_info(runtime: RuntimeEntryData | None) -> DeviceInfo | None:
    return getattr(runtime, "device_info", None)


def connected(runtime: RuntimeEntryData | None) -> bool:
    return bool(getattr(runtime, "available", False)
                and getattr(getattr(runtime, "client", None), "is_connected", False))


def connected_address(origin) -> str:
    """Prefer the address of the live API connection when HA stores a host name."""
    runtime = runtime_for_entry(origin)
    if not connected(runtime):
        return ""
    return getattr(runtime.client, "connected_address", "") or ""


def connection_scope(runtime: RuntimeEntryData) -> tuple[RuntimeEntryData, APIClient]:
    return runtime, runtime.client


def connection_is_current(scope: tuple[RuntimeEntryData, APIClient]) -> bool:
    runtime, client = scope
    return runtime.client is client


def service_inventory(runtime: RuntimeEntryData) -> Mapping[int, UserService]:
    """Borrow the native mapping so provisioning can detect its replacement."""
    return runtime.services


def verified_actions(origin, mac: str) -> Mapping[int, UserService] | None:
    """Retained inventories survive disconnect, but incomplete or foreign ones cannot decide firmware mode."""
    runtime = runtime_for_entry(origin)
    complete = getattr(runtime, "first_connect_done", None)
    info = device_info(runtime)
    if runtime is None or complete is None or not complete.is_set() or info is None:
        return None
    try:
        if normalize_mac(info.mac_address) != normalize_mac(mac):
            return None
        services = service_inventory(runtime)
    except (AttributeError, ValueError):
        return None
    return services if isinstance(services, Mapping) else None


def verified_action_names(origin, mac: str) -> set[str] | None:
    actions = verified_actions(origin, mac)
    return {action.name for action in actions.values()} if actions is not None else None


_ENTITY_ROLE_TOKENS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("voip_state", ("voip_state",)),
    ("voip_extension", ("voip_extension",)),
    ("voip_transport", ("voip_transport",)),
    ("voip_ring_groups", ("voip_ring_groups",)),
    ("voip_queues", ("voip_queues",)),
    ("voip_conference_groups", ("voip_conference_groups",)),
    ("voip_conference_ring", ("voip_ring_on_conference",)),
    ("video_send", ("video_send", "send_video")),
    ("auto_answer", ("auto_answer",)),
    ("dnd", ("do_not_disturb", "_dnd_", "_dnd")),
    ("incoming_caller", ("incoming_caller", "_caller")),
    ("destination", ("destination",)),
    ("last_reason", ("voip_last_reason", "last_reason", "end_reason")),
    ("previous", ("previous",)),
    ("next", ("next",)),
    ("decline", ("decline",)),
    ("call", ("call",)),
)
_ENTITY_ROLE_DOMAINS: dict[str, frozenset[str]] = {
    "voip_state": frozenset({"sensor", "text_sensor"}),
    "voip_extension": frozenset({"text"}),
    "voip_transport": frozenset({"sensor", "text_sensor"}),
    "voip_ring_groups": frozenset({"text"}),
    "voip_queues": frozenset({"text"}),
    "voip_conference_groups": frozenset({"text"}),
    "voip_conference_ring": frozenset({"switch"}),
    "video_send": frozenset({"switch"}),
    "auto_answer": frozenset({"switch"}),
    "dnd": frozenset({"switch"}),
    "incoming_caller": frozenset({"sensor", "text_sensor"}),
    "destination": frozenset({"sensor", "text_sensor"}),
    "last_reason": frozenset({"sensor", "text_sensor"}),
    "previous": frozenset({"button"}),
    "next": frozenset({"button"}),
    "decline": frozenset({"button"}),
    "call": frozenset({"button"}),
}


def _normalized_identity(value: object) -> str:
    return "".join(
        character if character.isalnum() else "_"
        for character in str(value or "").casefold()
    )


def entity_role(entity: object) -> str:
    """Resolve a stable ESPHome entity role before using its mutable entity ID."""

    entity_id = str(getattr(entity, "entity_id", "") or "")
    domain = entity_id.partition(".")[0]
    if domain == "camera":
        return "camera"
    identities = (
        _normalized_identity(getattr(entity, "unique_id", "")),
        _normalized_identity(getattr(entity, "translation_key", "")),
        _normalized_identity(getattr(entity, "original_name", "")),
        _normalized_identity(entity_id),
    )
    for role, tokens in _ENTITY_ROLE_TOKENS:
        if domain not in _ENTITY_ROLE_DOMAINS[role]:
            continue
        if role == "call" and "decline" in identities[3]:
            continue
        if any(token in identity for token in tokens for identity in identities if identity):
            return role
    return ""


def slugify_route_id(raw: str) -> str:
    """Match the slug ESPHome uses for `esphome.{slug}_start_call` services."""
    return "".join(c if c.isalnum() else "_" for c in (raw or "").lower()).strip("_")
