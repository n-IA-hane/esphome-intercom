# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant commands for observing queues and editing their native settings."""

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..configuration.account_references import resolve_service_group_reference
from ..presentation.queue_activity import async_get_queue_activity, async_get_queue_metrics
from ..directory.phone_selectors import resolve_phone
from ..runtime.entry import get_queue_manager
from ..runtime.queues import EntryQueue
from ..web.authorization import async_require_service_admin
from .service_endpoints import async_require_phone_service_control


def _queue_manager(call: ServiceCall) -> EntryQueue:
    manager = get_queue_manager(call.hass)
    if manager is None:
        raise ServiceValidationError("Queues are unavailable")
    return manager


async def async_set_queue_agent_state(call: ServiceCall):
    endpoint = resolve_phone(call.hass, call.data["phone"])
    await async_require_phone_service_control(call.hass, call, endpoint=endpoint)
    queue_ref = resolve_service_group_reference(call.hass, call.data["queue"], kind="queue")
    manager = _queue_manager(call)
    try:
        manager.set_agent_state(queue_ref, endpoint.endpoint_id, call.data["state"], call.data.get("reason", ""))
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error


async def async_get_queue_state(call: ServiceCall):
    await async_require_service_admin(call.hass, call)
    queue_ref = resolve_service_group_reference(call.hass, call.data["queue"], kind="queue")
    manager = _queue_manager(call)
    phone = resolve_phone(call.hass, call.data["phone"]).endpoint_id if call.data.get("phone") else None
    try:
        return manager.get_state(queue_ref, phone)
    except ValueError as error:
        raise ServiceValidationError(str(error)) from error


async def async_configure_queue(call: ServiceCall):
    await async_require_service_admin(call.hass, call)
    queue_ref = resolve_service_group_reference(call.hass, call.data["queue"], kind="queue")
    manager = _queue_manager(call)
    try:
        changes = {key: value for key, value in call.data.items() if key != "queue"}
        if isinstance(changes.get("hold_media"), dict):
            changes["hold_media"] = changes["hold_media"]["media_content_id"]
        if "announcements" in changes:
            from ..configuration.queue_config import stored_prompts

            changes["announcements"] = stored_prompts(changes["announcements"])
        if "agent_levels" in changes:
            changes["agent_levels"] = [
                {"phone": resolve_phone(call.hass, row["phone"]).endpoint_id, "level": row["level"]}
                for row in changes["agent_levels"]]
        manager.configure(queue_ref, changes)
    except (ValueError, TypeError, KeyError) as error:
        raise ServiceValidationError(str(error)) from error


async def _queue_history(call, query):

    await async_require_service_admin(call.hass, call)
    data = dict(call.data)
    ref = str(resolve_service_group_reference(call.hass, data.pop("queue"), kind="queue")).strip()
    manager = get_queue_manager(call.hass)
    queue = manager.resolve(ref) if manager is not None else None
    identity = queue.queue_id if queue is not None else ref.removeprefix("service:queue:").removeprefix("queue:")
    if not identity:
        raise ServiceValidationError("Select a queue")
    return await query(call.hass, identity, **data)


async def async_get_queue_activity_service(call):
    return await _queue_history(call, async_get_queue_activity)


async def async_get_queue_metrics_service(call):
    return await _queue_history(call, async_get_queue_metrics)
