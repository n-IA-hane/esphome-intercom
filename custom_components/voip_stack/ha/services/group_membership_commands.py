# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Authorize group membership service requests against their captured HA entry."""

from homeassistant.exceptions import ServiceValidationError

from ...pbx.account.membership import membership_value
from ..configuration.entry import config_entry
from ..configuration.group_updates import set_phone_memberships
from ..runtime.entry import require_runtime_data, runtime_data


async def async_set_phone_queues(call):
    """Persist declarations without changing existing login or pause records."""
    await _async_membership_service(call, "queues", call.data["queues"])


async def async_set_phone_memberships_service(call):
    await _async_membership_service(call, call.data["field"], call.data["value"])


async def _async_membership_service(call, field, value):
    from ..directory.phone_selectors import resolve_phone
    from .service_endpoints import async_require_phone_service_control
    from ..configuration.account_references import resolve_service_group_reference

    entry = config_entry(call.hass)
    if entry is None:
        raise ServiceValidationError("VoIP Stack configuration is unavailable")
    runtime = require_runtime_data(call.hass)
    endpoint = resolve_phone(call.hass, str(call.data["phone"]))

    def require_current_entry() -> None:
        if config_entry(call.hass) is not entry or runtime_data(call.hass) is not runtime:
            raise ServiceValidationError("Phone configuration changed during the membership request")

    await async_require_phone_service_control(call.hass, call, endpoint=endpoint)
    require_current_entry()
    values = [item.strip() for item in value.split(',') if item.strip()] if isinstance(value, str) else value
    if not isinstance(values, (list, tuple)):
        raise ServiceValidationError('Select the configured groups for this account')
    kind = {'paging_groups': 'paging', 'queues': 'queue', 'ring_group': 'ring', 'conference_group': 'conference'}[field]
    adapted = [resolve_service_group_reference(call.hass, item, kind, strict=True) for item in values]
    value = adapted
    if field == "paging_groups":
        from ..web.authorization import async_require_service_admin
        from ..configuration.paging_config import update_phone_paging_groups

        # Receiving announcements is an administrative assignment, never self-enrollment.
        await async_require_service_admin(call.hass, call)
        try:
            # HA starts update listeners eagerly. Reuse their reconciliation lock
            # so they see every canonical group in this one membership change.
            async with runtime.group_update_lock:
                require_current_entry()
                changed = update_phone_paging_groups(call.hass, entry, endpoint.endpoint_id, value)
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        observer = runtime.services.get("phone_state") if runtime.sip is not None else None
        if changed and observer is not None:
            observer.refresh()
        return
    try:
        desired = membership_value(field, value)
        set_phone_memberships(call.hass, entry, endpoint.endpoint_id, field, desired, allow_create=False)
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
