# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Private Assist commands scoped to a verified phone account."""

from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError

from ...pbx.account.phone_endpoint import EndpointAvailability
from ...pbx.call.origin import CallPermissions
from ...pbx.plan.roster import RosterError
from ..configuration.const import DOMAIN
from ..directory.account_runtime import account_has_ha_receiver
from ..runtime.entry import registration_data, runtime_data, sip_registrar
from ..web.authorization import async_require_service_endpoint_read, async_require_service_read


def internal_caller(hass, session, application):
    """Use admitted identity only. A displayed number is never authority."""
    profile = application.profile
    if (application.telephone_agent is not None or not profile or profile.receptionist
            or not registration_data(hass).assist_intents):
        return None
    origin = session.routing_origin
    permissions = CallPermissions.for_session(session)
    if (origin.ingress != "extension" or origin.inbound_trunk_id
            or permissions.external_participant or permissions.registration_only_caller):
        return None
    endpoint = runtime_data(hass).endpoints.get(session.participants.source_endpoint_id)
    if endpoint is None or endpoint.availability is EndpointAvailability.UNAVAILABLE:
        return None
    if origin.origin == "ha":
        return endpoint
    if (origin.origin == "extension" and origin.original_caller_account_username
            and origin.original_caller_account_username.casefold() == endpoint.username.casefold()):
        return endpoint
    return None


async def set_self_dnd(hass, context, device_id, enabled):
    """Keep persistence and control permissions on the existing HA action."""
    if not device_id or type(enabled) is not bool:
        return {"error": "dnd_failed"}
    try:
        await hass.services.async_call(DOMAIN, "set_dnd", {"device_id": device_id, "dnd": enabled},
                                       blocking=True, context=context)
    except (HomeAssistantError, ValueError):
        return {"error": "dnd_failed"}
    return {"dnd": enabled}


async def phone_availability(hass, request, target):
    """Report phone state only, with the same read permissions as HA services."""
    runtime = runtime_data(hass)
    directory = runtime.directory if runtime else None
    if directory is None or directory.closed or not target:
        return {"error": "not_found"}
    try:
        await async_require_service_read(hass, request)
        row = directory.resolve(target)
        if (row is None or not directory.listing_current(row) or row.visible_to
                or not row.metadata.get("directory_shared", True)):
            return {"error": "not_found"}
        endpoint = runtime.endpoints.get(row.reference.endpoint_id)
        if endpoint is None:
            return {"error": "not_found"}
        await async_require_service_endpoint_read(hass, request, endpoint)
    except RosterError:
        return {"error": "ambiguous"}
    except HomeAssistantError:
        return {"error": "not_found"}
    registrar = sip_registrar(hass)
    registered = bool(registrar and registrar.registered_contacts(endpoint.username))
    if endpoint.availability is EndpointAvailability.UNAVAILABLE:
        status = "offline"
    elif endpoint.dnd:
        status = "dnd"
    elif endpoint.active_call_id:
        status = "busy"
    elif registered:
        status = "registered"
    elif account_has_ha_receiver(hass, endpoint.endpoint_id):
        status = "receiver"
    else:
        status = "offline"
    return {"target": row.display_name, "phone_status": status, "registered": registered,
            "busy": bool(endpoint.active_call_id), "dnd": endpoint.dnd}
