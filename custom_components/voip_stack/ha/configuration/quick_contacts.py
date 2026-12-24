"""One ordered view for the account editor, phones and authenticated cards."""

from __future__ import annotations

from homeassistant.helpers.dispatcher import async_dispatcher_send

from ...pbx.contacts.portable import portable_sip_uris
from ...pbx.plan.directory_aliases import directory_account_id
from ...pbx.plan.phone_directory import directory_destination_kind
from ..contacts.panel_directory import destination_owner
from ..contacts.quick import card_key, destination_key, recipients, token
from .account_records import is_sip_account
from .destination_visibility import destination_owners
from .entry import config_entry

QUICK_CHANGED = "voip_stack_quick_changed"


def choices(entry, viewer, *, selected=None, include_all=False, destinations=None):
    """Offer only public numbers. Search passes just the contacts on its current page."""
    runtime = entry.runtime_data
    directory = runtime.directory
    source = directory.listed_destinations(viewer) if destinations is None else destinations
    owners = destination_owners(entry)
    for row in source:
        if row.metadata.get("contact_source"):
            continue
        owner = destination_owner(row, owners)
        if not owner or owner == viewer:
            continue
        endpoint = directory_account_id(row) if is_sip_account(entry.subentries[owner]) else ""
        # A destination ID can be an internal queue reference or the name
        # itself. It still identifies the route, but is not a second label.
        address = row.extension or row.number or ""
        yield dict(key=destination_key(owner), id=row.id, name=row.display_name,
                   kind=directory_destination_kind(row), extension=row.extension or "",
                   label="" if address == row.display_name else address, number=row.number or "",
                   sip_uri=next(portable_sip_uris([row.sip_uri]), "") if not endpoint and row.sip_uri else "",
                   endpoint_id=endpoint, automatic=row.metadata.get("quick_dial", True))
    book = directory.contact_book
    if book is None:
        return
    custom = runtime.contacts.quick.get(viewer) if not include_all else None
    selected_cards = {ref.rsplit(".", 1)[0] if ref.count(".") == 2 else ref for ref in custom or ()}
    for owner, contact in book.listed_contacts(viewer, selected):
        if not include_all and not contact.quick_dial and (not selected_cards or card_key(owner) not in selected_cards):
            continue
        for index, item in enumerate(recipients(owner, contact)):
            yield dict(item, automatic=index == 0 and contact.quick_dial)


def _order(item):
    extension = item["extension"]
    return (not item.get("endpoint_id") and item["kind"] == "contact",
            int(extension) if extension.isdecimal() and len(extension) < 16 else 10**16,
            item["name"].casefold(), item["key"])


def quick_view(hass, viewer, *, catalog=None):
    entry = config_entry(hass)
    account = entry.subentries.get(viewer) if entry else None
    if not account or not is_sip_account(account) or not account.data.get("enabled", True):
        return {"custom": False, "items": [], "revision": ""}
    runtime = entry.runtime_data
    store = runtime.contacts
    saved = store.quick.get(viewer)
    if catalog is None:
        catalog = {row["key"]: row for row in choices(entry, viewer)}
    if saved is not None:
        items = [catalog[k] for k in saved if k in catalog]
    else:
        items = sorted((row for row in catalog.values() if row["automatic"]), key=_order)
    revision = token(viewer, store.revision, store.quick.revision(viewer), *(r["key"] for r in items))
    return {"custom": saved is not None, "revision": revision, "items": items}


def prepare_quick(hass, viewer, revision, action, keys):
    """Edit a current view only. Keep temporarily invisible references in their slots."""
    entry = config_entry(hass)
    catalog = {r["key"]: r for r in choices(entry, viewer, include_all=True)}
    view = quick_view(hass, viewer, catalog=catalog)
    if not revision or revision != view["revision"] or len(set(keys)) != len(keys) or not set(keys) <= catalog.keys():
        raise ValueError("phonebook_changed")
    if action == "reset":
        return None
    store = entry.runtime_data.contacts
    saved = store.quick.get(viewer)
    current = list(saved) if saved is not None else [row["key"] for row in view["items"]]
    if action == "add":
        return tuple(dict.fromkeys([*current, *keys]))
    if action == "remove":
        return tuple(key for key in current if key not in keys)
    keys = list(keys)
    for index, key in enumerate(current):
        if key not in catalog:
            keys.insert(index, key)
    return tuple(keys)


def save_quick(hass, viewer, keys):
    runtime = config_entry(hass).runtime_data
    if not runtime.contacts.save_quick(viewer, keys):
        return
    async_dispatcher_send(hass, QUICK_CHANGED, viewer)
    if (schedule := getattr(getattr(runtime, "physical_phones", None), "quick_contacts_changed", None)):
        schedule(viewer)
    if runtime.phone_provisioning is not None:
        from .managed_phones import bound_handset

        account = config_entry(hass).subentries.get(viewer)
        if account and (device := bound_handset(account.data)):
            runtime.phone_provisioning.schedule(directory_device=device)


def assign_quick(hass, key, add, remove):
    """Validate all affected accounts before writing any. Leave other orders alone."""
    entry = config_entry(hass)
    if add & remove or not (add | remove) <= entry.subentries.keys():
        raise ValueError("phonebook_changed")
    pending = {}
    for viewer in add | remove:
        view = quick_view(hass, viewer)
        if (key in {row["key"] for row in view["items"]}) != (viewer in remove):
            raise ValueError("phonebook_changed")
        pending[viewer] = prepare_quick(hass, viewer, view["revision"],
                                        "add" if viewer in add else "remove", [key])
    for viewer, order in pending.items():
        save_quick(hass, viewer, order)
