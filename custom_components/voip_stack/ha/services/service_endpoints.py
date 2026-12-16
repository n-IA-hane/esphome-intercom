# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve and authorize phone endpoints selected by Home Assistant services."""

from __future__ import annotations

from dataclasses import replace

from homeassistant.core import HomeAssistant, ServiceCall

from ..web.authorization import (
    async_require_service_endpoint_control,
    async_require_service_entity_control,
)
from ..runtime.local_identity import home_phone_name
from ...pbx.account.phone_endpoint import (
    EndpointKind,
    PhoneEndpoint,
    ha_client_endpoint,
)
from ..configuration.account_references import resolve_service_phone
from ..runtime.entry import endpoint_directory, preferred_browser_phone
from ..runtime.errors import service_error as _service_error


def service_browser_endpoint(
    hass: HomeAssistant,
    call: ServiceCall,
    *,
    strict: bool = False,
):
    """Resolve the logical HA/browser phone originating a service action."""
    registry = endpoint_directory(hass)
    device_id = str(call.data.get("device_id") or "").strip()
    endpoint = resolve_service_phone(registry, device_id, hass=hass) if device_id else preferred_browser_phone(hass)
    if endpoint is None:
        if device_id:
            raise _service_error(
                "Unknown Home Assistant phone device",
                "unknown_phone_device",
            )
        raise _service_error(
            "Select a Home Assistant phone",
            "phone_selection_required",
        )
    endpoint_id = endpoint.endpoint_id
    view = ha_client_endpoint(endpoint)
    if view is None:
        if strict or device_id:
            raise _service_error(
                "The selected Device is not a Home Assistant browser phone",
                "phone_not_browser",
            )
    return endpoint_id, view


def service_configured_endpoint(hass: HomeAssistant, call: ServiceCall):
    """Resolve one integration-owned browser or registrar-account phone."""
    registry = endpoint_directory(hass)

    device_id = str(call.data.get("device_id") or "").strip()
    endpoint = resolve_service_phone(registry, device_id, hass=hass) if device_id else preferred_browser_phone(hass)
    if endpoint is None:
        raise _service_error(
            (
                "Unknown Home Assistant phone device"
                if device_id
                else "Select a Home Assistant phone"
            ),
            "unknown_phone_device" if device_id else "phone_selection_required",
        )
    if endpoint.kind not in {EndpointKind.BROWSER, EndpointKind.SIP_ACCOUNT}:
        raise _service_error(
            "The selected Device is not an integration-owned phone",
            "phone_not_integration_owned",
        )
    return endpoint.endpoint_id, replace(endpoint, device_id=endpoint.ha_device_id)


def browser_endpoint_name(
    hass: HomeAssistant,
    endpoint_id: str,
    endpoint=None,
) -> str:
    """Return the stable display name of a browser phone."""
    del endpoint_id
    fallback = home_phone_name(hass)
    return str(getattr(endpoint, "name", "") or fallback).strip()


async def async_require_phone_service_control(
    hass: HomeAssistant,
    call: ServiceCall,
    *,
    endpoint=None,
    device: dict | None = None,
    action_entity_ids: tuple[str, ...] | None = None,
) -> None:
    """Apply per-phone HA permissions after the integration-wide boundary."""
    if endpoint is None and device is not None:
        registry = endpoint_directory(hass)
        endpoint = registry.by_device_id(str(device.get("device_id") or ""))
        if endpoint is not None and endpoint.account_device_id and action_entity_ids is not None:
            endpoint = None
        if endpoint is None:
            device_id = str(device.get("device_id") or "").strip()
            entities = frozenset(
                str(value)
                for value in (device.get("entities") or {}).values()
                if isinstance(value, str) and "." in value
            )
            # Resolution can precede roster discovery. Authorize against an
            # ephemeral descriptor instead of failing open on a global entity.
            endpoint = PhoneEndpoint(
                endpoint_id=str(
                    device.get("endpoint_username") or device.get("sip_uri_user") or device.get("endpoint_id") or device.get("route_id")
                ),
                name=str(device.get("name") or "ESP phone"),
                kind=EndpointKind.ESPHOME,
                device_id=device_id,
                entity_ids=entities,
                capabilities=frozenset({"audio", "dtmf"}),
            )
    if endpoint is not None:
        await async_require_service_endpoint_control(hass, call, endpoint)
    if action_entity_ids is not None:
        await async_require_service_entity_control(hass, call, action_entity_ids)
