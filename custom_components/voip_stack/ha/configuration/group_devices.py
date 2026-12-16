# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Apply the native HA device block independently of the group's saved switch."""

from __future__ import annotations


def group_device_enabled(hass, identifier: str) -> bool:
    """An absent device can be a new group being enrolled in the registry."""
    if hass is None:
        return True
    from homeassistant.helpers import device_registry as dr
    from .entry import config_entry
    from .const import DOMAIN

    entry = config_entry(hass)
    if entry is None:
        return True
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)
    return device is None or device.disabled_by is None


def watch_group_devices(hass, entry):
    """Update admission and the phone directory without changing the saved policy."""
    from homeassistant.helpers import device_registry as dr
    from ..runtime.phonebook import async_refresh_directory

    registry = dr.async_get(hass)
    runtime = entry.runtime_data

    async def changed(event):
        data = event.data
        if data["action"] != "update" or "disabled_by" not in data["changes"]:
            return
        device = registry.async_get(data["device_id"])
        if device is None or device.config_entry_id != entry.entry_id or entry.runtime_data is not runtime:
            return
        row = entry.subentries.get(device.config_subentry_id)
        if row is None or row.subentry_type not in {"group", "paging"}:
            return
        if row.data.get("kind") == "queue" and runtime.queues is not None:
            runtime.queues.refresh()
        await async_refresh_directory(hass)

    entry.async_on_unload(hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, changed))
