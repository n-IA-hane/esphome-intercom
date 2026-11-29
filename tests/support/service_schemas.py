"""Load the integration's real service schemas without importing HA Core."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import voluptuous as vol

from .module_loader import load_voip_stack_module


ROOT = Path(__file__).resolve().parents[2]
SERVICES = ROOT / "custom_components" / "voip_stack" / "services.py"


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
    duration_config = load_voip_stack_module("duration_config")
    configured_entry = SimpleNamespace(data=duration_config.initialize_duration_config({}))
    source = SERVICES.read_text()
    source = source.replace(
        "from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse\n",
        "HomeAssistant = object\nServiceCall = object\n"
        "SupportsResponse = SimpleNamespace(OPTIONAL='optional', ONLY='only')\n",
    )
    source = source.replace(
        "from homeassistant.helpers import config_validation as cv\n",
        "",
    )
    source = source.replace(
        "from .authorization import (\n"
        "    async_require_service_admin,\n"
        "    async_require_service_control,\n"
        ")\n",
        "async def async_require_service_admin(_hass, _call):\n"
        "    return None\n\n"
        "async def async_require_service_control(_hass, _call):\n"
        "    return None\n",
    )
    source = source.replace(
        "from .const import DOMAIN\n",
        'DOMAIN = "voip_stack"\n',
    )
    source = source.replace(
        "    from homeassistant.helpers.selector import MediaSelector\n",
        "",
    )
    source = source.replace(
        "from homeassistant.helpers.selector import MediaSelector\n",
        "",
    )
    # HA runtime tests exercise the actual selector. This facade only keeps
    # non-HA service/field contract tests independent from HA dependencies.
    namespace = {
        "__name__": "voip_stack_services_schema_test",
        "__package__": duration_config.__package__,
        "SimpleNamespace": SimpleNamespace,
        "MediaSelector": lambda _config: vol.Schema({
            vol.Required("media_content_id"): str,
            vol.Required("media_content_type"): str,
            vol.Optional("entity_id"): str,
            vol.Remove("metadata"): dict,
        }),
        "cv": SimpleNamespace(
            string=str,
            entity_id=str,
            boolean=_boolean,
        ),
    }
    exec(compile(source, str(SERVICES), "exec"), namespace)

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
    asyncio.run(namespace["async_register_services"](hass, {}))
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
