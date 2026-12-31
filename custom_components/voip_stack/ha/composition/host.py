# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind the native integration operations to their typed public package hooks."""

from __future__ import annotations

from typing import TypeGuard

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import AnyDeviceEntry
from homeassistant.helpers.typing import ConfigType

from ..runtime.hooks import IntegrationHost
from ..configuration import migrations
from ..configuration.const import DOMAIN
from ..configuration.entry import is_contacts_entry
from . import integration
from ..runtime.entry import VoipStackConfigEntry, VoipStackRuntime


def _owns_entry[Data](entry: ConfigEntry[Data]) -> TypeGuard[VoipStackConfigEntry]:
    # HA can call migration and setup before it assigns runtime_data. After
    # setup the same native entry must carry this integration's actual state.
    state: object = getattr(entry, "runtime_data", None)
    return entry.domain == DOMAIN and (state is None or isinstance(state, VoipStackRuntime))


def _entry[Data](entry: ConfigEntry[Data]) -> VoipStackConfigEntry:
    if not _owns_entry(entry):
        raise ValueError("The configuration entry does not belong to this VoIP Stack runtime")
    return entry


class HomeAssistantHost:
    def validate(self, config: ConfigType) -> ConfigType:
        return integration.CONFIG_SCHEMA(config)

    async def setup(self, hass: HomeAssistant, config: ConfigType) -> bool:
        return await integration.async_setup(hass, config)

    # The phonebook entry only owns devices. It never reaches the PBX lifecycle,
    # which would stop calls when it unloads and delete contacts when it is removed.

    async def setup_entry[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data]) -> bool:
        if is_contacts_entry(entry):
            from ..entities.contact_entities import async_setup_contacts_entry
            return await async_setup_contacts_entry(hass, entry)
        return await integration.async_setup_entry(hass, _entry(entry))

    async def unload_entry[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data]) -> bool:
        if is_contacts_entry(entry):
            from ..entities.contact_entities import CONTACT_PLATFORMS
            return await hass.config_entries.async_unload_platforms(entry, CONTACT_PLATFORMS)
        return await integration.async_unload_entry(hass, _entry(entry))

    async def remove_entry[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data]) -> None:
        if not is_contacts_entry(entry):
            await integration.async_remove_entry(hass, _entry(entry))

    async def remove_device[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data],
                                  device: AnyDeviceEntry) -> bool:
        if is_contacts_entry(entry):
            from ..entities.contact_entities import async_remove_contact_device
            return await async_remove_contact_device(hass, device)
        return await integration.async_remove_config_entry_device(hass, _entry(entry), device)

    async def migrate_entry[Data](self, hass: HomeAssistant, entry: ConfigEntry[Data]) -> bool:
        return is_contacts_entry(entry) or await migrations.async_migrate_entry(hass, _entry(entry))


HOST: IntegrationHost = HomeAssistantHost()
