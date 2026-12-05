"""Load the integration's real service schemas without importing HA Core."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
from unittest.mock import patch
from types import SimpleNamespace

import voluptuous as vol

from .module_loader import load_voip_stack_module


ROOT = Path(__file__).resolve().parents[2]
SERVICES = ROOT / "custom_components" / "voip_stack" / "ha/services/services.py"


def _boolean(value: object) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on", "enable"}:
        return True
    if normalized in {"0", "false", "no", "off", "disable"}:
        return False
    raise vol.Invalid("invalid boolean value")


def load_service_schemas() -> dict[str, vol.Schema]:
    """Register services against a minimal HA facade and return their schemas."""

    # Load the actual pure configuration boundary and let services retain its
    # normal relative imports. The facade supplies HA registration, not policy.
    duration_config = load_voip_stack_module("ha.configuration.duration_config")
    configured_entry = SimpleNamespace(data=duration_config.initialize_duration_config({}))
    def media_selector(_config):
        return vol.Schema({
            vol.Required("media_content_id"): str,
            vol.Required("media_content_type"): str,
            vol.Optional("entity_id"): str,
            vol.Remove("metadata"): dict,
        })

    def unexpected_command(*args, **kwargs):
        raise AssertionError("Schema registration executed a service command")

    adapters = {
        "homeassistant.core": SimpleNamespace(
            HomeAssistant=object, ServiceCall=object,
            SupportsResponse=SimpleNamespace(OPTIONAL="optional", ONLY="only"),
        ),
        "homeassistant.helpers": SimpleNamespace(
            config_validation=SimpleNamespace(string=str, entity_id=str, boolean=_boolean),
        ),
        "homeassistant.helpers.selector": SimpleNamespace(MediaSelector=media_selector),
        "custom_components.voip_stack.ha.web.authorization": SimpleNamespace(
            async_require_service_admin=unexpected_command,
            async_require_service_control=unexpected_command,
        ),
    }
    spec = importlib.util.spec_from_file_location(
        "custom_components.voip_stack.ha.services.schema_test", SERVICES
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)

    schemas: dict[str, vol.Schema] = {}

    class ServiceRegistry:
        def async_register(
            self,
            _domain,
            service,
            _handler,
            *,
            schema=None,
            **_kwargs,
        ):
            if schema is not None:
                schemas[service] = schema

    hass = SimpleNamespace(
        services=ServiceRegistry(),
        config_entries=SimpleNamespace(async_entries=lambda _domain: [configured_entry]),
    )
    with patch.dict(sys.modules, adapters):
        spec.loader.exec_module(module)
        asyncio.run(module.async_register_services(hass, {}))
    return schemas


def schema_fields(schema: vol.Schema) -> set[str]:
    """Return the accepted top-level keys from a voluptuous service schema."""

    if isinstance(schema, vol.All):
        return set().union(*(schema_fields(validator) for validator in schema.validators
                             if isinstance(validator, (vol.Schema, vol.All))))
    fields: set[str] = set()
    for key in schema.schema:
        value = key.schema if isinstance(key, vol.Marker) else key
        fields.add(str(value))
    return fields
