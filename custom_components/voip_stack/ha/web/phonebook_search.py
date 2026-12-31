"""Serve the public phonebook plus a selected account's own entries."""

from __future__ import annotations

from dataclasses import replace
from itertools import chain

import voluptuous as vol
from homeassistant.components import websocket_api

from ...pbx.contacts.book import contact_matches, ldap_contact_uid, linked_contact_id
from ...pbx.contacts.model import MANUAL_SOURCE, Contact, valid_photo_id
from ...pbx.contacts.portable import portable_sip_uris
from ...pbx.plan.roster import parse_roster_json, roster_contacts
from ...pbx.plan.feature_address import PersonRoute
from ..configuration.account_records import name_calls
from ..configuration.destination_visibility import viewer_id
from ..configuration.entry import config_entry
from ..configuration.quick_contacts import QUICK_CHANGED, choices, prepare_quick, quick_view, save_quick
from ..contacts.photo_http import photo_path
from ..contacts.projection import (
    number_labels, public_number_choices, publishable_target, remote_dial_target, remote_numbers, remote_roster_entry,
)
from ..runtime.entity_identity import shared_entity_ids
from ..runtime.entry import runtime_data
from ..presentation.phonebook_references import visible_references
from .authorization import POLICY_CONTROL, POLICY_READ, require_user_endpoint_permission, require_websocket_authenticated


def directory_page(book, query, offset, limit, viewer="", destinations=(), selected=None):
    """Merge visible destinations with contacts before applying the page offset."""
    candidates = []
    total = 0
    personal = book.personal(viewer)
    merge = bool(personal or destinations)
    needle = query.strip().casefold()

    def matches(row, uri=""):
        return not needle or any(needle in f.casefold() for f in
                                 (row.display_name, row.extension, row.number, uri, row.account_username) if f)

    # Only join accounts the viewer may see. Do this before search and pagination
    # so a hit on either name or any one number offers all public routes.
    links = {}
    grouped = set()
    for row in destinations:
        if row.linked_contact_id and row.addressing.managed_account and row.metadata.get("directory_destination"):
            links.setdefault(row.linked_contact_id, []).append(row)
    for contact in chain(book.alphabetical(), personal):
        manual = contact.source_id == MANUAL_SOURCE
        accounts = links.get(linked_contact_id(contact), ())
        if query and not contact_matches(contact, query) and not any(map(matches, accounts)):
            continue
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
        if accounts:
            grouped.add(contact.id)
        total += 1
        if not merge and (total <= offset or len(candidates) >= limit):
            continue
        identity = contact.id if manual else ldap_contact_uid(contact)
        candidates.append((contact.display_name(), identity, contact, number, uri, extension))
    siblings = {}
    if merge:
        folded = set()
        for key, lines in links.items():
            if len(lines) > 1 and book.group_lines(key, viewer):
                siblings[lines[0].id] = lines[1:]
                folded.update(line.id for line in lines[1:])
        for row in destinations:
            if not row.metadata.get("directory_destination") or row.linked_contact_id in grouped:
                continue
            uri = next(portable_sip_uris([row.sip_uri]), "") if row.sip_uri and not row.addressing.managed_account else ""
            if row.id in folded:
                continue
            if not matches(row, uri) and not any(map(matches, siblings.get(row.id, ()))):
                continue
            candidates.append((row.display_name, row.id, row, row.number, uri, row.extension))
        candidates.sort(key=lambda item: (item[0].casefold(), item[1]))
        total = len(candidates)
        candidates = candidates[offset:offset + limit]

    # Only the current page needs secondary numbers, categories and metadata.
    items = []
    for name, identity, record, number, uri, extension in candidates:
        if isinstance(record, Contact):
            if selected is not None:
                selected.add((record.source_id, record.id))
            metadata = {"contact_source": record.source_id, "quick_dial": record.quick_dial,
                        "contact_numbers": list(remote_numbers(record)), "organization": record.organization,
                        "categories": sorted(record.categories)}
            if record.numbers:
                metadata["number_labels"] = number_labels(record)
            if linked_contact_id(record) in grouped:
                metadata["linked_accounts"] = [{"id": a.id, "extension": a.extension} for a in links[record.id]]
        else:
            metadata = {"contact_source": "internal", "quick_dial": record.metadata.get("quick_dial", True)}
            if identity in siblings:
                metadata["linked_accounts"] = [{"id": a.id, "extension": a.extension} for a in siblings[identity]]
        items.append({"id": identity, "name": name, "extension": extension,
                      "number": number, "sip_uri": uri, "metadata": metadata})
    return {"items": items, "total": total}


def find_contacts(hass, query, *, viewer="", limit=50):
    """Who matches a name or number and how to reach them, for actions and voice.

    Only what ``viewer`` may see is returned, never a private number. The
    default is what the name alone calls and is empty when it must be chosen.
    ``default_number`` tells apart two accounts or two numbers of the same type.
    """
    directory = getattr(runtime_data(hass), "directory", None)
    if directory is None or directory.closed or directory.contact_book is None:
        return None
    book, entry = directory.contact_book, config_entry(hass)
    accounts = [row for row in directory.listed_destinations(viewer) if row.addressing.managed_account]
    selected = set()
    page = directory_page(book, query, 0, limit, viewer, accounts, selected)
    if not page["total"] and (listed := book.listed_number(query, viewer)):
        # The same number written for a national call, matched like a caller ID.
        page = directory_page(book, listed[1], 0, limit, viewer, accounts, selected)
    people = {public.id if public.source_id == MANUAL_SOURCE else ldap_contact_uid(public): (owner, public)
              for owner, public in book.listed_contacts(viewer, selected)}
    found = []
    for item in page["items"]:
        owner, public = people.get(item["id"], (None, None))
        lines = [*([item] if public is None or item["extension"] else []), *item["metadata"].get("linked_accounts", ())]
        numbers = [{"type": PersonRoute.EXTENSION.value, "number": line["extension"] or line["id"]} for line in lines]
        default = (numbers[0]["type"], numbers[0]["number"]) if numbers else ("", "")
        if public is not None:
            numbers += [{"type": PersonRoute.of(label).value, "number": number}
                        for number, label, _preferred in public_number_choices(public)]
            called = name_calls(entry, owner, public)
            if {"type": called[0], "number": called[1]} in numbers:
                default = called
        found.append({"name": item["name"], "default": default[0], "default_number": default[1], "numbers": numbers,
                      **({"address": item["sip_uri"]} if item["sip_uri"] else {}),
                      **({"organization": public.organization} if public and public.organization else {}),
                      **({"email": owner.email} if owner and owner.email else {})})
    return {"contacts": found, "total": page["total"]}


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


def _card_quick_view(hass, viewer):
    """Issue local photo URLs only for the account's visible, selected contacts."""
    runtime = runtime_data(hass)
    if runtime.contact_photos is None:
        return quick_view(hass, viewer)
    photo_ids = {}
    view = quick_view(hass, viewer, photo_ids=photo_ids)
    for item in view["items"]:
        pid = photo_ids.get(item["key"])
        if valid_photo_id(pid):
            item["photo_url"] = photo_path(runtime.contacts.photo_token(pid), pid)
    return view


_ENDPOINT = vol.All(str, vol.Length(min=1, max=512))


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/phonebook/for_account",
    vol.Optional("include_quick"): bool,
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
        if contact.source_id != MANUAL_SOURCE and (target := publishable_target(contact)):
            try:
                rows.extend(parse_roster_json([remote_roster_entry(contact, target)]))
            except ValueError:
                continue
    links = {}
    if rows:
        # The public sensor cannot expose a link to a personal row. Join both
        # halves only for the authorized account, without resending the sensor.
        if msg.get("include_quick"):
            private = {row.id for row in rows}
            links = {line.id: card for line in directory.listed_destinations(viewer)
                     if line.addressing.managed_account and line.linked_contact_id
                     and (card := directory.contact_book.linked_row_id(line.linked_contact_id, viewer))
                     and (line.id in private) != (card in private)}
        from ..configuration.voicemail_config import mailbox_codes
        rows = visible_references(rows, directory.snapshot(), directory.contact_book, viewer, codes=mailbox_codes(hass))
    connection.send_result(msg["id"], {"contacts": roster_contacts(rows),
                                       **({"links": links} if links else {}),
                                       **({"quick": _card_quick_view(hass, viewer)} if msg.get("include_quick") else {}),
                                       "account_directory": runtime.phonebook.account_directory})


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/phonebook/search",
    vol.Optional("endpoint_id"): _ENDPOINT,
    vol.Optional("include_quick"): bool,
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
    selected = set() if viewer and msg.get("include_quick") else None
    if selected is not None:
        additions = tuple(row for row in additions if row.reference.endpoint_id != msg["endpoint_id"])
    else:
        # Legacy pickers already render SIP accounts from the roster.
        additions = tuple(row for row in additions if not row.addressing.managed_account)
    result = await hass.async_add_executor_job(directory_page, book, msg["query"], msg["offset"], msg["limit"],
                                               viewer, additions, selected)
    if (runtime_data(hass) is not runtime or runtime.directory is not directory or directory.closed
            or generation != directory.generation or book is not directory.contact_book
            or entity != shared_entity_ids(hass)["phonebook"]
            or viewer != _viewer(hass, connection, msg.get("endpoint_id"))):
        connection.send_error(msg["id"], "phonebook_changed", "Reload the phonebook")
        return
    if selected is not None:
        options = {}
        for item in choices(config_entry(hass), viewer, selected=selected, include_all=True, destinations=additions):
            options.setdefault(item["id"], []).append({k: item[k] for k in ("key", "number", "label")})
        for item in result["items"]:
            item["quick_choices"] = options.get(item["id"], [])
            for account in item["metadata"].get("linked_accounts", ()):
                account["quick_choices"] = options.get(account["id"], [])
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/phonebook/set_quick",
    vol.Required("endpoint_id"): _ENDPOINT,
    vol.Required("revision"): str,
    vol.Required("action"): vol.In(("add", "remove", "replace", "reset", "undo")),
    vol.Optional("keys", default=list): [vol.All(str, vol.Length(min=1, max=128))],
})
@websocket_api.async_response
async def websocket_set_quick(hass, connection, msg):
    require_websocket_authenticated(connection)
    viewer = _viewer(hass, connection, msg["endpoint_id"])
    if not viewer:
        connection.send_error(msg["id"], "unauthorized", "Phonebook access is required")
        return
    directory = runtime_data(hass).directory
    if not directory or directory.closed or not directory.contact_book:
        connection.send_error(msg["id"], "not_loaded", "The phonebook is unavailable")
        return
    try:
        lists = runtime_data(hass).contacts.quick
        previous = lists.layout(viewer)
        client = (connection.user.id, id(connection))
        if msg["action"] == "undo":
            if msg["keys"] or quick_view(hass, viewer)["revision"] != msg["revision"]:
                raise ValueError("phonebook_changed")
            keys = lists.previous_order(viewer, client, msg["revision"])
        else:
            keys = prepare_quick(hass, viewer, msg["revision"], msg["action"], msg["keys"])
    except ValueError:
        connection.send_error(msg["id"], "phonebook_changed", "Reload the phonebook")
        return
    save_quick(hass, viewer, keys)
    view = _card_quick_view(hass, viewer)
    if msg["action"] in ("add", "remove") and previous != keys:
        lists.remember_change(viewer, client, view["revision"], previous)
    connection.send_result(msg["id"], {"quick": view})


@websocket_api.websocket_command({
    vol.Required("type"): "voip_stack/phonebook/watch_quick",
    vol.Optional("endpoint_id"): _ENDPOINT,
})
@websocket_api.async_response
async def websocket_watch_quick(hass, connection, msg):
    from homeassistant.core import callback
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    require_websocket_authenticated(connection)
    endpoint = msg.get("endpoint_id")
    viewer = _viewer(hass, connection, endpoint) if endpoint else None
    if not viewer and (endpoint or not connection.user.is_admin):
        connection.send_error(msg["id"], "unauthorized", "Phonebook access is required")
        return
    if runtime_data(hass) is None:
        connection.send_error(msg["id"], "not_loaded", "The phonebook is unavailable")
        return

    @callback
    def changed(owner):
        if viewer is None:
            runtime = runtime_data(hass)
            if runtime and connection.user.is_admin:
                store = runtime.contacts
                connection.send_event(msg["id"], {"revision": store.quick_revision})
        elif owner == viewer and viewer == _viewer(hass, connection, endpoint):
            connection.send_event(msg["id"], {"revision": quick_view(hass, viewer)["revision"]})

    connection.subscriptions[msg["id"]] = async_dispatcher_connect(hass, QUICK_CHANGED, changed)
    connection.send_result(msg["id"])
    changed(viewer)
