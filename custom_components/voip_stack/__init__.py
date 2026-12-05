"""Home Assistant loads this host only when it invokes a public integration hook."""

from __future__ import annotations

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .ha.runtime.hooks import IntegrationHost
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import AnyDeviceEntry
    from homeassistant.helpers.typing import ConfigType


def _host() -> IntegrationHost:
    from .ha.runtime.hooks import IntegrationHost

    module = import_module("custom_components.voip_stack.ha.composition.host")
    host: object = module.HOST
    if not isinstance(host, IntegrationHost):
        raise TypeError("The VoIP Stack Home Assistant host is incomplete")
    return host


def CONFIG_SCHEMA(config: ConfigType) -> ConfigType:
    return _host().validate(config)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    return await _host().setup(hass, config)


async def async_setup_entry[Data](hass: HomeAssistant, entry: ConfigEntry[Data]) -> bool:
    return await _host().setup_entry(hass, entry)


async def async_unload_entry[Data](hass: HomeAssistant, entry: ConfigEntry[Data]) -> bool:
    return await _host().unload_entry(hass, entry)


async def async_remove_entry[Data](hass: HomeAssistant, entry: ConfigEntry[Data]) -> None:
    await _host().remove_entry(hass, entry)


async def async_remove_config_entry_device[Data](hass: HomeAssistant, config_entry: ConfigEntry[Data],
                                                device_entry: AnyDeviceEntry) -> bool:
    return await _host().remove_device(hass, config_entry, device_entry)


async def async_migrate_entry[Data](hass: HomeAssistant, config_entry: ConfigEntry[Data]) -> bool:
    return await _host().migrate_entry(hass, config_entry)
