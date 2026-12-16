# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Match admitted automation events to their selected native contact."""

from __future__ import annotations

from homeassistant.exceptions import ServiceValidationError

from ...pbx.plan.directory import DirectoryService
from ...pbx.plan.roster import RosterEntry
from ..configuration.contact_devices import (
    automation_contact_id_for_device, automation_contact_id_for_entity, automation_contact_records,
)
from ..runtime.event_types import automation_event_type


def resolve_automation_contact_selection(hass, options) -> RosterEntry:
    """Validate one context-bound trigger selection against its actual owner."""
    from ..configuration.entry import config_entry

    selected = [key for key in ("destination_device", "destination_entity") if options.get(key)]
    manual = ("destination", "destination_account", "destination_number", "destination_extension",
              "destination_range_end")
    if (len(selected) != 1 or any(options.get(key) for key in manual)
            or options.get("destination_match", "exact") != "exact"):
        raise ValueError("Choose one Automation contact device or call event, without a manual destination filter")
    entry = config_entry(hass)
    if entry is None:
        raise ValueError("The PBX is not configured")
    key = selected[0]
    resolver = automation_contact_id_for_device if key == "destination_device" else automation_contact_id_for_entity
    identity = resolver(hass, options[key], entry.entry_id)
    if identity is None:
        raise ValueError("Select an enabled Automation contact device or call event")
    contact = automation_contact_records(entry).get(identity)
    if contact is None or not contact.enabled:
        raise ValueError("The Automation contact is unavailable")
    return contact


def automation_request_is_admitted(hass, payload) -> bool:
    """A live application request needs its current admitted application."""
    from ..runtime.entry import runtime_data

    runtime = runtime_data(hass)
    registry = runtime.sip if runtime is not None else None
    call_id = str(payload.get("call_id") or "")
    if registry is None or registry.get_session(call_id) is None:
        return True  # External and historical observations keep their contract.
    application = registry.resource_for(call_id, "automation")
    if application is None or application.outgoing:
        return False
    try:
        application.require_current(int(payload.get("generation") or 0))
    except (ServiceValidationError, TypeError, ValueError):
        return False
    # A retained application may still own its fallback media while the next
    # Dial prepares. Its old request cannot start another automation then.
    receipt = application.commit_receipt
    return receipt is not None and receipt.current


def automation_contact_matches_destination(hass, contact: RosterEntry, payload) -> bool:
    """Match a real incoming application, not mutable Event Entity state."""
    if automation_event_type(payload) == "account_offered":
        return False

    from ..runtime.entry import runtime_data

    runtime = runtime_data(hass)
    registry = runtime.sip if runtime is not None else None
    if (automation_event_type(payload) in {"ringing", "automation_requested"}
            and not automation_request_is_admitted(hass, payload)):
        return False
    application = registry.resource_for(str(payload.get("call_id") or ""), "automation") if registry else None
    if application is not None:
        return (not application.outgoing
                and application.contact.service_identity(DirectoryService.AUTOMATION) == contact.id)
    if payload.get("direction") == "outgoing" or payload.get("route_kind") != "automation":
        return False
    aliases = {contact.id.casefold(), contact.display_name.casefold()}
    if contact.extension:
        aliases.add(contact.extension.casefold())
    return any(str(payload.get(key) or "").casefold() in aliases
               for key in ("callee", "destination", "called_extension"))
