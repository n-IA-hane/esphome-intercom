# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Assist queue commands for the account identified by the calling device."""

from __future__ import annotations

from unicodedata import decimal, normalize

from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError

from ...apps.queue.coordinator import AGENT_STATES
from ...pbx.account.identity import normalize_roster_key
from ...pbx.account.phone_endpoint import EndpointAvailability
from ..configuration.const import DOMAIN
from ..runtime.entry import runtime_data
from ..web.authorization import (
    async_require_service_control, async_require_service_endpoint_control,
    async_require_service_endpoint_read, async_require_service_read,
)

_REQUESTED_STATE = {
    "login": "available",
    "logout": "logged_out",
    "pause": "paused",
    "resume": "available",
}


def _spoken_key(text: str) -> str:
    """Keep leading zeroes across digit scripts and tolerate omitted accents."""
    key = normalize_roster_key(normalize("NFKD", text))
    return "".join(str(decimal(char, char)) for char in key)


async def self_queue(hass: HomeAssistant, context: Context, device_id: str,
                     queue: str, operation: str) -> dict[str, str]:
    """Read or set one existing membership without selecting a phone by name."""
    failed = {"error": "queue_failed"}
    if (not isinstance(context, Context) or not isinstance(device_id, str) or not device_id
            or not isinstance(operation, str) or operation not in (*_REQUESTED_STATE, "status")):
        return failed
    runtime = runtime_data(hass)
    if runtime is None or (manager := runtime.queues) is None or manager.closed:
        return failed
    caller = runtime.endpoints.by_device_id(device_id)
    if (caller is None or caller.ha_device_id != device_id
            or caller.availability is EndpointAvailability.UNAVAILABLE):
        return failed

    desired = _REQUESTED_STATE.get(operation)
    try:
        if desired is None:
            # Only read this account's own state, never the full queue report.
            request = ServiceCall(hass, DOMAIN, "get_phone_state", {"device_id": device_id}, context)
            await async_require_service_read(hass, request)
            await async_require_service_endpoint_read(hass, request, caller)
        else:
            request = ServiceCall(hass, DOMAIN, "set_queue_agent_state", {"phone": device_id}, context)
            await async_require_service_control(hass, request)
            await async_require_service_endpoint_control(hass, request, caller)
    except HomeAssistantError:
        return failed

    # A device may have been reassigned during the HA user lookup. Keep the
    # authorized account and commit through the same queue owner without yielding.
    if (runtime_data(hass) is not runtime or runtime.queues is not manager or manager.closed
            or runtime.endpoints.by_device_id(device_id) is not caller):
        return failed

    key = _spoken_key(queue) if isinstance(queue, str) else ""
    matches = [row for row in manager.definitions.values()
               if key and key in {_spoken_key(row.name), _spoken_key(row.extension)}]
    if not any(caller.endpoint_id in row.members for row in matches):
        return {"error": "queue_not_found"}
    if len(matches) != 1:
        return {"error": "queue_ambiguous"}
    selected = matches[0]
    state = manager.agent_states.get(selected.queue_id, {}).get(caller.endpoint_id)
    if state is None or state not in AGENT_STATES:
        return failed
    if desired is not None and desired != state:
        try:
            manager.set_agent_state(selected.queue_id, caller.endpoint_id, desired)
        except (HomeAssistantError, ValueError):
            return failed
        state = desired
    return {"queue": selected.name, "state": state}
