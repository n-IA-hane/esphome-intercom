"""Serve the public phonebook plus a selected account's own entries."""

from __future__ import annotations

from dataclasses import replace
from itertools import chain
import json

import voluptuous as vol
from homeassistant.components import websocket_api

from ...pbx.contacts.book import contact_matches, ldap_contact_uid
from ...pbx.contacts.model import MANUAL_SOURCE, Contact
from ...pbx.contacts.portable import portable_sip_uris
from ...pbx.plan.roster import dump_roster_json, parse_roster_json
from ..configuration.destination_visibility import viewer_id
from ..configuration.entry import config_entry
from ..contacts.projection import is_publishable, publishable_target, remote_dial_target, remote_numbers, remote_roster_entry
from ..runtime.entity_identity import shared_entity_ids
from ..runtime.entry import runtime_data
from ..presentation.phonebook_references import visible_references
from .authorization import POLICY_CONTROL, POLICY_READ, require_user_endpoint_permission, require_websocket_authenticated


def directory_page(book, query, offset, limit, viewer="", destinations=()):
    """Merge visible destinations with contacts before applying the page offset."""
    candidates = []
    total = 0
    personal = book.personal(viewer)
    merge = bool(personal or destinations)
    for contact in chain(book.alphabetical(), personal):
        if query and not contact_matches(contact, query):
            continue
        manual = contact.source_id == MANUAL_SOURCE
        target = remote_dial_target(contact) if manual else publishable_target(contact)
        if target is None:
            continue
        number, uri = target
        if manual:
            uri = next(portable_sip_uris(contact.sip_uris[:1]), "")
        elif uri:
            uri = next(portable_sip_uris([uri]), "")
        extension = contact.extension if manual and (uri or not number) else ""
        if not (number or uri or extension):
            continue
        total += 1
        if not merge and (total <= offset or len(candidates) >= limit):
            continue
        identity = contact.id if manual else ldap_contact_uid(contact)
        candidates.append((contact.display_name(), identity, contact, number, uri, extension))
    if merge:
        needle = query.strip().casefold()
        for row in destinations:
            if not row.metadata.get("directory_destination"):
                continue
            uri = next(portable_sip_uris([row.sip_uri]), "") if row.sip_uri else ""
            fields = (row.display_name, row.extension, row.number, uri)
            if query and not any(needle in f.casefold() for f in fields if f):
                continue
            candidates.append((row.display_name, row.id, row, row.number, uri, row.extension))
        candidates.sort(key=lambda item: (item[0].casefold(), item[1]))
        total = len(candidates)
        candidates = candidates[offset:offset + limit]

    # Only the current page needs secondary numbers, categories and metadata.
    items = []
    for name, identity, record, number, uri, extension in candidates:
        if isinstance(record, Contact):
            metadata = {"contact_source": record.source_id, "quick_dial": record.quick_dial,
                        "contact_numbers": list(remote_numbers(record)), "organization": record.organization,
                        "categories": sorted(record.categories)}
        else:
            metadata = {"contact_source": "internal", "quick_dial": record.metadata.get("quick_dial", True)}
        items.append({"id": identity, "name": name, "extension": extension,
                      "number": number, "sip_uri": uri, "metadata": metadata})
    return {"items": items, "total": total}


def _viewer(hass, connection, endpoint_id):
    entity = shared_entity_ids(hass)["phonebook"]
    runtime = runtime_data(hass)
    if not entity or not connection.user.permissions.check_entity(entity, POLICY_READ):
        return None
    if not endpoint_id:
        return ""
    endpoint = runtime.endpoints.get(endpoint_id) if runtime is not None else None
    if endpoint is None:
        return None
    require_user_endpoint_permission(hass, connection.user, endpoint, POLICY_CONTROL)
    return viewer_id(config_entry(hass), endpoint.endpoint_id) or None


_ENDPOINT = vol.All(str, vol.Length(min=1, max=512))


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/phonebook/for_account",
    vol.Required("endpoint_id"): _ENDPOINT,
})
@websocket_api.async_response
async def websocket_for_account(hass, connection, msg):
    """Keep local audience identifiers and other accounts off the wire."""
    require_websocket_authenticated(connection)
    viewer = _viewer(hass, connection, msg["endpoint_id"])
    if not viewer:
        connection.send_error(msg["id"], "unauthorized", "Phonebook access is required")
        return
    runtime = runtime_data(hass)
    directory = runtime.directory
    if directory is None or directory.closed or directory.contact_book is None:
        connection.send_error(msg["id"], "not_loaded", "The phonebook is unavailable")
        return
    rows = [replace(row, metadata={**row.metadata, "directory_shared": True})
            for row in directory.listed_destinations(viewer, personal_only=True)]
    for contact in directory.contact_book.personal(viewer):
        if contact.source_id != MANUAL_SOURCE and is_publishable(contact):
            try:
                rows.extend(parse_roster_json([remote_roster_entry(contact)]))
            except ValueError:
                continue
    if rows:
        from ..configuration.voicemail_config import mailbox_codes
        rows = visible_references(rows, directory.snapshot(), directory.contact_book, viewer, codes=mailbox_codes(hass))
    connection.send_result(msg["id"], {"contacts": json.loads(dump_roster_json(rows))["contacts"],
                                       "account_directory": runtime.phonebook.account_directory})


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/phonebook/search",
    vol.Optional("endpoint_id"): _ENDPOINT,
    vol.Optional("query", default=""): vol.All(str, vol.Length(max=200)),
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("limit", default=50): vol.All(int, vol.Range(min=1, max=50)),
})
@websocket_api.async_response
async def websocket_search(hass, connection, msg):
    require_websocket_authenticated(connection)
    viewer = _viewer(hass, connection, msg.get("endpoint_id"))
    entity = shared_entity_ids(hass)["phonebook"]
    runtime = runtime_data(hass)
    directory = getattr(runtime, "directory", None)
    if viewer is None:
        connection.send_error(msg["id"], "unauthorized", "Phonebook access is required")
        return
    book = getattr(directory, "contact_book", None)
    if book is None or directory.closed:
        connection.send_error(msg["id"], "not_loaded", "The phonebook is unavailable")
        return
    generation = directory.generation
    additions = directory.listed_destinations(viewer)
    result = await hass.async_add_executor_job(directory_page, book, msg["query"], msg["offset"], msg["limit"],
                                               viewer, additions)
    if (runtime_data(hass) is not runtime or runtime.directory is not directory or directory.closed
            or generation != directory.generation or book is not directory.contact_book
            or entity != shared_entity_ids(hass)["phonebook"]
            or viewer != _viewer(hass, connection, msg.get("endpoint_id"))):
        connection.send_error(msg["id"], "phonebook_changed", "Reload the phonebook")
        return
    connection.send_result(msg["id"], result)
