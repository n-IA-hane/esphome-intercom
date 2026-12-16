# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authorized Home Assistant reads of the committed account state."""

from ..directory.phone_selectors import resolve_phone
from ..presentation.phone_state import phone_state
from ..web.authorization import async_require_service_endpoint_read


async def async_get_phone_state(call):
    endpoint = resolve_phone(call.hass, call.data["device_id"])
    await async_require_service_endpoint_read(call.hass, call, endpoint)
    return phone_state(call.hass, endpoint.endpoint_id)
