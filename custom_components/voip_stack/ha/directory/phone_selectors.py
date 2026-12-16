# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve native device selectors and public phone identities in the entry directory."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from ..runtime.entry import endpoint_directory, preferred_browser_phone

from ..configuration.account_references import resolve_service_phone
from ...pbx.account.phone_endpoint import PhoneEndpoint


def resolve_phone(hass, selector: str) -> PhoneEndpoint:
    from ..runtime.entry import require_runtime_data

    directory = require_runtime_data(hass).endpoints
    endpoint = resolve_service_phone(directory, selector, allow_internal=True, hass=hass)
    if endpoint is None:
        raise ServiceValidationError("Select an existing phone")
    return endpoint


def browser_endpoint(hass: HomeAssistant, endpoint_id: object):
    registry = endpoint_directory(hass)
    selector = str(endpoint_id or "").strip()
    endpoint = registry.get(selector) if registry is not None and selector else None
    from ...pbx.account.phone_endpoint import ha_client_endpoint
    return ha_client_endpoint(endpoint)


def browser_endpoint_id(
    hass: HomeAssistant,
    *,
    endpoint_id: object = "",
    device_id: object = "",
    entity_id: object = "",
) -> str:
    """Resolve endpoint, Device or Entity selectors to one browser phone."""

    def _values(raw: object) -> tuple[str, ...]:
        if isinstance(raw, (list, tuple, set, frozenset)):
            values = raw
        else:
            values = (raw,)
        return tuple(text for value in values if (text := str(value or "").strip()))

    explicit = str(endpoint_id or "").strip()
    registry = endpoint_directory(hass)
    selected_ids: set[str] = set()
    unresolved: list[str] = []

    def _by_current_entity_id(entity_id: str):
        endpoint = registry.by_entity_id(entity_id) if registry is not None else None
        if endpoint is not None:
            return endpoint
        # Entity IDs are user-renamable. Resolve the live Entity Registry row
        # back through its Device instead of relying solely on the ID captured
        # when the entity was first added.
        try:
            from homeassistant.helpers import entity_registry as er

            entity_entry = er.async_get(hass).async_get(entity_id)
        except (AttributeError, ImportError):
            entity_entry = None
        device = str(getattr(entity_entry, "device_id", "") or "")
        return (
            registry.by_device_id(device) if registry is not None and device else None
        )

    for device in _values(device_id):
        endpoint = registry.by_device_id(device) if registry is not None else None
        if endpoint is None or not endpoint.supports_ha_client:
            unresolved.append(device)
            continue
        selected_ids.add(endpoint.endpoint_id)

    for entity in _values(entity_id):
        endpoint = _by_current_entity_id(entity)
        if endpoint is None or not endpoint.supports_ha_client:
            unresolved.append(entity)
            continue
        selected_ids.add(endpoint.endpoint_id)

    if explicit:
        resolved_id = explicit
        if registry is not None:
            from ..configuration.account_references import resolve_ha_endpoint
            from ..configuration.entry import config_entry
            endpoint = resolve_ha_endpoint(registry, resolved_id, entry=config_entry(hass))
            if endpoint is None or not endpoint.supports_ha_client:
                raise ValueError(f"Unknown Home Assistant phone endpoint: {explicit}")
            # EndpointRegistry lookup is case-insensitive; every downstream
            # store, event and presence key must nevertheless use the stable
            # canonical identity owned by the registry.
            resolved_id = endpoint.endpoint_id
        else:
            raise ValueError(f"Unknown Home Assistant phone endpoint: {explicit}")
        if unresolved:
            raise ValueError(
                "Unknown Home Assistant phone selector: " + ", ".join(unresolved)
            )
        if selected_ids and selected_ids != {resolved_id}:
            raise ValueError(
                f"Home Assistant phone endpoint {explicit} does not match the "
                "selected Device or Entity"
            )
        return resolved_id

    if unresolved:
        raise ValueError(
            "Unknown Home Assistant phone selector: " + ", ".join(unresolved)
        )
    if len(selected_ids) > 1:
        raise ValueError("Selected Devices or Entities belong to different HA phones")
    if not selected_ids:
        endpoint = preferred_browser_phone(hass)
        if endpoint is None:
            raise ValueError("Select a Home Assistant phone")
        return endpoint.endpoint_id
    return next(iter(selected_ids))
