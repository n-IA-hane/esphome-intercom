# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Privacy-safe diagnostics for VoIP Stack."""

from __future__ import annotations

from .core.legacy_identifiers import (
    LEGACY_INITIAL_ACCOUNT_CONFERENCE_GROUP_KEY,
    LEGACY_INITIAL_ACCOUNT_EXTENSION_KEY,
    LEGACY_INITIAL_ACCOUNT_RING_GROUP_KEY,
)

from collections import Counter
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntry

from .ha.configuration.config import trunk_config
from .ha.configuration.const import DOMAIN, INTEGRATION_VERSION
from .ha.configuration.entry import is_contacts_entry
from .ha.diagnostics.runtime_diagnostics import runtime_resource_snapshot
from .ha.runtime.entry import (
    call_projection,
    endpoint_directory,
    runtime_data,
    sip_endpoint_manager,
    sip_trunk,
)


# SIP identities, routing aliases and network topology are private even when
# they are not authentication secrets. Keep public diagnostics useful through
# allowlisted runtime summaries and redact all configured identity fields.
TO_REDACT = {
    "_migration_previous_username",
    "legacy_phone_references",
    "ha_bindings",
    "companion_receivers",
    "admin_username",
    "admin_password",
    "address",
    "agent_levels",
    "advertise_host",
    "api_host",
    "base_url",
    "announcements",
    "assist_pipeline",
    "auth_username",
    "callee",
    "caller",
    "caller_label",
    "contact",
    "contacts",
    "destination",
    "destinations",
    "device_id",
    "discovery_keys",
    "display_name",
    "endpoint_id",
    "entity_id",
    "entry_id",
    "esphome_sip_enrollments",
    "esphome_phone_policies",
    "esphome_mailboxes",
    "esphome_phone_memberships",
    "extension",
    "extension_prefix",
    "fallback",
    "fallback_destination",
    "fallback_disabled",
    "fallback_full",
    "fallback_join_empty",
    "fallback_key",
    "fallback_no_agents",
    "fallback_removed",
    "fallback_timeout",
    "greeting",
    LEGACY_INITIAL_ACCOUNT_CONFERENCE_GROUP_KEY,
    LEGACY_INITIAL_ACCOUNT_EXTENSION_KEY,
    LEGACY_INITIAL_ACCOUNT_RING_GROUP_KEY,
    "host",
    "id",
    "label",
    "mac",
    "membership_observed",
    "membership_pending",
    "name",
    "number",
    "external_call_allowed_numbers",
    "offline_forward_target",
    "origin_entry_id",
    "outbound_caller_id",
    "outbound_caller_name",
    "outbound_proxy",
    "password",
    "person",
    "pipeline",
    "prefix",
    "provisioning_token",
    "pin",
    "pin_hash",
    "greeting_text",
    "greeting_media",
    "peer",
    "peer_name",
    "phonebook_contacts",
    "queues",
    "replacement",
    "return_destination",
    "ring_group",
    "route_id",
    "conference_group",
    "sip_accounts",
    "sip_ipv6_address",
    "sip_public_host",
    "sip_public_dns",
    "sip_local_networks",
    "managed_esphome_phones",
    "members",
    "agent_order",
    "phone_services",
    "sip_uri",
    "subentry_id",
    "target",
    "title",
    "trunk_auth_username",
    "trunk_allowed_ips",
    "trunk_caller_id",
    "trunk_caller_name",
    "trunk_did_fixed",
    "trunk_did_header",
    "trunk_did_unassigned",
    "trunk_domain",
    "trunk_inbound_account",
    "trunk_inbound_default_target",
    "trunk_outbound_proxy",
    "trunk_outbound_media_address",
    "trunk_password",
    "trunk_server",
    "trunk_username",
    "unique_id",
    "uri",
    "url",
    "collections",
    "username",
}


def _enum_value(value: object) -> str:
    """Return a stable value for string-backed enums."""

    return str(getattr(value, "value", value) or "").strip().lower()


def _endpoints(hass: HomeAssistant) -> tuple[Any, ...]:
    registry = endpoint_directory(hass)
    values = getattr(registry, "endpoints", ())
    return tuple(values) if values is not None else ()


def _endpoint_summary(hass: HomeAssistant) -> dict[str, Any]:
    """Aggregate endpoints without exposing routable identities."""

    kinds: Counter[str] = Counter()
    availability: Counter[str] = Counter()
    capabilities: Counter[str] = Counter()
    active = 0
    for endpoint in _endpoints(hass):
        kinds[_enum_value(getattr(endpoint, "kind", "unknown")) or "unknown"] += 1
        availability[
            _enum_value(getattr(endpoint, "availability", "unknown")) or "unknown"
        ] += 1
        for capability in getattr(endpoint, "capabilities", ()) or ():
            token = str(capability or "").strip().lower()
            if token:
                capabilities[token] += 1
        if bool(getattr(endpoint, "active_call_id", "")):
            active += 1
    return {
        "total": sum(kinds.values()),
        "active": active,
        "by_kind": dict(sorted(kinds.items())),
        "by_availability": dict(sorted(availability.items())),
        "by_capability": dict(sorted(capabilities.items())),
    }


def _signaling_summary(hass: HomeAssistant) -> dict[str, Any]:
    """Return bounded listener state without Call-IDs or peer addresses."""

    endpoint = sip_endpoint_manager(hass)
    snapshot = getattr(endpoint, "snapshot", None)
    if not callable(snapshot):
        return {"configured": False}
    data = snapshot()
    return {
        "configured": True,
        "udp_ready": bool(getattr(data, "udp_ready", False)),
        "tcp_ready": bool(getattr(data, "tcp_ready", False)),
        "pending_transactions": int(
            getattr(data, "pending_transactions", 0) or 0
        ),
        "active_dialogs": int(getattr(data, "active_dialogs", 0) or 0),
        "last_status_code": int(getattr(data, "last_sip_status_code", 0) or 0),
    }


def _trunk_summary(hass: HomeAssistant, trunk_id: str | None = None) -> dict[str, Any]:
    """Return registration health without the provider identity."""

    trunk = sip_trunk(hass, trunk_id) if trunk_id is not None else sip_trunk(hass)
    snapshot = getattr(trunk, "snapshot", None)
    if not callable(snapshot):
        cfg = trunk_config(hass, trunk_id) if trunk_id is not None else trunk_config(hass)
        configured = bool(cfg.get("trunk_enabled"))
        return {"enabled": configured, "registered": False}
    data = dict(snapshot())
    return {
        "enabled": bool(data.get("trunk_enabled")),
        "registered": bool(data.get("trunk_registered")),
        "registration_enabled": bool(data.get("trunk_registration_enabled", True)),
        "ready": bool(data.get("trunk_ready", data.get("trunk_registered"))),
        "status_code": int(data.get("trunk_status_code") or 0),
        "transport": str(data.get("trunk_transport") or ""),
        "expires_at": float(data.get("trunk_expires_at") or 0.0),
    }


def _runtime_summary(hass: HomeAssistant) -> dict[str, Any]:
    runtime = runtime_data(hass)
    if runtime is None:
        return {}
    return {
        "endpoints": _endpoint_summary(hass),
        "signaling": _signaling_summary(hass),
        "trunk": _trunk_summary(hass),
        "trunks": [
            {"index": index, "default": identity == runtime.default_trunk_id,
             **_trunk_summary(hass, identity)}
            for index, identity in enumerate(getattr(runtime, "trunk_configs", {}), start=1)
        ],
        "resources": runtime_resource_snapshot(
            call_projection(hass),
            detailed=False,
            rtp_port_pool=runtime.rtp_port_pool,
            call_artifacts=runtime.sip,
            browser_media=runtime.media,
            runtime_tasks=getattr(runtime, "tasks", ()),
        ),
    }


def _endpoint_for_device(hass: HomeAssistant, device: DeviceEntry) -> Any | None:
    registry = endpoint_directory(hass)
    by_device_id = getattr(registry, "by_device_id", None)
    if callable(by_device_id) and (endpoint := by_device_id(device.id)) is not None:
        return endpoint

    for domain, identifier in getattr(device, "identifiers", ()) or ():
        if domain != DOMAIN:
            continue
        prefix = "phone_endpoint:"
        if str(identifier).startswith(prefix):
            get_endpoint = getattr(registry, "get", None)
            if callable(get_endpoint):
                return get_endpoint(str(identifier)[len(prefix) :])
    return None


def _device_summary(hass: HomeAssistant, device: DeviceEntry) -> dict[str, Any]:
    endpoint = _endpoint_for_device(hass, device)
    if endpoint is None:
        return {"found": False}
    kind = _enum_value(getattr(endpoint, "kind", "unknown"))
    summary = {
        "found": True,
        "kind": kind,
        "availability": _enum_value(
            getattr(endpoint, "availability", "unknown")
        ),
        "capabilities": sorted(
            str(item) for item in (getattr(endpoint, "capabilities", ()) or ())
        ),
        "dnd": bool(getattr(endpoint, "dnd", False)),
        "active": bool(getattr(endpoint, "active_call_id", "")),
        "entity_count": len(getattr(endpoint, "entity_ids", ()) or ()),
        "ring_group_configured": bool(getattr(endpoint, "ring_group", "")),
        "conference_group_configured": bool(
            getattr(endpoint, "conference_group", "")
        ),
        "conference_ring": bool(getattr(endpoint, "conference_ring", False)),
    }
    if kind == "sip_account":
        summary["offline_policy"] = _enum_value(
            getattr(endpoint, "offline_policy", "unknown")
        )
    return summary


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return privacy-safe diagnostics for the integration entry."""

    if is_contacts_entry(entry):
        return {"integration": {"version": INTEGRATION_VERSION},
                "phonebook_devices": len(dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id))}
    return {
        "integration": {
            "version": INTEGRATION_VERSION,
            "entry_state": _enum_value(getattr(entry, "state", "unknown")),
        },
        "config_entry": async_redact_data(entry.as_dict(), TO_REDACT),
        "runtime": _runtime_summary(hass),
    }


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry, device: DeviceEntry
) -> dict[str, Any]:
    """Return privacy-safe diagnostics for one logical phone device."""

    runtime = runtime_data(hass)
    return {
        "integration": {
            "version": INTEGRATION_VERSION,
            "entry_state": _enum_value(getattr(entry, "state", "unknown")),
        },
        "phone": _device_summary(hass, device) if runtime is not None else {"found": False},
        "resources": runtime_resource_snapshot(
            call_projection(hass),
            detailed=False,
            rtp_port_pool=runtime.rtp_port_pool if runtime is not None else None,
            call_artifacts=runtime.sip if runtime is not None else None,
            browser_media=runtime.media if runtime is not None else None,
            runtime_tasks=getattr(runtime, "tasks", ()),
        ),
    }
