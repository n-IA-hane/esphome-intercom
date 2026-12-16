# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Build the canonical runtime snapshot of SIP-capable peers."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from ..configuration.config import transport_config
from ...pbx.plan.peer import Peer
from ...pbx.account.phone_endpoint import (
    EndpointAvailability,
    EndpointKind,
)
from ..runtime.entry import require_runtime_data
from .esphome_phone_inventory import device_is_phonebook_available as device_is_phonebook_available
from .esphome_phone_inventory import (
    _get_voip_devices, device_transport,
)


def device_entity_state(hass: HomeAssistant, device: dict, key: str) -> str:
    """Read one usable state from an ESP phone descriptor."""
    entity_id = (device.get("entities") or {}).get(key)
    if not entity_id:
        return ""
    state = hass.states.get(entity_id)
    value = (state.state if state is not None else "").strip()
    return "" if value.lower() in ("unknown", "unavailable") else value


async def async_build_peer_snapshot(hass: HomeAssistant) -> list[Peer]:
    """Project existing accounts over current Contact bindings or their HA client."""
    from ..configuration.config import async_advertise_host
    from .directory_runtime import account_ha_route
    from ...core import sip
    from .entries import registered_roster_entries

    physical = {row["endpoint_id"]: row for row in await _get_voip_devices(hass)}
    runtime = require_runtime_data(hass)
    registry = runtime.endpoints
    cfg = transport_config(hass)
    result, registered = [], set()
    for row in registered_roster_entries(hass):
        endpoint = registry.by_username(row.id)
        if endpoint is None or endpoint.kind is not EndpointKind.SIP_ACCOUNT:
            continue
        uri = sip.parse_sip_uri(row.sip_uri)
        device = {**physical.get(endpoint.endpoint_id, {}), **row.metadata,
                  "device_id": endpoint.device_id, "endpoint_id": endpoint.endpoint_id,
                  "endpoint_type": EndpointKind.SIP_ACCOUNT.value}
        transport = device_transport(device)
        if not transport:
            continue
        result.append(Peer(device=device, name=endpoint.name, host=uri.host,
            endpoint_id=endpoint.endpoint_id, endpoint_kind=EndpointKind.SIP_ACCOUNT.value,
            capabilities=tuple(sorted(endpoint.capabilities)), sip_port=uri.port or 5060,
            rtp_port=device.get("rtp_port"), sip_uri_user=endpoint.username, contact_uri=row.sip_uri,
            extension=endpoint.extension, conference_group=endpoint.conference_group,
            conference_ring=endpoint.conference_ring, ring_group=endpoint.ring_group))
        registered.add(endpoint.endpoint_id)
    local_ip = await async_advertise_host(hass)
    for endpoint in registry.endpoints:
        if (endpoint.kind is not EndpointKind.SIP_ACCOUNT or endpoint.endpoint_id in registered
                or endpoint.availability is EndpointAvailability.UNAVAILABLE):
            continue
        _, route = account_ha_route(runtime, endpoint)
        if not route:
            continue
        result.append(Peer(device={"device_id": endpoint.device_id, "endpoint_id": endpoint.endpoint_id,
                "endpoint_type": EndpointKind.SIP_ACCOUNT.value, "sip_transport": "tcp"},
            name=endpoint.name, host=local_ip, endpoint_id=endpoint.endpoint_id,
            endpoint_kind=EndpointKind.SIP_ACCOUNT.value, sip_uri_user=endpoint.username,
            capabilities=tuple(sorted(endpoint.capabilities)), local_ha=True,
            sip_port=int(cfg["sip_port"]), rtp_port=int(cfg["rtp_port"]),
            extension=endpoint.extension, conference_group=endpoint.conference_group,
            conference_ring=endpoint.conference_ring, ring_group=endpoint.ring_group))
    return result
