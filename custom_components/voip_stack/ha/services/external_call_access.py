# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Administrator-controlled, config-entry-backed trunk access for each phone."""

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..web.authorization import async_require_service_admin
from ..runtime.entry import require_runtime_data
from ..configuration.account_references import resolve_service_phone
from ..configuration.entry import config_entry
from ..configuration import account_policy


async def async_set_external_call_access(call: ServiceCall) -> dict:
    await async_require_service_admin(call.hass, call)
    runtime = require_runtime_data(call.hass)
    endpoint = resolve_service_phone(runtime.endpoints, call.data["device_id"], hass=call.hass)
    if endpoint is None:
        raise ServiceValidationError("Select a VoIP Stack phone, SIP account or discovered ESPHome phone")
    entry = config_entry(call.hass)
    if entry is None:
        raise ServiceValidationError("VoIP Stack is not configured")
    allowed = bool(call.data["allowed"])
    account_policy.async_update_external_call_access(call.hass, entry, endpoint.endpoint_id, allowed)
    return {"device_id": endpoint.device_id, "endpoint_id": endpoint.endpoint_id, "allowed": allowed}
