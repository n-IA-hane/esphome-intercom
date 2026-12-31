# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Home Assistant actions that search the phonebook and change one contact."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from homeassistant.core import ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr

from ..configuration.account_records import phone_subentry_by_endpoint_id
from ..configuration.contact_rules import ContactRouteConflict
from ..configuration.entry import config_entry
from ..contacts.contact_update import ContactUpdateError, update_contact as save_contact_changes
from ..runtime.entry import runtime_data
from ..runtime.errors import service_error
from ..web.phonebook_search import find_contacts as search_contacts
from ...pbx.account.endpoint_registry import EndpointLookup


def _selected_contact(hass, entry, runtime, selector):
    """A contact or SIP account device, or the exact contact name written in YAML."""
    store = runtime.contacts
    device = dr.async_get(hass).async_get(selector)
    if device is None:
        wanted = selector.strip().casefold()
        found = [c for c in store.contacts() if wanted in (c.id.casefold(), c.display_name().casefold())]
    else:
        endpoint = runtime.endpoints.resolve(selector, namespace=EndpointLookup.DEVICE_ID)
        record = phone_subentry_by_endpoint_id(entry, endpoint.endpoint_id) if endpoint is not None else None
        found = [store.contact_for_account(entry.entry_id, record.subentry_id)] if record is not None else []
    if len(found) != 1 or found[0] is None:
        raise service_error(f"No single contact matches {selector}", "contact_not_found", contact=selector)
    return found[0]


def build_contact_service_handlers(
    refresh_and_push_phonebook: Callable[[object], Awaitable[None]],
) -> dict[str, Callable[[ServiceCall], Awaitable[Any]]]:
    """Build the handlers with the phonebook refresh injected."""

    async def find_contacts(call: ServiceCall) -> dict[str, Any]:
        found = search_contacts(call.hass, call.data["query"])
        if found is None:
            raise HomeAssistantError("The phonebook is unavailable")
        return found

    async def update_contact(call: ServiceCall) -> None:
        hass = call.hass
        entry, runtime = config_entry(hass), runtime_data(hass)
        if entry is None or runtime is None or runtime.contacts is None:
            raise HomeAssistantError("The phonebook is unavailable")
        contact = _selected_contact(hass, entry, runtime, call.data["contact"])
        try:
            save_contact_changes(hass, entry, runtime, contact, call.data)
        except ContactUpdateError as err:
            raise service_error(str(err), err.code, **err.values) from err
        except ContactRouteConflict as err:
            raise service_error(str(err), "contact_route_conflict", **err.placeholders) from err
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        await refresh_and_push_phonebook(hass)

    return {"find_contacts": find_contacts, "update_contact": update_contact}
