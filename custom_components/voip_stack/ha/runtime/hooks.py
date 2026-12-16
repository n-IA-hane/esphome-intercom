# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Typed public Home Assistant hooks supplied by the integration composition."""

from __future__ import annotations

from typing import Protocol, TYPE_CHECKING, runtime_checkable

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.device_registry import AnyDeviceEntry
    from homeassistant.helpers.typing import ConfigType


@runtime_checkable
class IntegrationHost(Protocol):
    """Home Assistant's public hook signatures, before entry-specific runtime setup."""

    def validate(self, config: ConfigType) -> ConfigType: ...
    async def setup(self, hass: HomeAssistant, config: ConfigType) -> bool: ...
    async def setup_entry[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data]) -> bool: ...
    async def unload_entry[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data]) -> bool: ...
    async def remove_entry[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data]) -> None: ...
    async def remove_device[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data],
                                  device: AnyDeviceEntry) -> bool: ...
    async def migrate_entry[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data]) -> bool: ...
