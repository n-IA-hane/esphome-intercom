# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Independent discovery and optional provisioning on the existing PBX runtime."""

from __future__ import annotations

import logging

from homeassistant.exceptions import HomeAssistantError

from ..configuration.physical_phone import discovery_enabled, provisioning_enabled
from ..runtime.entry import runtime_data


_LOGGER = logging.getLogger(__name__)


async def async_reconcile_physical_phone_runtime(hass, entry):
    runtime = entry.runtime_data
    if runtime_data(hass) is not runtime:
        return
    discovery = runtime.phone_discovery
    if not discovery_enabled(entry):
        if discovery is not None:
            runtime.phone_discovery = None
            await discovery.async_close()
    else:
        if discovery is None:
            from ..device.physical_phone_discovery import PhoneDiscovery

            runtime.phone_discovery = discovery = PhoneDiscovery(hass, entry)
        try:
            await discovery.async_start()
        except BaseException as error:
            await discovery.async_close()
            if runtime.phone_discovery is discovery:
                runtime.phone_discovery = None
            if not isinstance(error, (OSError, HomeAssistantError)):
                raise
            _LOGGER.warning("Phone discovery unavailable (%s)", type(error).__name__)
    if runtime_data(hass) is not runtime or entry.runtime_data is not runtime:
        return
    # Discovery-only never imports the catalog, delivery worker or HTTP views.
    if provisioning_enabled(entry) or runtime.physical_phones is not None:
        await async_reconcile_physical_phones(hass, entry)


async def async_reconcile_physical_phones(hass, entry):
    from ..device.physical_phone_provisioning import PHONE_PROVISIONING_CHANGED, PhysicalPhoneProvisioner

    runtime = entry.runtime_data
    manager = runtime.physical_phones
    if not provisioning_enabled(entry):
        if manager is not None:
            await manager.async_close(clear_assets=True)
            runtime.physical_phones = None
            hass.bus.async_fire(PHONE_PROVISIONING_CHANGED, {"phone_id": ""})
        return
    if manager is None:
        from ..device.physical_phone_http import async_register_physical_phone_http
        async_register_physical_phone_http(hass)
        from ..services.physical_phone_services import register_physical_phone_services, unregister_physical_phone_services
        runtime.physical_phones = manager = PhysicalPhoneProvisioner(
            hass, entry, remove_services=lambda: unregister_physical_phone_services(hass),
        )
        register_physical_phone_services(hass)
        await manager.async_start()
    else:
        await manager.async_reconcile()
