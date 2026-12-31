# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Private Assist commands scoped to a verified phone account."""

from __future__ import annotations

import probatio
from homeassistant.const import STATE_HOME, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.exceptions import HomeAssistantError

from ...pbx.account.phone_endpoint import EndpointAvailability, PhoneEndpoint
from ...pbx.call.origin import CallPermissions
from ...pbx.plan.roster import RosterError
from ..configuration.account_records import (
    account_identity, is_sip_account, phone_subentry_by_endpoint_id, validate_account_person,
)
from ..configuration.const import DOMAIN
from ..configuration.entry import config_entry
from ..directory.account_runtime import account_has_ha_receiver
from ..runtime.entry import registration_data, runtime_data, sip_registrar
from ..web.authorization import async_require_service_endpoint_read, async_require_service_read

QUEUE_DESCRIPTION = (
    "Identify the requested queue member and operation. Use the queue name or extension. "
    "Set member to 'other' for a named colleague or third person, 'self' only for the speaker. "
    "Change state only on explicit request. On queue_self_only explain that only the caller's own "
    "membership is supported. Never retry for the caller. queue_not_found means no matching "
    "queue is assigned to the caller. The queue may still exist."
)
FOUND_CONTACTS = 5
MOBILE_DESCRIPTION = (
    "Enable or disable forwarding to the calling account's own linked mobile. "
    "Never use this to call a contact's mobile. For that, use the call or transfer tool with number_type=mobile. "
    "Use unavailable for fallback or offline, no_answer for unanswered calls, busy for busy or DND, "
    "and always only when explicitly asked to forward all calls. Never supply a phone number."
)
QUEUE_PARAMETERS = {
    probatio.Required("queue"): str,
    probatio.Required("operation"): probatio.In(("status", "login", "logout", "pause", "resume")),
}
QUEUE_MEMBER = probatio.In(("self", "other"))
QUEUE_TOOL_PARAMETERS = {
    **QUEUE_PARAMETERS,
    probatio.Required("member", description="Whose queue membership did the speaker ask about?"): QUEUE_MEMBER,
}
MOBILE_PARAMETERS = {
    probatio.Required("condition"): probatio.In(("unavailable", "no_answer", "busy", "always")),
    probatio.Required("enabled"): bool,
}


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


async def account_command(hass, context, device_id, action, arguments):
    """Receive the calling device from the trusted origin, never from a voice slot."""
    if action == "self_dnd":
        return await set_self_dnd(hass, context, device_id, arguments.get("enabled"))
    if action == "self_queue":
        from .queue_commands import self_queue
        if arguments.get("member") != "self":
            return {"error": "queue_self_only"}
        return await self_queue(hass, context, device_id, arguments.get("queue"), arguments.get("operation"))
    if action == "self_mobile":
        from .mobile_commands import self_mobile
        return await self_mobile(hass, context, device_id, arguments.get("condition"), arguments.get("enabled"))
    return {"error": "unknown_origin"}


async def find_contact(hass, request, target, viewer=""):
    """Read the phonebook as everyone sees it, or as the exact phone that asked."""
    from ..web.phonebook_search import find_contacts

    target = str(target or "").strip()
    if not target:
        return {"error": "missing_target"}
    try:
        await async_require_service_read(hass, request)
    except HomeAssistantError:
        return {"error": "find_failed"}
    found = find_contacts(hass, target, viewer=viewer, limit=FOUND_CONTACTS)
    if found is None:
        return {"error": "find_failed"}
    return found if found["total"] else {"error": "not_found"}


async def shared_phone(hass, request, target):
    """Resolve one readable, shared line by name, extension or linked person."""
    runtime = runtime_data(hass)
    directory = runtime.directory if runtime else None
    if directory is None or directory.closed or not target:
        return None, "not_found"
    try:
        await async_require_service_read(hass, request)
        from .spoken_target import spoken_row
        row = spoken_row(directory, target)
        if row is None:
            from .transfer_policy import approved_person
            match = approved_person(hass, runtime, target, None)
            if match:
                row = directory.resolve(match.username)
                if row is not None and row.reference.endpoint_id != match.endpoint_id:
                    return None, "not_found"
        if (row is None or not directory.listing_current(row) or row.visible_to
                or not row.metadata.get("directory_shared", True)):
            return None, "not_found"
        endpoint = runtime.endpoints.get(row.reference.endpoint_id)
        if endpoint is None:
            return None, "not_found"
        await async_require_service_endpoint_read(hass, request, endpoint)
    except RosterError:
        return None, "ambiguous"
    except HomeAssistantError:
        return None, "not_found"
    return endpoint, row.display_name


async def phone_availability(hass, request, target):
    """Report phone state only, with the same read permissions as HA services."""
    endpoint, name = await shared_phone(hass, request, target)
    if endpoint is None:
        return {"error": name}
    status, registered = _phone_status(hass, endpoint)
    return {"target": name, "phone_status": status, "registered": registered,
            "busy": bool(endpoint.active_call_id), "dnd": endpoint.dnd}


def _phone_status(hass, endpoint):
    """Read the same live receive paths for internal and receptionist queries."""
    registrar = sip_registrar(hass)
    registered = bool(registrar and registrar.registered_contacts(endpoint.username))
    if endpoint.availability is EndpointAvailability.UNAVAILABLE:
        status = "offline"
    elif endpoint.dnd:
        status = "dnd"
    elif endpoint.active_call_id:
        status = "busy"
    elif endpoint.presence_away:
        status = "offline"
    elif registered:
        status = "registered"
    elif account_has_ha_receiver(hass, endpoint.endpoint_id):
        status = "receiver"
    else:
        status = "offline"
    return status, registered


def _current_account(hass, endpoint):
    """Accept only the current endpoint object selected by the authorized caller."""
    runtime = runtime_data(hass)
    if (runtime is None or not isinstance(endpoint, PhoneEndpoint)
            or runtime.endpoints.get(endpoint.endpoint_id) is not endpoint):
        return None
    entry = config_entry(hass)
    if entry is None or getattr(entry, "runtime_data", None) is not runtime:
        return None
    row = phone_subentry_by_endpoint_id(entry, endpoint.endpoint_id)
    if row is None or not is_sip_account(row) or not row.data.get("enabled", True):
        return None
    return row


def receptionist_availability(hass, endpoint):
    """Report one authorized account's phone status without any directory fields."""
    if _current_account(hass, endpoint) is None:
        return {"error": "not_found"}
    status, _ = _phone_status(hass, endpoint)
    return {"phone_status": status}


def assigned_person_state(hass, endpoint):
    """Use only the SIP account's assigned person, without disclosing their zone."""
    account = _current_account(hass, endpoint)
    if account is not None and endpoint.availability is not EndpointAvailability.UNAVAILABLE:
        try:
            person = account_identity(config_entry(hass), account)
            person = validate_account_person(hass, person)
        except ValueError:
            person = ""
        return hass.states.get(person) if person else None
    return None


def receptionist_presence(hass, endpoint):
    """Never include the person name, coordinates or zone in the tool response."""
    state = assigned_person_state(hass, endpoint)
    if state and state.state not in ("", STATE_UNKNOWN, STATE_UNAVAILABLE):
        return {"presence": "present" if state.state == STATE_HOME else "away"}
    return {"presence": "unknown"}
