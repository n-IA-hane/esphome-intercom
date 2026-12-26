"""One ordered view for the account editor, phones and authenticated cards."""

from __future__ import annotations

from homeassistant.helpers.dispatcher import async_dispatcher_send

from ...pbx.contacts.portable import portable_sip_uris
from ...pbx.plan.directory_aliases import directory_account_id
from ...pbx.plan.phone_directory import directory_destination_kind
from ..contacts.panel_directory import destination_owner
from ..contacts.quick import QuickLayout, card_key, destination_key, recipients, token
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
    book = directory.contact_book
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
        favorite = book.linked_favorites.get(owner) if book and endpoint else None
        automatic = row.metadata.get("quick_dial", True)
        if favorite and (not favorite.visible_to or viewer in favorite.visible_to):
            automatic = favorite.use_linked_quick_dial()
        yield dict(key=destination_key(owner), id=row.id, name=row.display_name,
                   kind=directory_destination_kind(row), extension=row.extension or "",
                   label="" if address == row.display_name else address, number=row.number or "",
                   sip_uri=next(portable_sip_uris([row.sip_uri]), "") if not endpoint and row.sip_uri else "",
                   endpoint_id=endpoint, automatic=automatic)
    if book is None:
        return
    custom = runtime.contacts.quick.get(viewer) if not include_all else None
    selected_cards = {ref.rsplit(".", 1)[0] if ref.count(".") == 2 else ref for ref in custom or ()}
    for owner, contact in book.listed_contacts(viewer, selected):
        if not include_all and not contact.quick_dial and (not selected_cards or card_key(owner) not in selected_cards):
            continue
        for index, item in enumerate(recipients(owner, contact)):
            # Only the authorized card asks for photos. Keep this side index
            # out of phone/LDAP rows and use the exact visible number key.
            if photo_ids is not None and contact.photo:
                photo_ids[item["key"]] = contact.photo
            yield dict(item, automatic=index == 0 and contact.quick_dial)


def _order(item):
    extension = item["extension"]
    return (not item.get("endpoint_id") and item["kind"] == "contact",
            int(extension) if extension.isdecimal() and len(extension) < 16 else 10**16,
            item["name"].casefold(), item["key"])


def quick_view(hass, viewer, *, catalog=None, photo_ids=None):
    entry = config_entry(hass)
    account = entry.subentries.get(viewer) if entry else None
    if not account or not is_sip_account(account) or not account.data.get("enabled", True):
        return {"custom": False, "items": [], "revision": ""}
    runtime = entry.runtime_data
    store = runtime.contacts
    if catalog is None:
        catalog = {row["key"]: row for row in choices(entry, viewer, photo_ids=photo_ids)}
    defaults = [r["key"] for r in sorted((row for row in catalog.values() if row["automatic"]), key=_order)]
    saved = store.quick.layout(viewer)
    if viewer in store.quick.legacy:
        keys = saved.order
    else:
        keys = saved.resolve(defaults) if saved else defaults
    items = [catalog[k] for k in keys if k in catalog]
    revision = token(viewer, store.revision, store.quick.revision(viewer), *(r["key"] for r in items))
    book = runtime.directory.contact_book
    linked = book and any((owner == viewer or destination_key(owner) in catalog)
                          and (not contact.visible_to or viewer in contact.visible_to)
                          for owner, contact in book.linked_favorites.items())
    return {"custom": saved is not None, "revision": revision, "items": items,
            **({"linked": True} if linked else {})}


def esp_quick_items(hass, viewer):
    """Use the same account view for linked favorites and explicitly arranged lists."""
    entry = config_entry(hass)
    runtime = entry.runtime_data
    book = runtime.directory.contact_book
    if runtime.contacts.quick.get(viewer) is None and not (book and book.linked_favorites):
        return None
    view = quick_view(hass, viewer)
    return view["items"] if view["custom"] or view.get("linked") else None


def _ordered(keys, defaults):
    """Preserve old slots, including temporarily hidden destinations."""
    return QuickLayout(tuple(keys), frozenset(keys).difference(defaults), frozenset(defaults).difference(keys), True)


def migrate_quick(entry):
    """Convert each previous full list once the live directory has been assembled."""
    store = entry.runtime_data.contacts
    for viewer in tuple(store.quick.legacy):
        account = entry.subentries.get(viewer)
        if account and is_sip_account(account) and account.data.get("enabled", True):
            defaults = {row["key"] for row in choices(entry, viewer) if row["automatic"]}
            store.save_quick(viewer, _ordered(store.quick.get(viewer), defaults))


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
    defaults = {k for k, row in catalog.items() if row["automatic"]}
    targets = set(keys)
    if action in ("add", "remove"):
        selected = {r["key"] for r in view["items"]}
        targets = targets - selected if action == "add" else targets & selected
        if not targets:
            return entry.runtime_data.contacts.quick.layout(viewer)
        added = layout.added - targets
        excluded = layout.excluded - targets
        order = [k for k in layout.order if k not in targets]
        if action == "add":
            added |= targets - defaults
            order.extend(k for k in keys if k in targets and (layout.ordered or k in added))
        else:
            excluded |= targets & defaults
        if not (layout.ordered or added or excluded):
            return None
        return QuickLayout(tuple(order), added, excluded, layout.ordered)
    keys = list(keys)
    for index, key in enumerate(layout.order):
        if key not in catalog:
            keys.insert(index, key)
    # A reorder must not implicitly star a global item or unstar a hidden one.
    added = (layout.added | (targets - defaults)).intersection(keys)
    excluded = (layout.excluded | defaults) - targets
    return QuickLayout(tuple(keys), added, excluded, True)


def save_quick(hass, viewer, keys):
    entry = config_entry(hass)
    runtime = entry.runtime_data
    if isinstance(keys, tuple) and runtime.directory is not None:
        keys = _ordered(keys, {r["key"] for r in choices(entry, viewer) if r["automatic"]})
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
