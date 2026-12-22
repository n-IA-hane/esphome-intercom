"""Paginated read-only directory for phone surfaces. No admin contact data."""

from __future__ import annotations

import voluptuous as vol
from homeassistant.components import websocket_api

from ...pbx.contacts.book import contact_matches, ldap_contact_uid
from ...pbx.contacts.model import MANUAL_SOURCE
from ...pbx.contacts.portable import portable_sip_uris
from ..contacts.projection import is_publishable, remote_dial_target, remote_numbers
from ..runtime.entity_identity import shared_entity_ids
from ..runtime.entry import runtime_data
from .authorization import POLICY_READ, require_websocket_authenticated


def directory_page(book, query, offset, limit):
    items = []
    total = 0
    for contact in book.alphabetical():
        if query and not contact_matches(contact, query):
            continue
        manual = contact.source_id == MANUAL_SOURCE
        if not manual and not is_publishable(contact):
            continue
        number, uri = remote_dial_target(contact)
        if manual:
            uri = next(portable_sip_uris(contact.sip_uris[:1]), "")
        elif uri:
            uri = next(portable_sip_uris([uri]), "")
        # An extension alone cannot forward a roster entry to its external number.
        extension = contact.extension if manual and (uri or not number) else ""
        if not (number or uri or extension):
            continue
        total += 1
        if total <= offset or len(items) >= limit:
            continue
        items.append({
            "id": contact.id if contact.source_id == MANUAL_SOURCE else ldap_contact_uid(contact),
            "name": contact.display_name(), "extension": extension, "number": number, "sip_uri": uri,
            "metadata": {"contact_source": contact.source_id, "quick_dial": contact.quick_dial,
                         "contact_numbers": list(remote_numbers(contact)), "organization": contact.organization,
                         "categories": sorted(contact.categories)},
        })
    return {"items": items, "total": total}


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/phonebook/search",
    vol.Optional("query", default=""): vol.All(str, vol.Length(max=200)),
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("limit", default=50): vol.All(int, vol.Range(min=1, max=50)),
})
@websocket_api.async_response
async def websocket_search(hass, connection, msg):
    require_websocket_authenticated(connection)
    entity = shared_entity_ids(hass)["phonebook"]
    runtime = runtime_data(hass)
    directory = getattr(runtime, "directory", None)
    if not entity or not connection.user.permissions.check_entity(entity, POLICY_READ):
        connection.send_error(msg["id"], "unauthorized", "Phonebook access is required")
        return
    book = getattr(directory, "contact_book", None)
    if book is None or directory.closed:
        connection.send_error(msg["id"], "not_loaded", "The phonebook is unavailable")
        return
    result = await hass.async_add_executor_job(directory_page, book, msg["query"], msg["offset"], msg["limit"])
    if (runtime_data(hass) is not runtime or runtime.directory is not directory or directory.closed
            or book is not directory.contact_book or entity != shared_entity_ids(hass)["phonebook"]
            or not connection.user.permissions.check_entity(entity, POLICY_READ)):
        connection.send_error(msg["id"], "phonebook_changed", "Reload the phonebook")
        return
    connection.send_result(msg["id"], result)
