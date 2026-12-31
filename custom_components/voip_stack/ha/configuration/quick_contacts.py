"""One ordered view for the account editor, phones and authenticated cards."""

from __future__ import annotations

from homeassistant.helpers.dispatcher import async_dispatcher_send

from ...pbx.contacts.model import MANUAL_SOURCE
from ...pbx.contacts.portable import portable_sip_uris
from ...pbx.plan.directory_aliases import directory_account_id
from ...pbx.plan.phone_directory import directory_destination_kind
from ..contacts.panel_directory import destination_owner
from ..contacts.quick import QuickLayout, card_key, destination_key, recipients, source_prefix, starts_starred, token
from .account_records import is_sip_account
from .destination_visibility import destination_owners
from .entry import config_entry

QUICK_CHANGED = "voip_stack_quick_changed"


def choices(entry, viewer, *, selected=None, include_all=False, destinations=None, photo_ids=None):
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
        endpoint = directory_account_id(row) if owner in entry.subentries and is_sip_account(entry.subentries[owner]) else ""
        # A destination ID can be an internal queue reference or the name
        # itself. It still identifies the route, but is not a second label.
        address = row.extension or row.number or ""
        yield dict(key=destination_key(owner), id=row.id, name=row.display_name,
                   kind=directory_destination_kind(row), extension=row.extension or "",
                   label="" if address == row.display_name else address, number=row.number or "",
                   sip_uri=next(portable_sip_uris([row.sip_uri]), "") if not endpoint and row.sip_uri else "",
                   endpoint_id=endpoint)
    book = directory.contact_book
    starred = None if include_all or book is None else runtime.contacts.quick.cards(viewer)
    if book is None or not (include_all or starred):
        return
    for owner, contact in book.listed_contacts(viewer, selected):
        if starred is not None and card_key(owner) not in starred:
            continue
        for item in recipients(owner, contact):
            # Only the authorized card asks for photos. Keep this side index
            # out of phone/LDAP rows and use the exact visible number key.
            if photo_ids is not None and contact.photo:
                photo_ids[item["key"]] = contact.photo
            yield item


def default_order(item):
    """Destinations by extension, then by name."""
    extension = item["extension"]
    return (not item.get("endpoint_id") and item["kind"] == "contact",
            int(extension) if extension.isdecimal() and len(extension) < 16 else 10**16,
            item["name"].casefold(), item["key"])


def quick_view(hass, viewer, *, catalog=None, photo_ids=None):
    entry = config_entry(hass)
    account = entry.subentries.get(viewer) if entry else None
    if not account or not is_sip_account(account) or not account.data.get("enabled", True):
        return {"custom": False, "items": [], "revision": ""}
    quick = entry.runtime_data.contacts.quick
    if catalog is None:
        catalog = {row["key"]: row for row in choices(entry, viewer, photo_ids=photo_ids)}
    saved = quick.layout(viewer)
    keys = (saved or QuickLayout()).resolve(default_keys(catalog))
    items = [catalog[k] for k in keys if k in catalog]
    # Only a change to this list asks for a review, never an unrelated contact.
    revision = token(viewer, quick.revision(viewer), *(r["key"] for r in items))
    return {"custom": saved is not None, "revision": revision, "items": items}


def favorites_form(hass, viewer):
    """The list an account editor starts from. An account being created sees every destination."""
    entry = config_entry(hass)
    catalog = {row["key"]: row for row in choices(entry, viewer, include_all=True)}
    if viewer:
        return catalog, quick_view(hass, viewer, catalog=catalog)
    return catalog, {"custom": False, "revision": "", "items": [catalog[key] for key in default_keys(catalog)]}


def default_keys(catalog):
    """Every destination in the catalog, in the order a new account shows them."""
    return [r["key"] for r in sorted((r for k, r in catalog.items() if starts_starred(k)), key=default_order)]


def esp_quick_items(hass, viewer):
    """An ESP phone shows its account's list. Without an account it shows the destinations."""
    if viewer:
        return quick_view(hass, viewer)["items"]
    return sorted(choices(config_entry(hass), ""), key=default_order)


def esp_lists(hass, entry):
    """The length of the list each ESP phone shows, by account."""
    from .managed_phones import bound_handset

    return [(row.title, len(quick_view(hass, row.subentry_id)["items"])) for row in entry.subentries.values()
            if is_sip_account(row) and row.data.get("enabled", True) and bound_handset(row.data)]


def arranged(keys, catalog, previous=None):
    """Save this exact sequence. Whatever is hidden for now keeps its slot."""
    previous = previous or QuickLayout()
    keys = list(keys)
    for index, key in enumerate(previous.order):
        if key not in catalog:
            keys.insert(index, key)
    excluded = previous.excluded.union(k for k in catalog if starts_starred(k)).difference(keys)
    return QuickLayout(tuple(keys), excluded, True)


def prepare_quick(hass, viewer, revision, action, keys):
    """Edit a current view only. Keep temporarily invisible references in their slots."""
    entry = config_entry(hass)
    catalog = {r["key"]: r for r in choices(entry, viewer, include_all=True)}
    view = quick_view(hass, viewer, catalog=catalog)
    if not revision or revision != view["revision"] or len(set(keys)) != len(keys) or not set(keys) <= catalog.keys():
        raise ValueError("phonebook_changed")
    if action == "reset":
        return None
    layout = entry.runtime_data.contacts.quick.layout(viewer) or QuickLayout()
    if action == "replace":
        return arranged(keys, catalog, layout)
    selected = {r["key"] for r in view["items"]}
    if action == "add":
        return layout.add([k for k in keys if k not in selected])
    return layout.remove(selected.intersection(keys))


def save_quick(hass, viewer, layout):
    entry = config_entry(hass)
    runtime = entry.runtime_data
    if not runtime.contacts.save_quick(viewer, layout):
        return
    async_dispatcher_send(hass, QUICK_CHANGED, viewer)
    if (schedule := getattr(getattr(runtime, "physical_phones", None), "quick_contacts_changed", None)):
        schedule(viewer)
    if runtime.phone_provisioning is not None:
        from .managed_phones import bound_handset

        account = config_entry(hass).subentries.get(viewer)
        if account and (device := bound_handset(account.data)):
            runtime.phone_provisioning.schedule(directory_device=device)


def assign_quick(hass, keys, add, remove):
    """Validate all affected accounts before writing any. Leave other orders alone."""
    entry = config_entry(hass)
    if add & remove or not (add | remove) <= entry.subentries.keys():
        raise ValueError("phonebook_changed")
    pending = {viewer: prepare_quick(hass, viewer, quick_view(hass, viewer)["revision"],
                                     "add" if viewer in add else "remove", keys)
               for viewer in add | remove}
    for viewer, layout in pending.items():
        save_quick(hass, viewer, layout)


def star_new_contact(hass, contact):
    """A contact typed by hand starts as a favorite of every account that already exists.

    A person linked to an account is already listed there by extension.
    """
    entry = config_entry(hass)
    if contact.account_links:
        return
    from ...pbx.contacts.book import ContactBook

    if first := next(recipients(contact, ContactBook._published(contact)), None):
        quick = entry.runtime_data.contacts.quick
        for account in entry.subentries.values():
            if is_sip_account(account):
                save_quick(hass, account.subentry_id,
                           (quick.layout(account.subentry_id) or QuickLayout()).add([first["key"]]))


def list_filter(runtime):
    """Destination pickers offer every destination, and a contact only when someone starred it."""
    starred = runtime.contacts.quick.cards() if runtime.contacts is not None else ()
    prefix = source_prefix(MANUAL_SOURCE)
    return lambda identity, metadata: (metadata.get("contact_source") != MANUAL_SOURCE
                                       or prefix + token(identity) in starred)
