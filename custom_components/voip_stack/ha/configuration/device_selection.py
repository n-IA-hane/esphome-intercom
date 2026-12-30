# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Native HA device identities and selectors for configured accounts and groups."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo

from .const import DOMAIN, INTEGRATION_VERSION


if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import DeviceEntry
    from ...pbx.account.endpoint_registry import EndpointRegistry
    from ...pbx.account.phone_endpoint import PhoneEndpoint


ENDPOINT_DEVICE_PREFIX = "phone_endpoint:"
SIP_ACCOUNT_DEVICE_MODEL = "SIP account"


def endpoint_device_identifier(endpoint_id: str) -> str:
    """Return the stable Device Registry identifier for a logical phone."""
    return f"{ENDPOINT_DEVICE_PREFIX}{str(endpoint_id).strip()}"


def selection_device_refs(hass, entry, identities, *, groups=()):
    """Project existing HA registry devices onto this entry's allowed references."""
    devices = dr.async_get(hass)
    endpoints = getattr(getattr(entry, "runtime_data", None), "endpoints", None)
    result = {}
    for identity in identities:
        endpoint = endpoints.get(identity) if endpoints is not None else None
        device_id = (endpoint.account_device_id or endpoint.device_id) if endpoint else ""
        device = devices.async_get(device_id) if device_id else None
        if device is None:
            device = devices.async_get_device_by_identifier((DOMAIN, endpoint_device_identifier(identity)), entry.entry_id)
        if device is not None and not device.disabled_by:
            result[device.id] = identity
    for identity in groups:
        device = devices.async_get_device_by_identifier((DOMAIN, f"group:{identity}"), entry.entry_id)
        if device is not None and not device.disabled_by:
            result[device.id] = identity
    return result


def selection_device_picker(hass, refs):
    """Offer devices matching the products represented by the supplied registry IDs."""
    from homeassistant.helpers.selector import DeviceSelector

    devices = dr.async_get(hass)
    filters = []
    for identity in refs:
        device = devices.async_get(identity)
        # HA filters the picker by product. Only this entry's mapped device IDs are accepted.
        config = hass.config_entries.async_get_entry(device.config_entry_id)
        match = {key: value for key, value in (
            ("integration", config.domain if config else None),
            ("manufacturer", device.manufacturer), ("model", device.model), ("model_id", device.model_id),
        ) if value}
        if match not in filters:
            filters.append(match)
    return DeviceSelector({"filter": filters})


def account_device_fields(endpoint_id: str, name: str, *, hardware_device_id: str = "") -> dict[str, Any]:
    """Project one account identity for both native DTO and registry keyword APIs."""
    if hardware_device_id:
        configuration_url = f"homeassistant://config/devices/device/{quote(hardware_device_id, safe='')}"
    else:
        configuration_url = (
            "homeassistant://voip-stack-popup?endpoint_id="
            f"{quote(endpoint_id, safe='')}"
        )
    return {
        "identifiers": {(DOMAIN, endpoint_device_identifier(endpoint_id))},
        "name": name,
        "manufacturer": "VoIP Stack",
        "model": SIP_ACCOUNT_DEVICE_MODEL,
        "model_id": "esphome_sip_account" if hardware_device_id else "sip_account",
        "sw_version": INTEGRATION_VERSION,
        "entry_type": DeviceEntryType.SERVICE,
        "configuration_url": configuration_url,
    }


def account_device_info(endpoint_id: str, name: str, *, hardware_device_id: str = "") -> DeviceInfo:
    """Publish the complete native DTO without its deprecated mapping shim."""
    return DeviceInfo(**account_device_fields(endpoint_id, name, hardware_device_id=hardware_device_id))


def endpoint_config_subentry_id(
    hass: HomeAssistant,
    endpoint_id: str,
    registry: EndpointRegistry | None = None,
) -> str | None:
    """Return the config subentry currently backing an endpoint."""
    if registry is None:
        from ..runtime.entry import endpoint_directory
        registry = endpoint_directory(hass)
    return registry.subentry_ids.get(str(endpoint_id or "").strip())


def async_ensure_account_device(
    hass: HomeAssistant, entry: ConfigEntry, endpoint: PhoneEndpoint, registry: EndpointRegistry | None,
) -> DeviceEntry:
    """Attach the account service device independently of its current hardware."""
    device_registry = dr.async_get(hass)
    fields = account_device_fields(endpoint.endpoint_id, endpoint.name,
        hardware_device_id=endpoint.device_id if endpoint.account_device_id else "")
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        config_subentry_id=endpoint_config_subentry_id(
            hass, endpoint.endpoint_id, registry
        ),
        **fields,
    )
    if registry is not None and not endpoint.account_device_id and endpoint.device_id != device.id:
        hardware = device_registry.async_get(endpoint.device_id) if endpoint.device_id else None
        if hardware is not None and hardware.config_entry_id != entry.entry_id:
            registry.update(endpoint.endpoint_id, account_device_id=device.id)
        else:
            registry.update(endpoint.endpoint_id, device_id=device.id)
    return device
