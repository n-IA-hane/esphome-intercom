# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant service adapter for physical ESPHome phones."""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..configuration.const import DOMAIN
from ..directory.device_resolver import get_resolver
from ...pbx.account.phone_endpoint import EndpointKind
from ..runtime.entry import endpoint_directory
from ..directory.esphome_phone_inventory import _get_voip_devices

_LOGGER = logging.getLogger(__name__)


def _registry_endpoint(hass: HomeAssistant, selector: str):
    """Resolve a selected logical phone without assuming its transport."""
    registry = endpoint_directory(hass)
    by_device_id = getattr(registry, "by_device_id", None)
    endpoint = by_device_id(selector) if callable(by_device_id) else None
    resolve = getattr(registry, "resolve", None)
    if endpoint is None and callable(resolve):
        try:
            endpoint = resolve(selector)
        except (KeyError, ValueError):
            return None
    return endpoint


async def async_call_action(
    hass: HomeAssistant,
    device: dict,
    action: str,
    data: dict | None = None,
    *,
    context=None,
) -> None:
    """Invoke a native ESPHome action exposed by the selected SIP phone."""
    route_id = str(device.get("route_id") or "").strip()
    if not route_id:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="esphome_route_missing",
            translation_placeholders={
                "phone": str(device.get("name") or "ESPHome phone")
            },
        )
    service = f"{route_id}_{action}"
    if not hass.services.has_service("esphome", service):
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="esphome_action_missing",
            translation_placeholders={
                "phone": str(device.get("name") or "ESPHome phone"),
                "action": action,
            },
        )
    await hass.services.async_call(
        "esphome",
        service,
        data or {},
        blocking=True,
        context=context,
    )
    _LOGGER.debug("ESP SIP phone %s action=%s", device.get("name"), action)


def has_action(hass: HomeAssistant, device: dict, action: str) -> bool:
    """Return whether an ESP phone exposes one native action."""
    route_id = str(device.get("route_id") or "").strip()
    return bool(
        route_id
        and hass.services.has_service("esphome", f"{route_id}_{action}")
    )


async def async_resolve_target_device(
    hass: HomeAssistant,
    call: ServiceCall,
) -> dict | None:
    """Resolve a Home Assistant service target to an ESP phone."""
    return await get_resolver(hass).resolve_target(call)


async def async_resolve_source_device(
    hass: HomeAssistant,
    call: ServiceCall,
    *,
    selector: str = "",
) -> dict | None:
    """Resolve the explicit physical source of a phone action."""
    source = str(selector or call.data.get("device_id") or "").strip()
    if not source:
        return None
    devices = await _get_voip_devices(hass)
    endpoint = _registry_endpoint(hass, source)
    hardware = endpoint is not None and (endpoint.kind is EndpointKind.ESPHOME or bool(endpoint.account_device_id))
    wanted = (endpoint.device_id if hardware else source).lower()
    for device in devices:
        if (
            str(device.get("device_id") or "").lower() == wanted
            or str(device.get("name") or "").lower() == wanted
            or str(device.get("route_id") or "").lower() == wanted
            or str(device.get("host") or "").lower() == wanted
        ):
            return device

    # The registry keeps the ESP identity while its live endpoint is missing.
    # Do not pass that physical phone to the browser adapter.
    if hardware:
        name = str(getattr(endpoint, "name", "") or "ESPHome phone")
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="phone_unavailable",
            translation_placeholders={"phone": name},
        )
    return None
