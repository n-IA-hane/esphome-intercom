# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Change one incoming call rule on the verified caller's SIP account."""

from homeassistant.core import Context, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from ...pbx.account.phone_policy import DestinationKind, PhoneDestination
from ..configuration.const import DOMAIN
from ..configuration.entry import config_entry
from ..configuration.linked_numbers import linked_numbers, selected_number
from ..configuration.phone_config import persisted_phone_policy, update_phone_policy
from ..runtime import phonebook
from ..runtime.entry import runtime_data
from ..web.authorization import async_authorize_selected_endpoint
from .account_commands import _current_account


async def self_mobile(hass, context, device_id, condition: str, enabled: bool) -> dict:
    """Keep both the linked mobile and its stable key out of Assist responses."""
    failed = {"error": "mobile_failed"}
    if (not isinstance(context, Context) or not isinstance(device_id, str) or not device_id
            or type(enabled) is not bool or condition not in ("unavailable", "busy", "no_answer", "always")):
        return failed
    entry, runtime = config_entry(hass), runtime_data(hass)
    if entry is None or runtime is None:
        return failed
    selected = runtime.endpoints.by_device_id(device_id)
    record = _current_account(hass, selected)
    if record is None or selected.ha_device_id != device_id:
        return failed

    def current_account():
        # A login or a device can be reassigned while HA resolves the user.
        current = runtime.endpoints.by_device_id(device_id)
        row = _current_account(hass, current)
        if (config_entry(hass) is not entry or runtime_data(hass) is not runtime
                or row is None or row.subentry_id != record.subentry_id
                or current.endpoint_id != selected.endpoint_id or current.ha_device_id != device_id):
            raise ServiceValidationError("The calling phone changed")
        return current

    try:
        # set_phone_settings accepts public targets only. Use its authorization
        # and policy writer with the same typed destination as Incoming calls.
        request = ServiceCall(hass, DOMAIN, "set_phone_settings", {"device_id": device_id}, context)
        endpoint = await async_authorize_selected_endpoint(hass, request, current_account)
        policy = persisted_phone_policy(entry.subentries[record.subentry_id].data)
        existing = getattr(policy, condition)
        result = {"condition": condition, "enabled": enabled}
        if existing is not None and existing.kind is not DestinationKind.MOBILE:
            return {"error": "mobile_conflict"}
        if existing is None and not enabled:
            return result
        numbers = linked_numbers(entry, runtime, record.subentry_id)
        mobiles = [item for item in numbers.values() if item.kind == "mobile"]
        if existing is not None:
            # An explicit choice survives a second mobile, never an unlink.
            if existing.target not in numbers:
                return {"error": "mobile_missing"}
            if numbers[existing.target].kind != "mobile":
                return {"error": "mobile_conflict"}
            if enabled:
                return result
            destination = None
        else:
            if not mobiles:
                return {"error": "mobile_missing"}
            if len(mobiles) != 1:
                return {"error": "mobile_ambiguous"}
            destination = PhoneDestination(DestinationKind.MOBILE, mobiles[0].number_id)
        update_phone_policy(hass, entry, endpoint.endpoint_id, {condition: destination})
        await phonebook.async_refresh_directory(hass)
        # A concurrent account edit during delivery must not get a stale confirmation.
        if getattr(current_account().policy, condition) != destination:
            return failed
        if destination and not selected_number(entry, runtime, endpoint.endpoint_id, destination.target):
            return {"error": "mobile_missing"}
        return result
    except (HomeAssistantError, ValueError):
        return failed
