# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant boundary for persistent phone routing defaults."""

from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from ..configuration.phone_config import update_phone_policy
from ...pbx.account.phone_policy import DestinationKind, PhoneDestination
from ..runtime.entry import require_runtime_data, runtime_data
from ..web.authorization import async_authorize_selected_endpoint
from ...pbx.account.phone_endpoint import PhoneEndpoint
from ..configuration.account_references import resolve_public_phone, resolve_service_phone
from ..configuration.const import DOMAIN
from ..configuration.entry import config_entry
from ..configuration.mailbox_config import mailbox_settings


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

    def voicemail(target: str) -> PhoneDestination:
        destination = resolve_public_phone(registry, target, directory=directory) if target else endpoint
        if destination is None or not mailbox_settings(call.hass, destination.endpoint_id).get("enabled"):
            raise ServiceValidationError("Enable voicemail for the destination phone first",
                translation_domain=DOMAIN, translation_key="routing_mailbox_disabled")
        return PhoneDestination(DestinationKind.VOICEMAIL, destination.endpoint_id)

    def forward(target: str) -> PhoneDestination:
        destination = resolve_public_phone(registry, target, directory=directory)
        if destination is not None:
            if destination.endpoint_id == endpoint.endpoint_id:
                raise ServiceValidationError("A phone cannot forward to itself",
                    translation_domain=DOMAIN, translation_key="routing_self_forward")
            target = destination.endpoint_id
        return PhoneDestination(DestinationKind.CONTACT, target)

    updates = {}
    if "outbound_trunk" in call.data:
        from ..sip.trunk_selection import resolve_trunk_selector

        updates["outbound_trunk_id"] = resolve_trunk_selector(call.hass, call.data["outbound_trunk"])
    for field, slot in (
        ("forward_to", "always"),
        ("busy_to", "busy"),
        ("unavailable_to", "unavailable"),
    ):
        mailbox = field.removesuffix("_to") + "_mailbox"
        if mailbox in call.data:
            if field in call.data:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="routing_mailbox_conflict")
            target = str(call.data[mailbox]).strip()
            updates[slot] = voicemail(target) if target else None
            continue
        if field not in call.data:
            continue
        target = str(call.data[field]).strip()
        updates[slot] = forward(target) if target else None
    if "ringing_timeout" in call.data:
        updates["ringing_timeout"] = call.data["ringing_timeout"]
    if "no_answer_action" in call.data:
        if call.data["no_answer_action"] == "none":
            updates["no_answer"] = None
        elif call.data["no_answer_action"] == "hangup":
            updates["no_answer"] = PhoneDestination(DestinationKind.HANGUP)
        elif call.data["no_answer_action"] == "voicemail":
            updates["no_answer"] = voicemail(str(call.data.get("no_answer_to") or "").strip())
        else:
            target = str(call.data.get("no_answer_to") or "").strip()
            if not target:
                raise ServiceValidationError("Select a no-answer destination")
            updates["no_answer"] = forward(target)
    elif "no_answer_to" in call.data:
        raise ServiceValidationError("Select the forward or voicemail no-answer action with its destination")
    try:
        update_phone_policy(call.hass, entry, endpoint.endpoint_id, updates)
    except ValueError as err:
        if str(err) == "phone_forward_loop":
            raise ServiceValidationError("The unconditional forwarding rules form a loop") from err
        raise ServiceValidationError(str(err)) from err
    # Use the established ESPHome API delivery path, including remote devices.
    from ..runtime.phonebook import async_refresh_directory as _refresh_directory

    await _refresh_directory(call.hass)
