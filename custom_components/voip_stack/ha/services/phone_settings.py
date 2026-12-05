"""Home Assistant boundary for persistent phone routing defaults."""

from dataclasses import replace

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..configuration.phone_config import update_phone_policy
from ...pbx.account.phone_policy import DestinationKind, PhoneDestination
from ..runtime.entry import require_runtime_data, runtime_data
from ..web.authorization import async_authorize_selected_endpoint
from ...pbx.account.phone_endpoint import PhoneEndpoint
from ..configuration.account_references import resolve_public_phone, resolve_service_phone
from ..configuration.entry import config_entry


async def async_set_phone_settings(call: ServiceCall) -> None:
    """Change future-call defaults without taking control of an active call."""
    entry = config_entry(call.hass)
    if entry is None:
        raise ServiceValidationError("VoIP Stack configuration is unavailable")
    runtime = require_runtime_data(call.hass)
    registry = runtime.endpoints
    selector = call.data["device_id"]
    selected = resolve_service_phone(registry, selector, hass=call.hass)
    if selected is None:
        raise ServiceValidationError("Select an existing VoIP phone")

    def current_account() -> PhoneEndpoint:
        if config_entry(call.hass) is not entry or runtime_data(call.hass) is not runtime:
            raise ServiceValidationError("Phone configuration changed during the settings request")
        current = resolve_service_phone(registry, selector, hass=call.hass)
        if current is None or current.endpoint_id != selected.endpoint_id:
            raise ServiceValidationError("The selected phone changed during the settings request")
        return current

    endpoint = await async_authorize_selected_endpoint(call.hass, call, current_account)
    directory = runtime.directory
    updates = {}
    if "outbound_trunk" in call.data:
        from ..sip.trunk_selection import resolve_trunk_selector

        updates["outbound_trunk_id"] = resolve_trunk_selector(call.hass, call.data["outbound_trunk"])
    for field, slot in (
        ("forward_to", "always"),
        ("busy_to", "busy"),
        ("unavailable_to", "unavailable"),
    ):
        if field not in call.data:
            continue
        target = str(call.data[field]).strip()
        destination = resolve_public_phone(registry, target, directory=directory) if target else None
        if destination is not None:
            if destination.endpoint_id == endpoint.endpoint_id:
                raise ServiceValidationError("A phone cannot forward to itself")
            target = destination.endpoint_id
        updates[slot] = PhoneDestination(DestinationKind.CONTACT, target) if target else None
    if "ringing_timeout" in call.data:
        updates["ringing_timeout"] = call.data["ringing_timeout"]
    if "no_answer_action" in call.data:
        if call.data["no_answer_action"] == "none":
            updates["no_answer"] = None
        elif call.data["no_answer_action"] == "hangup":
            updates["no_answer"] = PhoneDestination(DestinationKind.HANGUP)
        elif call.data["no_answer_action"] == "voicemail":
            from ..configuration.mailbox_config import mailbox_settings
            target = str(call.data.get("no_answer_to") or "").strip()
            destination = resolve_public_phone(registry, target, directory=directory) if target else endpoint
            if destination is None or not mailbox_settings(call.hass, destination.endpoint_id).get("enabled"):
                raise ServiceValidationError("Enable voicemail for the destination phone first")
            updates["no_answer"] = PhoneDestination(DestinationKind.VOICEMAIL, destination.endpoint_id)
        else:
            target = str(call.data.get("no_answer_to") or "").strip()
            if not target:
                raise ServiceValidationError("Select a no-answer destination")
            destination = resolve_public_phone(registry, target, directory=directory)
            if destination is not None:
                if destination.endpoint_id == endpoint.endpoint_id:
                    raise ServiceValidationError("A phone cannot forward to itself")
                target = destination.endpoint_id
            updates["no_answer"] = PhoneDestination(DestinationKind.CONTACT, target)
    elif "no_answer_to" in call.data:
        raise ServiceValidationError("Select the forward or voicemail no-answer action with its destination")
    try:
        policy = replace(endpoint.policy, **updates)
    except ValueError as err:
        raise ServiceValidationError(str(err)) from err
    visited = {endpoint.endpoint_id}
    current = policy.always
    while current is not None and current.kind is DestinationKind.CONTACT:
        target = registry.resolve(current.target, namespace="endpoint_id")
        if target is None:
            target = resolve_public_phone(registry, current.target, directory=directory)
        if target is None:
            break
        if target.endpoint_id in visited:
            raise ServiceValidationError("The unconditional forwarding rules form a loop")
        visited.add(target.endpoint_id)
        current = target.policy.always
    update_phone_policy(call.hass, entry, endpoint, policy)
    # Use the established ESPHome API delivery path, including remote devices.
    from ..runtime.phonebook import async_refresh_directory as _refresh_directory

    await _refresh_directory(call.hass)
