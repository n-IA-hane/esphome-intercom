# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admin-only websocket commands behind the Contacts panel.

Every command is ``require_admin`` and resolves one loaded entry: ``entry_id``
is optional and defaults to the single loaded voip_stack entry. Errors never
carry a URL, a login or a password.

This package imports no other ``ha`` component (they import it). What it needs
from the configuration and service layers arrives as ``ContactCommandPorts``,
installed by ``ha/composition/contact_commands.py``.
"""

from __future__ import annotations

import base64
import binascii
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
import logging
from typing import Any
from urllib.parse import unquote, urlsplit

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

from ...pbx.contacts.book import (
    ContactBook,
    contact_matches,
    esp_contact_budget,
)
from ...pbx.contacts.import_plan import ImportPlan, number_keys, plan_import, unique_id
from ...pbx.contacts.legacy import (
    contact_from_roster_record,
    is_address_book_record,
    roster_record_from_contact,
)
from ...pbx.contacts.model import MANUAL_SOURCE, AccountLink, Contact, ContactNumber, normalize_email
from ...pbx.contacts.numbers import with_e164
from ...pbx.contacts.vcard import ParsedCard, cards_to_contacts, parse_contacts_csv, parse_vcards
from .panel_directory import DIRECTORY_SOURCE, PanelRow as _Row, internal_rows
from .photo_http import photo_path
from .projection import is_publishable, valid_sip_uri
from .quick import destination_key, recipients, token
from .transfer import (
    export_file, export_scope, extension_suggestions, read_file, review_portable, review_references,
)
from .runtime import (
    ADDRESS_BOOK_SUBENTRY,
    build_book,
    current_book,
    in_region,
    ldap_internal_count,
    precedence_of,
)

_LOGGER = logging.getLogger(__name__)

PREFIX = "voip_stack/contacts/"
DATA_KEY = "voip_stack_contact_command_ports"
# HA's websocket frame limit is about 4 MiB; leave room for the JSON envelope.
MAX_IMPORT_BYTES = 3 * 1024 * 1024
# Base64 characters of one uploaded photo. The panel sends at most 512x512.
MAX_PHOTO_UPLOAD = 2 * 1024 * 1024
MAX_PAGE = 500
MAX_BATCH = 5000
MAX_CONFLICTS_NAMED = 5
DESK_PHONE_RESULT_LIMIT = 256
SUBENTRY_SOURCE = "subentry"

_MAX_NAME = 200
_MAX_ID = 256
_MAX_NUMBERS = 50
_MAX_URIS = 20
_MAX_CATEGORIES = 64
_MAX_TEXT = 256
_OVERRIDES = ("inherit", "share", "hide")

_CONTACT_KEYS = frozenset({
    "id", "name", "organization", "email", "numbers", "sip_uris", "extension",
    "categories", "share_override", "enabled", "person", "account_links", "quick_dial", "ringtone_id", "visible_to",
})
# Fields the list returns. A client may send an edited list item straight back.
# ``photo`` is echoed but never taken from a save: only ``set_photo`` attaches a photo.
_ECHO_KEYS = frozenset({
    "source_id", "remote_uid", "remote_etag", "display_name", "shared", "kind", "duplicate_of",
    "photo", "photo_url", "photo_source", "accounts", "revision", "directory_only", "assignments", "shared_target",
})


@dataclass(frozen=True, slots=True)
class ContactCommandPorts:
    """What the commands borrow from the configuration and service layers."""

    domain: str
    # (identity, roster-form data, subentry id) of each SIP device and Automation contact subentry.
    subentry_contacts: Callable[[Any], list[tuple[str, dict[str, Any], str]]]
    # Raise ValueError when a roster record shadows a route; ``replacing`` ids are being rewritten.
    check_namespace: Callable[[HomeAssistant, list[dict[str, Any]], set[str]], None]
    # One linear pass over many roster records: ``(index, field, owner)`` per conflicting record.
    bulk_check_namespace: Callable[
        [HomeAssistant, list[dict[str, Any]], set[str]], list[tuple[int, str, str]]
    ]
    # Prepare removing contact ids from every conference group, as the services do.
    # Returns the commit to run once the store write is done.
    prepare_group_release: Callable[
        [HomeAssistant, Any, list[str], list[dict[str, Any]]], Callable[[], None]
    ]
    # Canonical PBX dialing addresses and native editor owners, never registration bindings.
    directory_uri: Callable[[HomeAssistant, Any], str]
    directory_owners: Callable[[Any], dict[tuple[str, str], str]]
    check_destination: Callable[[HomeAssistant, Any, dict], Any]
    prepare_destination: Callable[[HomeAssistant, Any, dict], Callable[[], None]]
    accounts: Callable[[Any], dict[str, dict[str, Any]]]
    account_owns_name: Callable
    account_key: Callable
    save_identity: Callable
    start_account: Callable
    mailbox_options: Callable
    set_voicemail: Callable
    remove_recipient: Callable
    ringtones: Callable
    assign_quick: Callable
    save_quick: Callable


def _ports(hass: HomeAssistant) -> ContactCommandPorts:
    return hass.data[DATA_KEY]


class _Invalid(ValueError):
    """A contact the admin sent is malformed. The message names the field."""


def async_register_contact_commands(hass: HomeAssistant, ports: ContactCommandPorts) -> None:
    hass.data[DATA_KEY] = ports
    for handler in (
        websocket_list, websocket_assign_quick, websocket_remove_all_quick, websocket_accounts, websocket_set_voicemail, websocket_remove_recipient,
        websocket_export, websocket_create_destination,
        websocket_save, websocket_delete, websocket_set_share, websocket_set_presentation, websocket_bulk_visibility,
        websocket_bulk_presentation,
        websocket_set_destination_visibility, websocket_set_contact_visibility, websocket_import_preview, websocket_import_commit, websocket_sources,
        websocket_sync_now, websocket_reorder_sources, websocket_settings, websocket_set_photo,
    ):
        websocket_api.async_register_command(hass, handler)


# -- entry and runtime ------------------------------------------------------------


def _resolve(hass: HomeAssistant, connection, msg):
    """``(entry, runtime)`` of the addressed loaded entry, else None after an error reply."""
    domain = _ports(hass).domain
    entry_id = msg.get("entry_id")
    if entry_id:
        entry = hass.config_entries.async_get_entry(entry_id)
        candidates = [entry] if entry is not None and entry.domain == domain else []
    else:
        candidates = hass.config_entries.async_entries(domain)
    loaded = [
        entry for entry in candidates
        if entry.state is ConfigEntryState.LOADED
        and getattr(getattr(entry, "runtime_data", None), "contacts", None) is not None
    ]
    if len(loaded) != 1:
        message = "Specify entry_id: several entries are loaded" if len(loaded) > 1 else "VoIP Stack is not loaded"
        connection.send_error(msg["id"], "not_loaded", message)
        return None
    return loaded[0], loaded[0].runtime_data


def _command(schema: dict) -> Callable:
    """Register a command: admin only, async, with the entry resolved up front."""

    def decorate(handler: Callable) -> Callable:
        async def wrapped(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
            resolved = _resolve(hass, connection, msg)
            if resolved is None:
                return
            if (not resolved[1].contacts.manual_readable and
                    (handler in (websocket_remove_all_quick, websocket_assign_quick, websocket_save, websocket_set_voicemail, websocket_delete, websocket_set_share, websocket_set_photo, websocket_set_presentation,
                                 websocket_set_destination_visibility, websocket_set_contact_visibility, websocket_bulk_visibility,
                                 websocket_bulk_presentation,
                                 websocket_export, websocket_create_destination)
                     or handler is websocket_import_commit and msg["mode"] == "merge")):
                connection.send_error(msg["id"], "invalid_contact", "Some saved contacts cannot be read.")
                return
            await handler(hass, connection, msg, *resolved)

        wrapped.__name__ = handler.__name__
        full = {vol.Required("type"): PREFIX + handler.__name__.removeprefix("websocket_"),
                vol.Optional("entry_id"): str, **schema}
        return websocket_api.websocket_command(full)(
            websocket_api.require_admin(websocket_api.async_response(wrapped))
        )

    return decorate


# -- shared helpers ------------------------------------------------------------------


def _release_from_groups(hass, entry, runtime, removed_ids: list[str], remaining: Iterable[Contact]) -> Callable[[], None]:
    """Prepare dropping deleted contacts from conference groups: it may raise before any write."""
    if not removed_ids:
        return lambda: None
    records = [roster_record_from_contact(c) for c in remaining if c.has_route()]
    return _ports(hass).prepare_group_release(hass, entry, removed_ids, records)


def _region(runtime) -> str:
    return runtime.contacts.settings().home_region


def _settings_dict(runtime) -> dict[str, Any]:
    settings = runtime.contacts.settings()
    return {"home_region": settings.home_region, "esp_reserve": settings.esp_reserve,
            **({"manual_share_mode": "caller_id_only"} if runtime.contacts.manual_share_mode == "caller_id_only" else {}),
            **({"photo_folder": settings.photo_folder} if settings.photo_folder else {})}


def _address_books(entry) -> dict[str, Any]:
    return {s.subentry_id: s for s in entry.subentries.values() if s.subentry_type == ADDRESS_BOOK_SUBENTRY}


def _sorted_sources(entry) -> list:
    return sorted(_address_books(entry).values(), key=lambda s: (precedence_of(s.data), s.subentry_id))


def _book(entry, runtime) -> ContactBook:
    return current_book(entry) or build_book(entry, runtime.contacts)


def _subentry_kind(data: Any) -> str:
    metadata = data.get("metadata") if isinstance(data.get("metadata"), Mapping) else {}
    if data.get("type") == "automation" or metadata.get("virtual_endpoint") == "automation":
        return "automation"
    if data.get("type") == "media" or metadata.get("virtual_endpoint") == "media":
        return "media"
    return "native" if is_address_book_record(data) else "sip_device"


def _subentry_contacts(hass, entry, region: str) -> list[_Row]:
    """Native contact rows are edited in their existing subentry flows."""
    rows = []
    for _identity, data, subentry_id in _ports(hass).subentry_contacts(entry):
        try:
            contact = contact_from_roster_record(data, region=region)
        except (ValueError, TypeError, AttributeError):
            continue
        metadata = data.get("metadata") or {}
        visible = contact.enabled and isinstance(metadata, Mapping) and bool(metadata.get("directory_shared", True))
        rows.append(_Row(replace(contact, source_id=SUBENTRY_SOURCE), _subentry_kind(data), visible, subentry_id))
    rows.sort(key=lambda row: (row.contact.display_name().casefold(), row.contact.id))
    return rows


def _rows(hass, entry, runtime) -> list[_Row]:
    """Every contact the panel lists, in directory order, with its sharing state."""
    region = _region(runtime)
    book = _book(entry, runtime)
    tiers = {MANUAL_SOURCE: (0, 0, "")}
    for source in _sorted_sources(entry):
        if source.data.get("enabled", True):
            tiers[source.subentry_id] = (1, precedence_of(source.data), source.subentry_id)
    last = (2, 0, "")
    stored = [in_region(c, region) for c in runtime.contacts.contacts()]
    stored.sort(key=lambda c: (tiers.get(c.source_id, last), c.display_name().casefold(), c.id))
    rows = [_Row(c, "address_book", c.enabled and book.is_shared(c)) for c in stored]
    native = _subentry_contacts(hass, entry, region)
    directory = runtime.directory
    ports = _ports(hass)
    rows.extend(internal_rows(
        native, directory.snapshot() if directory is not None else (), ports.directory_owners(entry),
        lambda row: ports.directory_uri(hass, row),
    ))
    # Admin listings include hidden destinations. Exports and filters use the
    # stored choice even while the coordinator is rebuilding the public view.
    return [
        replace(row, shared=False) if row.subentry_id
        and (runtime.contacts.destination_visibility(row.subentry_id) == "hidden"
             or runtime.contacts.destination_viewers(row.subentry_id)) else row
        for row in rows
    ]


def _duplicate_finder(rows: Iterable[_Row], accounts: Mapping[str, Mapping[str, Any]]) -> Callable[[_Row], str]:
    """Find a different contact with the same folded name or an equal number."""
    by_name: dict[str, list[Contact]] = {}
    by_number: dict[str, list[Contact]] = {}
    for row in rows:
        contact = row.contact
        name = contact.display_name().casefold()
        if name:
            by_name.setdefault(name, []).append(contact)
        for key in number_keys(contact):
            by_number.setdefault(key, []).append(contact)

    def find(row: _Row) -> str:
        contact = row.contact
        me = (contact.source_id, contact.id)
        # A filter can show a SIP account separately from its own contact.
        # Skip only that link so other address books can still report a match.
        owner = accounts.get(row.subentry_id, {}).get("contact_id")
        name = contact.display_name().casefold()
        pools = [by_name.get(name, ())] if name else []
        pools.extend(by_number.get(key, ()) for key in sorted(number_keys(contact)))
        for pool in pools:
            for other in pool:
                if (other.source_id, other.id) == me or (other.source_id == MANUAL_SOURCE and other.id == owner):
                    continue
                return other.id
        return ""

    return find


def _photo_url(runtime, pid: str) -> str:
    """The panel's URL of a stored photo, or ``""``."""
    if not pid or getattr(runtime, "contact_photos", None) is None:
        return ""
    return photo_path(runtime.contacts.photo_token(pid), pid)


def _photo_fields(runtime, key, custom=""):
    pid = custom or runtime.contacts.fallback_photo(*key)
    sources = getattr(getattr(runtime, "contact_photos", None), "sources", None)
    origin = "custom" if custom else sources.origin(key) if sources else ""
    return {"photo_url": _photo_url(runtime, pid), **({"photo_source": origin} if origin else {})}


def _contact_item(runtime, contact: Contact, *, photo_key: tuple[str, str] | None = None) -> dict[str, Any]:
    store = runtime.contacts
    person = store.person_for(contact.id) if contact.source_id == MANUAL_SOURCE else ""
    return {**contact.to_dict(), **_photo_fields(runtime, photo_key or (contact.source_id, contact.id), contact.photo),
            **({"person": person} if person else {}),
            **({"revision": store.revision} if contact.source_id == MANUAL_SOURCE else {})}


def _assignments(store, row, active, book=None):
    """Use one reverse index, never a roster resolution per account on a page."""
    contact = row.contact
    # A runtime service without a destination owner is absent from the handset choices.
    if not contact.enabled or (contact.source_id == DIRECTORY_SOURCE and not row.subentry_id):
        return []
    if row.subentry_id:
        mode = store.destination_visibility(row.subentry_id)
        viewers = store.destination_viewers(row.subentry_id)
        if mode == "hidden" or not (row.shared or viewers):
            return []
        favorite = book.linked_favorites.get(row.subentry_id) if book else None
        automatic = favorite.use_linked_quick_dial() if favorite else mode == "quick"
        choices = [(destination_key(row.subentry_id), contact.extension or "", automatic)]
    else:
        viewers = contact.visible_to
        if not (row.shared or viewers and contact.share_override == "share"):
            return []
        favorite = None
        published = ContactBook._published(book.projected_contact(contact) if book else contact)
        choices = [(r["key"], r["label"], not i and published.quick_dial)
                   for i, r in enumerate(recipients(contact, published))]
    allowed = (active.intersection(viewers) if viewers else active) - {row.subentry_id}
    inherited = allowed.intersection(favorite.visible_to) if favorite and favorite.visible_to else allowed
    result = []
    for key, name, automatic in choices:
        selected = store.quick.viewers(key, automatic, inherited)
        if favorite and inherited != allowed:
            selected = sorted(selected + store.quick.viewers(key, mode == "quick", allowed - inherited))
        result.append({"key": key, "label": name, "eligible": sorted(allowed), "automatic": automatic,
                       "personal_count": len(store.quick.personal_viewers(key)), "selected": selected})
    return result


def _item(entry, runtime, row: _Row, duplicate_of: str, accounts, active, grouped_accounts, book) -> dict[str, Any]:
    item = _contact_item(runtime, row.contact, photo_key=row.photo_key)
    item.update(
        display_name=row.contact.display_name(), shared=row.shared, kind=row.kind, duplicate_of=duplicate_of,
        **({"assignments": _assignments(runtime.contacts, row, active, book)} if active is not None else {}),
    )
    if row.subentry_id and row.kind == "assist":
        item["directory_visibility"] = runtime.contacts.destination_visibility(row.subentry_id)
        item["visible_to"] = list(runtime.contacts.destination_viewers(row.subentry_id))
    elif row.subentry_id and (owner := entry.subentries.get(row.subentry_id)) is not None:
        item["subentry_id"] = row.subentry_id
        item["editor_title"] = owner.title
        if row.subentry_id in accounts and accounts[row.subentry_id].get("person"):
            account = accounts[row.subentry_id]
            item["person"] = account["person"]
        if owner.subentry_type in _DESTINATION_TYPES:
            item["directory_visibility"] = runtime.contacts.destination_visibility(row.subentry_id)
            if viewers := runtime.contacts.destination_viewers(row.subentry_id):
                item["visible_to"] = list(viewers)
    if row.contact.account_links:
        item["accounts"] = [accounts.get(link.subentry_id, {**link.to_dict(), "missing": True})
                            for link in row.contact.account_links]
        if active is not None:
            # Grouping hides the account row, never its independently visible SIP shortcut.
            for link in row.contact.account_links:
                if link.entry_id != entry.entry_id or link.subentry_id not in active:
                    continue
                account = grouped_accounts.get(link.subentry_id)
                if account is not None:
                    for choice in _assignments(runtime.contacts, account, active, book):
                        label = account.contact.display_name()
                        if choice["label"] and choice["label"] != label:
                            label += " · " + choice["label"]
                        item["assignments"].append({**choice, "label": "SIP · " + label})
    if active is not None:
        item["shared_target"] = next((choice["key"] for choice in item["assignments"] if choice["automatic"]), "")
    return item


def _status_dict(status) -> dict[str, Any]:
    def stamp(value: datetime | None) -> str | None:
        return value.isoformat() if value is not None else None

    return {
        "source_id": status.source_id,
        "state": status.state,
        "last_success": stamp(status.last_success),
        "last_error": status.last_error,
        "count": status.count,
        "next_sync": stamp(status.next_sync),
    }


# -- contact input ------------------------------------------------------------------


def _text(value: Any, field: str, *, limit: int = _MAX_TEXT, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise _Invalid(f"{field} must be text")
    value = value.strip()
    if len(value) > limit:
        raise _Invalid(f"{field} is too long")
    if required and not value:
        raise _Invalid(f"{field} is required")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise _Invalid(f"{field} has control characters")
    return value


class _Changed(_Invalid):
    """A number or account selected in the editor is no longer available."""


class _BadEmail(_Invalid):
    """The email address has its own message in the editor."""


def admitted_contact(hass, entry, runtime, raw, previous, *, creating=False):
    """Every check of the Contacts panel before a manual contact is saved.

    Return the contact, its links and the known accounts. A route that another
    destination owns raises the conflict from ``check_namespace``.
    """
    store = runtime.contacts
    try:
        email = normalize_email(raw.get("email", previous.email if previous else ""))
    except ValueError as err:
        raise _BadEmail("Enter a valid email address.") from err
    if "quick_dial" in raw and not isinstance(raw["quick_dial"], bool):
        raise _Invalid("Invalid quick dial choice")
    if "ringtone_id" in raw:
        _require_ringtone(hass, entry, raw["ringtone_id"], previous)
    accounts = _ports(hass).accounts(entry)
    links = _links(entry, store, accounts, raw, previous)
    contact = _incoming_contact({**raw, "email": email}, _region(runtime), previous, links, creating_account=creating)
    viewers = _viewers(raw.get("visible_to", list(previous.visible_to) if previous else []), accounts)
    if viewers and contact.share_override != "share":
        raise _Invalid("Choose who can see this contact")
    contact = replace(contact, visible_to=viewers)
    if not contact.id:
        taken = _taken_ids(hass, entry, runtime)
        if links or creating:
            taken.update(key.casefold() for kind, key in _ports(hass).directory_owners(entry) if kind == "phone")
        contact = replace(contact, id=unique_id(slugify(contact.name) or "contact", taken))
    _checked(contact, creating_account=creating, previous=previous)
    if contact.has_route():
        _check_namespace(hass, entry, [contact], replacing={contact.id})
    return contact, links, accounts


def _links(entry, store, accounts, raw, previous) -> tuple[AccountLink, ...]:
    existing = previous.account_links if previous else ()
    if "account_links" not in raw:
        return existing
    requested = raw["account_links"]
    if not isinstance(requested, list) or len(requested) > MAX_PAGE:
        raise _Invalid("Choose SIP accounts from this integration")
    links: list[AccountLink] = []
    for fields in requested:
        if not isinstance(fields, dict) or set(fields) != {"entry_id", "subentry_id"}:
            raise _Invalid("Choose SIP accounts from this integration")
        try:
            link = AccountLink(**fields)
        except ValueError as err:
            raise _Invalid("Choose SIP accounts from this integration") from err
        if link.entry_id != entry.entry_id or link in links:
            raise _Invalid("Choose SIP accounts from this integration")
        if link.subentry_id not in accounts and link not in existing:
            raise _Changed("The selected SIP account no longer exists.")
        owner = store.contact_for_account(link.entry_id, link.subentry_id)
        if owner is not None and owner is not previous:
            raise _Changed("This SIP account already belongs to another contact.")
        links.append(link)
    return tuple(links)


def _numbers(value: Any, region: str, previous: Contact | None, *, linked: bool) -> tuple[ContactNumber, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or len(value) > _MAX_NUMBERS:
        raise _Invalid("numbers must be a short list")
    out: list[ContactNumber] = []
    claimed: set[str] = set()
    for item in value:
        if isinstance(item, str):
            item = {"raw": item}
        if not isinstance(item, dict):
            raise _Invalid("each number must be text or an object")
        raw = _text(item.get("raw"), "number", limit=64, required=True)
        if not any(ch.isdigit() for ch in raw):
            raise _Invalid("a number needs at least one digit")
        label = _text(item.get("label") or "other", "label", limit=32) or "other"
        number_id = _text(item.get("number_id"), "number_id", limit=64)
        if number_id:
            before = previous.number_by_id(number_id) if previous else None
            if before is None or number_id in claimed:
                raise _Changed("This number has changed. Reopen the contact.")
        else:
            # Older clients omit IDs. Only the same unchanged value can retain its identity.
            before = next((n for n in previous.numbers if n.raw == raw and n.number_id not in claimed),
                          None) if previous and "number_id" not in item else None
        if before is not None:
            number_id = before.number_id
            claimed.add(number_id)
        private = item.get("private", before.private if before else linked and label == "cell")
        if not isinstance(private, bool):
            raise _Invalid("Choose whether the number is private")
        out.append(ContactNumber(raw=raw, label=label, preferred=bool(item.get("preferred", False)),
                                 number_id=number_id, private=private))
    first = next((i for i, n in enumerate(out) if n.preferred), None)
    out = [replace(n, preferred=i == first) for i, n in enumerate(out)]
    numbers = with_e164(out, region)
    private_values = {n.e164 or n.raw for n in numbers if n.private}
    if any((n.e164 or n.raw) in private_values for n in numbers if not n.private):
        raise _Invalid("The same number cannot be both public and private.")
    return numbers


def _strings(value: Any, field: str, *, limit: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or len(value) > limit:
        raise _Invalid(f"{field} must be a short list")
    return tuple(dict.fromkeys(item for item in (_text(v, field) for v in value) if item))


def _checked(contact: Contact, *, creating_account: bool = False, previous: Contact | None = None) -> Contact:
    """Bounds for a contact that arrives as a stored-contact dict (import)."""
    _text(contact.id, "id", limit=_MAX_ID, required=True)
    _text(contact.name, "name", limit=_MAX_NAME)
    _text(contact.organization, "organization")
    extension = _text(contact.extension, "extension", limit=64)
    # Removing a linked account may leave just the person's saved email.
    # Keep that existing record editable without creating a dial target.
    retained = (previous is not None and previous.email and contact.email
                and not previous.account_links and not previous.has_directory_target())
    if not contact.display_name().strip() or not (
        contact.numbers or contact.sip_uris or extension or contact.account_links or creating_account or retained
    ):
        raise _Invalid("A contact needs a name and a dial target")
    if contact.share_override not in _OVERRIDES:
        raise _Invalid("share_override must be inherit, share or hide")
    if len(contact.numbers) > _MAX_NUMBERS or len(contact.sip_uris) > _MAX_URIS or len(contact.categories) > _MAX_CATEGORIES:
        raise _Invalid("too many numbers, SIP URIs or categories")
    for number in contact.numbers:
        if not any(ch.isdigit() for ch in _text(number.raw, "number", limit=64, required=True)):
            raise _Invalid("a number needs at least one digit")
        _text(number.label, "label", limit=32)
    for uri in contact.sip_uris:
        if not valid_sip_uri(_text(uri, "sip_uris", required=True)):
            raise _Invalid("Invalid SIP URI")
    for category in contact.categories:
        _text(category, "categories")
    return contact


def _roster_record(raw: dict[str, Any]) -> dict[str, Any]:
    """The roster-form leftovers of an input dict: fields that are not contact fields."""
    return {k: v for k, v in raw.items() if k not in _CONTACT_KEYS and k not in _ECHO_KEYS}


def _incoming_contact(raw: dict[str, Any], region: str, previous: Contact | None,
                      links: tuple[AccountLink, ...], *, creating_account: bool) -> Contact:
    linked = bool(links) or creating_account
    numbers = _numbers(raw.get("numbers"), region, previous, linked=linked)
    sip_uris = _strings(raw.get("sip_uris"), "sip_uris", limit=_MAX_URIS)
    extra = _roster_record(raw)
    if not numbers and extra.get("number"):
        numbers = _numbers([extra["number"]], region, previous, linked=linked)
    if not sip_uris and extra.get("sip_uri"):
        sip_uris = _strings([extra["sip_uri"]], "sip_uri", limit=1)
    name = _text(raw.get("name"), "name", limit=_MAX_NAME, required=True)
    extension = _text(raw.get("extension"), "extension", limit=64)
    override = raw.get("share_override", previous.share_override if previous else "inherit")
    if override not in _OVERRIDES:
        raise _Invalid("share_override must be inherit, share or hide")
    return Contact(
        id=_text(raw.get("id"), "id", limit=_MAX_ID),
        source_id=MANUAL_SOURCE,
        name=name,
        organization=_text(raw.get("organization"), "organization"),
        email=raw["email"],
        numbers=numbers,
        account_links=links,
        quick_dial=raw.get("quick_dial", previous.quick_dial if previous else True),
        directory_only=bool(previous and previous.directory_only and not extension),
        ringtone_id=raw.get("ringtone_id", previous.ringtone_id if previous else ""),
        sip_uris=sip_uris,
        extension=extension,
        categories=frozenset(_strings(raw.get("categories"), "categories", limit=_MAX_CATEGORIES)),
        share_override=override,
        enabled=bool(raw.get("enabled", True)),
        remote_uid=previous.remote_uid if previous else "",
        remote_etag=previous.remote_etag if previous else "",
        photo=previous.photo if previous else "",
    )


def _taken_ids(hass, entry, runtime) -> set[str]:
    """Casefolded ids in use anywhere in the directory namespace: store contacts and subentries."""
    taken = {c.id.casefold() for c in runtime.contacts.contacts()}
    taken.update(identity.casefold() for identity, _data, _sid in _ports(hass).subentry_contacts(entry))
    return taken


def _route_record(hass, entry, contact):
    record = roster_record_from_contact(contact)
    if _ports(hass).account_owns_name(entry, contact):
        # The account already owns this name. Validate all actual contact routes.
        record["name"] = contact.id
    return record


def _check_namespace(hass: HomeAssistant, entry, contacts: list[Contact], *, replacing: set[str]) -> None:
    """Reject a contact whose extension, number or name shadows an existing route."""
    if contacts:
        _ports(hass).check_namespace(hass, [_route_record(hass, entry, c) for c in contacts], replacing)


def _conflicts(
    hass: HomeAssistant, entry, contacts: list[Contact], replacing: set[str]
) -> list[dict[str, str]]:
    """Route conflicts of many contacts: ``incoming`` (id), ``name``, ``field`` and ``with`` (owner)."""
    if not contacts:
        return []
    found = _ports(hass).bulk_check_namespace(hass, [_route_record(hass, entry, c) for c in contacts], replacing)
    return [
        {"incoming": contacts[i].id, "name": contacts[i].name, "field": field, "with": owner}
        for i, field, owner in found
    ]


# -- list ---------------------------------------------------------------------------------


def _filtered_rows(hass, entry, runtime, msg, *, rows: list[_Row] | None = None, accounts=None) -> list[_Row]:
    """Apply the same filters to every page and the full export."""
    if rows is None:
        rows = _rows(hass, entry, runtime)
    source = msg.get("source_id")
    sources = (DIRECTORY_SOURCE, SUBENTRY_SOURCE) if source == "internal" else (source,)
    query = msg.get("query", "")
    def matches(contact):
        if contact_matches(contact, query):
            return True
        if accounts and contact.account_links:
            for link in contact.account_links:
                row = accounts.get(link.subentry_id)
                if row and any(query.casefold() in row[key].casefold() for key in ("name", "username", "extension")):
                    return True
        return False

    return [
        row for row in rows
        if (source is None or row.contact.source_id in sources)
        and ("kind" not in msg or row.kind == msg["kind"])
        and ("shared" not in msg or row.shared == msg["shared"])
        and matches(row.contact)
    ]


_FILTERS = {
    vol.Optional("query", default=""): vol.All(str, vol.Length(max=200)),
    vol.Optional("source_id"): str,
    vol.Optional("kind"): str,
    vol.Optional("category"): vol.In(("phonebook", "extensions", "automations", "groups", "services", "all_services")),
    vol.Optional("shared"): bool,
}


def _panel_matches(hass, entry, runtime, filters, rows, accounts, *, counts=None):
    """Keep the contact and its linked account together, including beyond the first page."""
    def in_category(row):
        category = filters.get("category")
        if category == "all_services":
            return row.category in ("automations", "groups", "services")
        return not category or row.category == category

    scope = {k: v for k, v in filters.items() if k != "kind"}
    matched = _filtered_rows(hass, entry, runtime, scope, rows=rows, accounts=accounts)
    grouped = {link.subentry_id for row in matched for link in row.contact.account_links}
    displayed = [row for row in matched if row.subentry_id not in grouped] if grouped else matched
    if counts is not None:
        counts["categories"] = {"all": len(displayed), **Counter(row.category for row in displayed)}
        counts["kinds"] = dict(Counter(row.kind for row in matched if in_category(row)))
    # An explicit type filter can still reach a linked account's own editor.
    if "kind" in filters:
        displayed = [row for row in matched if row.kind == filters["kind"]]
        grouped = {link.subentry_id for row in displayed for link in row.contact.account_links}
    if "category" in filters:
        displayed = [row for row in displayed if in_category(row)]
    if counts is not None:
        counts["address_book_count"] = sum(row.kind == "address_book" and row.contact.has_directory_target()
                                           for row in displayed)
    return displayed, grouped


def _visibility_revision(entry, runtime):
    return token(runtime.contacts.revision, str(entry.modified_at), str(getattr(runtime.directory, "generation", 0)))


@_command({
    **_FILTERS,
    vol.Optional("include_quick"): bool,
    vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
    vol.Optional("limit", default=100): vol.All(int, vol.Range(min=1, max=MAX_PAGE)),
})
async def websocket_list(hass, connection, msg, entry, runtime):
    if (sources := getattr(getattr(runtime, "contact_photos", None), "sources", None)) is not None:
        await sources.wait()
    rows = _rows(hass, entry, runtime)
    accounts = _ports(hass).accounts(entry, usage=False)
    counts = {}
    matched, grouped = _panel_matches(hass, entry, runtime, msg, rows, accounts,
                                     counts=counts if msg.get("include_quick") else None)
    grouped_accounts = {}
    if grouped:
        if msg.get("include_quick"):
            grouped_accounts = {row.subentry_id: row for row in rows if row.subentry_id in grouped}
        rows = [row for row in rows if row.subentry_id not in grouped]
    page = matched[msg["offset"]: msg["offset"] + msg["limit"]]
    duplicate_of = _duplicate_finder(rows, accounts) if page else None
    active = {key for key, row in accounts.items() if row["enabled"]} if msg.get("include_quick") else None
    store = runtime.contacts
    book = _book(entry, runtime)
    connection.send_result(msg["id"], {
        "items": [_item(entry, runtime, row, duplicate_of(row), accounts, active, grouped_accounts, book) for row in page],
        **counts,
        **({"quick_accounts": [{"subentry_id": k, "name": a["name"], "extension": a["extension"],
                            "automatic": store.quick.get(k) is None} for k, a in accounts.items() if k in active],
        "quick_revision": store.quick_revision,
        "visibility_revision": _visibility_revision(entry, runtime),
        "revision": store.revision} if active is not None else {}),
        "total": len(matched),
    })


@_command({vol.Required("key"): str, vol.Required("revision"): str})
async def websocket_remove_all_quick(hass, connection, msg, entry, runtime):
    """Remove just this address from defaults and explicit lists, including hidden slots."""
    store = runtime.contacts
    key = msg["key"]
    if msg["revision"] != store.quick_revision:
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")
        return
    active = {k for k, a in _ports(hass).accounts(entry, usage=False).items() if a["enabled"]}
    book = _book(entry, runtime)
    match = next(((row, choice) for row in _rows(hass, entry, runtime)
                  for choice in _assignments(store, row, active, book) if choice["key"] == key), None)
    if match is None:
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")
        return
    row, choice = match
    if choice["automatic"]:
        if favorite := book.linked_favorites.get(row.subentry_id):
            store.set_presentation([(favorite.source_id, favorite.id)], quick_dial=False, ringtone_id=None)
        if row.subentry_id:
            store.set_destination_visibility(row.subentry_id, "book", store.destination_viewers(row.subentry_id))
        else:
            store.set_presentation([(row.contact.source_id, row.contact.id)], quick_dial=False, ringtone_id=None)
    for viewer in store.quick.referencing(key):
        order = store.quick.layout(viewer).filter(lambda k: k != key)
        _ports(hass).save_quick(hass, viewer, order)
    if runtime.phonebook is not None and choice["automatic"]:
        await runtime.phonebook.async_refresh()
    connection.send_result(msg["id"], {"updated": True})


@_command({vol.Required("key"): str, vol.Required("revision"): str,
           vol.Required("add"): [str], vol.Required("remove"): [str]})
async def websocket_assign_quick(hass, connection, msg, entry, runtime):
    store = runtime.contacts
    try:
        if msg["revision"] != store.quick_revision:
            raise ValueError
        _ports(hass).assign_quick(hass, msg["key"], set(msg["add"]), set(msg["remove"]))
    except ValueError:
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")
        return
    connection.send_result(msg["id"], {"updated": True})


@_command({vol.Optional("subentry_id"): str, vol.Optional("contact_id"): str,
           vol.Optional("include_voicemail", default=False): bool})
async def websocket_accounts(hass, connection, msg, entry, runtime):
    """Resolve an exact account even when its contact is on a different page."""
    options = {}
    if msg["include_voicemail"]:
        try:
            options = await _ports(hass).mailbox_options(hass, entry)
        except (HomeAssistantError, ValueError):
            connection.send_error(msg["id"], "voicemail_unavailable", "Mailbox settings are unavailable.")
            return
    accounts = _ports(hass).accounts(entry)
    for identity, mailbox in options.pop("voicemail", {}).items():
        if identity in accounts:
            accounts[identity]["voicemail"] = mailbox
    selected = msg.get("subentry_id")
    if selected and selected not in accounts:
        connection.send_error(msg["id"], "contact_changed", "The selected SIP account no longer exists.")
        return
    if selected:
        key = _ports(hass).account_key(entry.subentries[selected])
        accounts[selected].update(_photo_fields(runtime, ("sip_account", key)))
    contact = runtime.contacts.contact_for_account(entry.entry_id, selected) if selected else None
    if "contact_id" in msg:
        chosen = runtime.contacts.manual_contact(msg["contact_id"])
        if not chosen or (contact and chosen is not contact):
            connection.send_error(msg["id"], "contact_changed", "This contact has changed. Reopen it.")
            return
        contact = chosen
    connection.send_result(msg["id"], {
        "entry_id": entry.entry_id,
        "accounts": list(accounts.values()),
        **options,
        "contact": _contact_item(runtime, contact) if contact else None,
        **({"contacts": [{"id": c.id, "name": c.display_name(), "extension": c.extension}
                         for c in runtime.contacts.contacts(MANUAL_SOURCE)]}
           if selected and contact is None else {}),
    })


# Only explicit administrative actions can affect mailbox delivery. A save,
# directory import or CardDAV update never reaches either command.
_MAILBOX_ERRORS = {
    "contact_changed": "The account or contact changed. Reopen it.",
    "invalid_email": "Enter a valid email address.",
    "smtp_unavailable": "Check the selected SMTP sender and recipient.",
    "voicemail_delete_confirmation": "Confirm deleting the mailbox and its recordings.",
    "voicemail_transcription_unavailable": "Check the voicemail transcription settings.",
    "voicemail_unavailable": "Check the mailbox settings.",
}


async def _mailbox_command(command, hass, connection, msg, entry):
    try:
        result = await command(hass, entry, msg)
    except (ValueError, HomeAssistantError) as err:
        code = str(err) if str(err) in _MAILBOX_ERRORS else "voicemail_unavailable"
        connection.send_error(msg["id"], code, _MAILBOX_ERRORS[code])
        return
    connection.send_result(msg["id"], result)


@_command({
    vol.Required("contact_id"): str,
    vol.Required("subentry_id"): str,
    vol.Required("revision"): str,
    vol.Required("enabled"): bool,
    vol.Required("transcription_enabled"): bool,
    vol.Required("delivery"): vol.In(("keep", "off", "contact")),
    vol.Optional("email", default=""): str,
    vol.Optional("sender_id", default=""): str,
    vol.Optional("remove_previous", default=False): bool,
    vol.Optional("confirm_delete", default=False): bool,
})
async def websocket_set_voicemail(hass, connection, msg, entry, runtime):
    await _mailbox_command(_ports(hass).set_voicemail, hass, connection, msg, entry)


@_command({vol.Required("recipient_id"): str})
async def websocket_remove_recipient(hass, connection, msg, entry, runtime):
    await _mailbox_command(_ports(hass).remove_recipient, hass, connection, msg, entry)


@_command({
    **_FILTERS,
    vol.Required("format"): vol.In(("csv", "vcf", "json")),
    vol.Optional("include_private", default=False): bool,
    vol.Optional("scope", default="all"): vol.In(("all", "contacts", "accounts", "services")),
    vol.Optional("migration", default=False): bool,
})
async def websocket_export(hass, connection, msg, entry, runtime):
    """Export a coherent admin-only snapshot, including matches beyond the current page."""
    if "category" in msg:
        filtered, _ = _panel_matches(hass, entry, runtime, msg, _rows(hass, entry, runtime),
                                     _ports(hass).accounts(entry, usage=False))
    else:
        filtered = _filtered_rows(hass, entry, runtime, msg)
    selected = [r for r in filtered if (r.shared or msg["include_private"])
                and msg["scope"] in ("all", export_scope(r.kind))]
    suggestions = (extension_suggestions(selected) if msg["migration"] and msg["format"] == "json" else None)
    rows = [row for row in selected if row.contact.source_id != MANUAL_SOURCE or row.contact.has_directory_target()]
    if len(rows) > MAX_BATCH:
        connection.send_error(msg["id"], "content_too_large", "This export is too large. Narrow the filters and try again.")
        return
    content = await hass.async_add_executor_job(export_file, rows, msg["format"], dict(entry.subentries), suggestions)
    if _too_large(content):
        connection.send_error(msg["id"], "content_too_large", "This export is too large. Narrow the filters and try again.")
        return
    connection.send_result(msg["id"], {"count": len(rows), "content": content})


@_command({vol.Required("reference"): dict})
async def websocket_create_destination(hass, connection, msg, entry, runtime):
    """Explicit, single native creation. No owner changes during a bulk import."""
    try:
        create = _ports(hass).prepare_destination(hass, entry, msg["reference"])
        create()
    except ValueError:
        connection.send_error(msg["id"], "invalid_contact",
                              "This call destination cannot be added. Check its settings in VoIP Stack.")
        return
    connection.send_result(msg["id"], {})


# -- save / delete / share ------------------------------------------------------------------


def _person_changed(hass, msg, previous, person) -> bool:
    """Compare the original assignment and HA's selected person id only for this save."""
    if "previous_person" in msg and previous != msg["previous_person"]:
        return True
    if "selected_person_id" not in msg:
        return False
    if not person or not person.startswith("person."):
        return True
    if row := er.async_get(hass).async_get(person):
        return row.unique_id != msg["selected_person_id"]
    state = hass.states.get(person)
    return state is None or state.attributes.get("id") != msg["selected_person_id"]


@_command({
    vol.Required("contact"): dict,
    vol.Optional("previous_identities"): {str: str},
    vol.Optional("identity_account_id"): str,
    vol.Optional("identity_only"): bool,
    vol.Optional("confirm_person_change"): bool,
    vol.Optional("previous_person"): str,
    vol.Optional("selected_person_id"): str,
    vol.Optional("previous_revision"): str,
    vol.Optional("create_account"): {vol.Required("extension"): vol.All(str, vol.Length(max=64))},
})
async def websocket_save(hass, connection, msg, entry, runtime):
    raw = msg["contact"]
    store = runtime.contacts
    if (
        raw.get("source_id", MANUAL_SOURCE) != MANUAL_SOURCE
        or raw.get("kind", "address_book") != "address_book"
        or "subentry_id" in raw
        or ((record := _roster_record(raw)) and not is_address_book_record(record))
    ):
        connection.send_error(msg["id"], "not_address_book", "Only manual address-book contacts can be saved")
        return
    wanted = str(raw.get("id") or "").strip()
    previous = store.manual_contact(wanted)
    creating = "create_account" in msg
    if "previous_revision" in msg and (not previous or msg["previous_revision"] != store.revision):
        connection.send_error(msg["id"], "contact_changed", "This contact has changed. Reopen it.")
        return
    if wanted and previous is None and wanted.casefold() in _taken_ids(hass, entry, runtime) - {
        c.id.casefold() for c in store.contacts(MANUAL_SOURCE)
    }:
        connection.send_error(msg["id"], "not_address_book", "That id belongs to a read-only contact")
        return
    try:
        contact, links, accounts = admitted_contact(hass, entry, runtime, raw, previous, creating=creating)
    except _BadEmail as err:
        connection.send_error(msg["id"], "invalid_email", str(err))
        return
    except _Changed as err:
        connection.send_error(msg["id"], "contact_changed", str(err))
        return
    except _Invalid as err:
        connection.send_error(msg["id"], "invalid_contact", str(err))
        return
    except ValueError as err:
        details = getattr(err, "placeholders", None)
        if details:
            connection.send_error(msg["id"], "namespace_conflict", str(err),
                                  translation_key="contact_route_conflict", translation_domain=_ports(hass).domain,
                                  translation_placeholders=details)
        else:
            connection.send_error(msg["id"], "namespace_conflict", str(err))
        return
    try:
        def identity(key):
            account = accounts[key]
            return account.get("person", "")

        for key, expected in msg.get("previous_identities", {}).items():
            if key not in accounts or identity(key) != expected:
                raise _Changed("The account changed. Reopen it.")

        person = _text(raw.get("person"), "person") if "person" in raw else None
        selected = msg.get("identity_account_id")
        original = store.person_for(wanted)
        if selected:
            if (previous or selected not in accounts or accounts[selected].get("contact_id")
                    or not any(link.subentry_id == selected for link in links)):
                raise _Changed("The account changed. Reopen it.")
            row = entry.subentries[selected]
            original = identity(selected)
        if _person_changed(hass, msg, original, person):
            raise _Changed("The person assignment changed. Reopen the editor and try again.")
        if msg.get("identity_only"):
            if not selected or creating or person is None or len(links) != 1:
                raise _Invalid("Choose one SIP account")
            _ports(hass).save_identity(hass, entry, row, person)
            connection.send_result(msg["id"], {"contact": {"id": "", "name": row.title, "person": person,
                "account_links": [links[0].to_dict()]}})
            return
        for link in links:
            if link.subentry_id == selected or (previous and link in previous.account_links):
                continue
            other = identity(link.subentry_id)
            if not other:
                continue
            if not (person or original) and not msg.get("confirm_person_change"):
                person = other
            elif (person or original) != other and not msg.get("confirm_person_change"):
                raise _Changed("Choose which person the linked accounts should share.")
        if creating:
            extension = _text(msg["create_account"]["extension"], "extension", limit=64, required=True)
            if not extension.isascii() or not extension.isdigit():
                raise _Invalid("Enter a numeric extension for the SIP account.")
            flow_id = await _ports(hass).start_account(hass, entry, contact, person, extension)
            connection.send_result(msg["id"], {"flow_id": flow_id, "contact_id": contact.id})
            return
        store.upsert_manual([contact], person=person)
    except _Changed as err:
        connection.send_error(msg["id"], "contact_changed", str(err))
        return
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_contact", str(err))
        return
    connection.send_result(msg["id"], {"contact": _contact_item(runtime, store.manual_contact(contact.id))})


@_command({vol.Required("ids"): vol.All([str], vol.Length(max=MAX_BATCH))})
async def websocket_delete(hass, connection, msg, entry, runtime):
    try:
        removed = delete_contacts(hass, entry, runtime, msg["ids"])
    except ValueError as err:
        connection.send_error(msg["id"], "namespace_conflict", str(err))
        return
    connection.send_result(msg["id"], {"removed": removed})


def delete_contacts(hass, entry, runtime, ids: Collection[str]) -> int:
    """Delete manual contacts and release them from conference groups, or raise before any write."""
    store, wanted = runtime.contacts, set(ids)
    stored = store.contacts(MANUAL_SOURCE)
    doomed = [c.id for c in stored if c.id in wanted]
    commit = _release_from_groups(hass, entry, runtime, doomed, [c for c in stored if c.id not in wanted])
    removed = store.remove_manual(list(ids)) if ids else 0
    commit()
    return removed


def _require_ringtone(hass, entry, value, previous=None):
    if not isinstance(value, str) or (value and not (previous and previous.ringtone_id == value)
            and not any(opt["value"] == value for opt in _ports(hass).ringtones(entry))):
        raise _Invalid("Choose an existing ringtone")


@_command({
    vol.Required("targets"): vol.All([{
        vol.Required("source_id"): str,
        vol.Required("id"): str,
    }], vol.Length(min=1, max=MAX_BATCH)),
    vol.Optional("quick_dial"): bool,
    vol.Optional("ringtone_id"): str,
    vol.Optional("revision"): str,
})
async def websocket_set_presentation(hass, connection, msg, entry, runtime):
    store = runtime.contacts
    if "revision" in msg and msg["revision"] != store.revision:
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")
        return
    try:
        if "ringtone_id" in msg:
            _require_ringtone(hass, entry, msg["ringtone_id"])
        refs = [(r["source_id"], r["id"]) for r in msg["targets"]]
        store.set_presentation(refs, quick_dial=msg.get("quick_dial"), ringtone_id=msg.get("ringtone_id"))
    except (KeyError, ValueError):
        connection.send_error(msg["id"], "invalid_contact", "Check the selected contacts and ringtone")
        return
    connection.send_result(msg["id"], {"count": len(set(refs))})


_DESTINATION_TYPES = {"contact", "group", "paging", "phone"}
_VISIBILITY = vol.In(("quick", "book", "hidden"))
_VIEWERS = {
    vol.Optional("visible_to", default=list): [str],
    vol.Optional("previous_visible_to", default=list): [str],
}


def _viewers(values, accounts) -> tuple[str, ...]:
    if not isinstance(values, list) or not all(isinstance(v, str) and v in accounts for v in values):
        raise _Invalid("The selected SIP account no longer exists.")
    return tuple(dict.fromkeys(values))


_SELECTION = vol.All([{vol.Required("source_id"): str, vol.Required("id"): str}], vol.Length(max=MAX_BATCH))


_BULK_SELECTION = {
    vol.Required("filters"): _FILTERS,
    vol.Required("revision"): str,
    vol.Required("all_results"): bool,
    vol.Optional("targets", default=list): _SELECTION,
    vol.Optional("exclude", default=list): _SELECTION,
    vol.Optional("confirmation"): str,
}


def _bulk_selection(hass, entry, runtime, msg, accounts):
    """Resolve the panel's selection on the current full result, across pages."""
    all_results = msg["all_results"]
    if (msg["revision"] != _visibility_revision(entry, runtime)
            or all_results == bool(msg["targets"]) or (not all_results and msg["exclude"])):
        raise _Changed
    rows, _ = _panel_matches(hass, entry, runtime, msg["filters"], _rows(hass, entry, runtime), accounts)
    refs = {(r["source_id"], r["id"]) for r in (msg["exclude"] if all_results else msg["targets"])}
    matched = {(r.contact.source_id, r.subentry_id or r.contact.id): r for r in rows}
    if len(matched) != len(rows) or not refs.issubset(matched):
        raise _Changed
    selected = matched.keys() - refs if all_results else refs
    if not selected:
        raise _Changed
    witness = token(msg["revision"], str(all_results), repr(sorted(msg["filters"].items())), repr(sorted(refs)))
    return matched, selected, witness


@_command({
    **_BULK_SELECTION,
    vol.Exclusive("quick_dial", "change"): bool,
    vol.Exclusive("ringtone_id", "change"): str,
})
async def websocket_bulk_presentation(hass, connection, msg, entry, runtime):
    """Set one address-book preference without changing audiences or personal lists."""
    try:
        matched, selected, witness = _bulk_selection(
            hass, entry, runtime, msg, _ports(hass).accounts(entry, usage=False))
    except _Changed:
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")
        return
    try:
        if "quick_dial" not in msg:
            _require_ringtone(hass, entry, msg["ringtone_id"])
    except (KeyError, _Invalid):
        connection.send_error(msg["id"], "invalid_contact", "Check the selected contacts and ringtone")
        return
    active = {MANUAL_SOURCE, *(sid for sid, source in _address_books(entry).items()
                              if source.data.get("enabled", True))}
    updates = []
    protected = 0
    for ref in selected:
        row = matched[ref]
        contact = row.contact
        if (row.kind != "address_book" or contact.source_id not in active or not contact.enabled
                or not contact.has_directory_target()
                or msg.get("quick_dial") and not (row.shared or contact.visible_to and contact.share_override == "share")):
            protected += 1
            continue
        if (msg.get("quick_dial", contact.quick_dial) != contact.quick_dial
                or msg.get("ringtone_id", contact.ringtone_id) != contact.ringtone_id):
            updates.append(ref)
    result = {"selected": len(selected), "changed": len(updates), "protected": protected}
    confirmation = token(witness, "presentation", str(msg.get("quick_dial")), msg.get("ringtone_id", ""), repr(result))
    if "confirmation" not in msg:
        connection.send_result(msg["id"], {**result, "confirmation": confirmation})
        return
    if msg["confirmation"] != confirmation:
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")
        return
    runtime.contacts.set_presentation(updates, quick_dial=msg.get("quick_dial"), ringtone_id=msg.get("ringtone_id"))
    connection.send_result(msg["id"], result)


@_command({
    **_BULK_SELECTION,
    vol.Required("value"): vol.In(("share", "hide", "selected")),
    vol.Optional("visible_to", default=list): [str],
    vol.Optional("apply_to_new", default=False): bool,
})
async def websocket_bulk_visibility(hass, connection, msg, entry, runtime):
    """Preview and recheck the complete selection before any source or contact changes."""
    def reject():
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")

    filters = msg["filters"]
    source = filters.get("source_id")
    all_results, future = msg["all_results"], msg["apply_to_new"]
    store = runtime.contacts
    sources = _address_books(entry)
    owner = sources.get(source)
    value = msg["value"]
    if (value == "selected") != bool(msg["visible_to"]):
        return reject()
    if future and (not all_results or value == "selected" or filters["query"]
                   or "shared" in filters or "category" in filters or filters.get("kind", "address_book") != "address_book"
                   or source != MANUAL_SOURCE and (owner is None or not owner.data.get("enabled", True))):
        return reject()
    accounts = _ports(hass).accounts(entry, usage=False)
    try:
        viewers = _viewers(msg["visible_to"], accounts)
        matched, selected, witness = _bulk_selection(hass, entry, runtime, msg, accounts)
    except _Invalid:
        return reject()
    mode = "caller_id_only" if value == "hide" else "all"
    contacts, destinations = [], []
    protected = changed = 0
    for ref, row in matched.items():
        contact = row.contact
        native = row.subentry_id
        if ref not in selected and not future:
            continue
        audience = store.destination_viewers(native) if native else contact.visible_to
        # A collection-wide operation must never turn a private subset public
        # or silently publish a different address book's caller-ID-only rows.
        restricted = audience and (not viewers or not set(viewers).issubset(audience))
        if native:
            record = entry.subentries.get(native)
            if restricted or (row.kind != "assist" and (not record or record.subentry_type not in _DESTINATION_TYPES)):
                protected += 1
                continue
            if (store.destination_visibility(native) == "hidden") != (value == "hide") or audience != viewers:
                destinations.append((native, value == "hide", viewers))
                changed += 1
            continue
        book = sources.get(contact.source_id)
        if contact.source_id != MANUAL_SOURCE and (book is None or not book.data.get("enabled", True)):
            protected += 1
            continue
        if (ref not in selected or not contact.enabled or not contact.has_directory_target()
                or restricted or all_results and value != "hide" and
                (contact.share_override == "hide" or not row.shared and source != contact.source_id and not audience)):
            if ref in selected:
                protected += 1
            # An inherited exclusion must keep its old effective audience even
            # when the source's default flips in this transaction.
            if future and contact.share_override == "inherit" and row.shared != (mode == "all"):
                contacts.append((*ref, "share" if row.shared else "hide", ()))
            continue
        desired = "inherit" if future else "hide" if value == "hide" else "share"
        differs = row.shared != (value == "share") or audience != viewers
        if differs:
            changed += 1
        if (future or differs) and (desired != contact.share_override or audience != viewers):
            contacts.append((*ref, desired, viewers))
    # Bind confirmation to the exact operation, including the distinction
    # between selecting a source and individually choosing its current rows.
    confirmation = token(witness, value, str(future), str(len(selected)), str(changed), str(protected), *viewers)
    result = {"selected": len(selected), "changed": changed, "protected": protected, "apply_to_new": future}
    if "confirmation" not in msg:
        connection.send_result(msg["id"], {**result, "confirmation": confirmation})
        return
    if msg["confirmation"] != confirmation:
        return reject()
    # No await between the revision check and the one contact publication.
    source_changed = False
    if future and owner is not None and owner.data.get("share_mode") != mode:
        source_changed = hass.config_entries.async_update_subentry(
            entry, owner, data={**owner.data, "share_mode": mode})
    manual = mode if future and source == MANUAL_SOURCE and mode != store.manual_share_mode else None
    store.apply_visibility(contacts, destinations, manual_mode=manual, source_changed=source_changed)
    if runtime.phonebook is not None:
        await runtime.phonebook.async_refresh()
    connection.send_result(msg["id"], result)


@_command({
    vol.Required("contact_id"): str,
    vol.Required("source_id"): str,
    vol.Required("value"): vol.In(_OVERRIDES),
    vol.Required("quick_dial"): bool,
    vol.Optional("previous_override"): vol.In(_OVERRIDES),
    vol.Optional("previous_quick_dial"): bool,
    **_VIEWERS,
})
async def websocket_set_contact_visibility(hass, connection, msg, entry, runtime):
    store = runtime.contacts
    source = msg["source_id"]
    current = next((c for c in store.contacts(source) if c.id == msg["contact_id"]), None)
    # Everyone and Nobody both have empty viewer lists. An old panel
    # without a snapshot must never publish an explicitly hidden contact.
    if (current is None or list(current.visible_to) != msg["previous_visible_to"]
            or current.share_override != msg.get("previous_override", current.share_override)
            or current.quick_dial != msg.get("previous_quick_dial", current.quick_dial)
            or ("previous_override" not in msg and current.share_override == "hide" and msg["value"] != "hide")):
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")
        return
    try:
        viewers = _viewers(msg["visible_to"], _ports(hass).accounts(entry))
        store.set_contact_visibility(source, current.id, value=msg["value"],
                                     quick_dial=msg["quick_dial"], visible_to=viewers)
    except (ValueError, KeyError, _Invalid):
        connection.send_error(msg["id"], "invalid_contact", "Check the selected contacts and ringtone")
        return
    if runtime.phonebook is not None:
        await runtime.phonebook.async_refresh()
    connection.send_result(msg["id"], {})


@_command({
    vol.Required("subentry_id"): str,
    vol.Required("previous"): _VISIBILITY,
    vol.Required("visibility"): _VISIBILITY,
    **_VIEWERS,
})
async def websocket_set_destination_visibility(hass, connection, msg, entry, runtime):
    """Update presentation without disabling a service or touching its settings."""
    identity = msg["subentry_id"]
    owner = entry.subentries.get(identity)
    if (owner is None or owner.subentry_type not in _DESTINATION_TYPES) and not any(
            row.kind == "assist" and row.subentry_id == identity for row in _rows(hass, entry, runtime)):
        connection.send_error(msg["id"], "not_found", "Unknown contact")
        return
    store = runtime.contacts
    if (store.destination_visibility(identity) != msg["previous"]
            or list(store.destination_viewers(identity)) != msg["previous_visible_to"]):
        connection.send_error(msg["id"], "contact_changed", "Contacts changed. Refresh and retry.")
        return
    try:
        viewers = _viewers(msg["visible_to"], _ports(hass).accounts(entry))
    except _Invalid as err:
        connection.send_error(msg["id"], "invalid_contact", str(err))
        return
    store.set_destination_visibility(identity, msg["visibility"], viewers)
    if runtime.phonebook is not None:
        await runtime.phonebook.async_refresh()
    connection.send_result(msg["id"], {})


@_command({
    # Not "id": that key is the websocket message id.
    vol.Required("contact_id"): str,
    vol.Required("value"): vol.In(_OVERRIDES),
})
async def websocket_set_share(hass, connection, msg, entry, runtime):
    try:
        runtime.contacts.set_share_override(msg["contact_id"], msg["value"])
    except KeyError:
        connection.send_error(msg["id"], "not_found", "Unknown contact")
        return
    connection.send_result(msg["id"], {})


@_command({
    # Not "id": that key is the websocket message id.
    vol.Required("contact_id"): str,
    # Base64 image data, or null to remove the photo.
    vol.Required("data"): vol.Any(None, str),
})
async def websocket_set_photo(hass, connection, msg, entry, runtime):
    store, photos = runtime.contacts, getattr(runtime, "contact_photos", None)
    contact_id = msg["contact_id"]
    current = store.manual_contact(contact_id)
    if current is None:
        if contact_id.casefold() in _taken_ids(hass, entry, runtime):
            connection.send_error(msg["id"], "not_address_book", "Only manual address-book contacts can have a photo here")
        else:
            connection.send_error(msg["id"], "not_found", "Unknown contact")
        return
    if photos is None:
        connection.send_error(msg["id"], "not_loaded", "VoIP Stack is not loaded")
        return
    pid = ""
    if msg["data"] is not None:
        try:
            if len(msg["data"]) > MAX_PHOTO_UPLOAD:
                raise ValueError("photo is too large")
            pid = await photos.async_store(base64.b64decode(msg["data"], validate=True))
        except (binascii.Error, ValueError):
            connection.send_error(msg["id"], "invalid_photo", "The photo is too large or not an image")
            return
        # Decoding yields to the event loop. A concurrent delete must not recreate this contact.
        if runtime.contacts is not store or store.manual_contact(contact_id) is not current:
            connection.send_error(msg["id"], "contact_changed", "The contact changed. Reload before saving its photo.")
            return
    updated = replace(current, photo=pid)
    if updated != current:
        store.upsert_manual([updated])
    connection.send_result(msg["id"], {"contact": _contact_item(runtime, updated)})


# -- import -------------------------------------------------------------------------------------


def _too_large(content: str) -> bool:
    return len(content) > MAX_IMPORT_BYTES or len(content.encode("utf-8", "replace")) > MAX_IMPORT_BYTES


def _parse_cards(kind: str, content: str) -> tuple[list[ParsedCard], list[str]]:
    return parse_vcards(content) if kind == "vcf" else parse_contacts_csv(content)


def _import_contacts(
    cards: list[ParsedCard], errors: list[str], region: str, photo_for: Callable[[ParsedCard], str] | None
) -> tuple[list[Contact], list[str]]:
    errors = list(errors)
    contacts = []
    for contact in cards_to_contacts(cards, source_id=MANUAL_SOURCE, region=region, photo_for=photo_for):
        if not contact.display_name() or not (contact.numbers or contact.sip_uris or contact.extension):
            errors.append(f"skipped {contact.display_name() or 'a card'}: no name or no number")
            continue
        try:
            contacts.append(_checked(contact))
        except _Invalid as err:
            errors.append(f"skipped {contact.display_name()}: {err}")
    return contacts, errors


async def _store_card_photos(runtime, cards: list[ParsedCard]) -> Callable[[ParsedCard], str] | None:
    """Keep the photos of these cards; the card-to-photo-id lookup, or None without photos."""
    photos = getattr(runtime, "contact_photos", None)
    with_photo = [card for card in cards if card.photo and not card.is_group]
    if photos is None or not with_photo:
        return None
    ids = await photos.async_store_many([card.photo for card in with_photo])
    by_card = {id(card): pid for card, pid in zip(with_photo, ids, strict=True)}
    return lambda card: by_card.get(id(card), "")


def _plan_import(hass, entry, runtime, incoming, region, mode) -> tuple[dict[str, Contact], ImportPlan]:
    existing = {c.id: in_region(c, region) for c in runtime.contacts.contacts(MANUAL_SOURCE)}
    return existing, plan_import(
        incoming, existing, _taken_ids(hass, entry, runtime), merge=mode == "merge",
        check_routes=lambda rows, freed: _conflicts(hass, entry, rows, freed),
    )


@_command({
    vol.Required("format"): vol.In(("vcf", "csv", "json")),
    vol.Required("content"): str,
    # The commit mode the admin is considering: replace frees every stored manual contact's routes.
    vol.Optional("mode", default="merge"): vol.In(("merge", "replace")),
})
async def websocket_import_preview(hass, connection, msg, entry, runtime):
    if _too_large(msg["content"]):
        connection.send_error(msg["id"], "content_too_large", "The file is too large to import")
        return
    region = _region(runtime)
    references = []
    suggestions = []
    protected = []
    errors = []
    if msg["format"] == "json":
        try:
            incoming, references, suggestions = await hass.async_add_executor_job(read_file, msg["content"])
            contacts = [_checked(in_region(c, region)) for c in incoming]
        except (vol.Invalid, ValueError, TypeError, RecursionError):
            connection.send_error(msg["id"], "invalid_format", "Choose a VoIP Stack JSON export from Contacts.")
            return
    else:
        cards, errors = await hass.async_add_executor_job(_parse_cards, msg["format"], msg["content"])
        protected = [card for card in cards if card.voip_reference]
        if protected:
            cards = [card for card in cards if not card.voip_reference]
        # A preview stores photo files, never contacts: an unused file is pruned later.
        photo_for = await _store_card_photos(runtime, cards)
        contacts, errors = await hass.async_add_executor_job(_import_contacts, cards, errors, region, photo_for)
    if len(contacts) + len(references) + len(protected) > MAX_BATCH:
        connection.send_error(msg["id"], "content_too_large",
                              "The file contains too many contacts. Split it into smaller files.")
        return

    def can_add(record):
        try:
            _ports(hass).check_destination(hass, entry, record)
        except ValueError:
            return False
        return True

    managed = []
    if protected:
        managed = review_portable(protected, _rows(hass, entry, runtime))
    elif references:
        managed = review_references(references, contacts, _rows(hass, entry, runtime), entry.subentries, can_add)
    try:
        _, plan = _plan_import(hass, entry, runtime, contacts, region, msg["mode"])
    except ValueError as err:
        connection.send_error(msg["id"], "namespace_conflict", str(err))
        return
    duplicates = [
        {"incoming": incoming.to_dict(), "existing_id": stored.id, "existing_name": stored.display_name()}
        for incoming, stored in plan.matches
    ]
    skipped = {row["incoming"] for row in plan.conflicts}
    hints = [{**hint, "contact": plan.target_ids.get(hint["contact"], "")}
             for hint in suggestions if hint["contact"] not in skipped]
    connection.send_result(msg["id"], {
        **({"suggestions": hints} if hints else {}),
        "visibility_options": True,
        "contacts": [c.to_dict() for c in contacts],
        "duplicates": duplicates,
        "unchanged": plan.unchanged,
        "revision": plan.revision(runtime.contacts.revision, msg["mode"]),
        "references": managed,
        "conflicts": plan.conflicts,
        "errors": errors,
    })


@_command({
    vol.Required("contacts"): vol.All([dict], vol.Length(max=MAX_BATCH)),
    vol.Required("mode"): vol.In(("merge", "replace")),
    vol.Optional("skip_conflicts", default=False): bool,
    vol.Optional("quick_dial"): bool,
    vol.Optional("publish"): bool,
    vol.Optional("revision"): str,
})
async def websocket_import_commit(hass, connection, msg, entry, runtime):
    store = runtime.contacts
    region = _region(runtime)
    try:
        incoming = []
        for raw in msg["contacts"]:
            if "visible_to" in raw or "ringtone_id" in raw or "account_links" in raw or (isinstance(raw.get("numbers"), list) and any(
                isinstance(n, dict) and ("number_id" in n or "private" in n) for n in raw["numbers"]
            )):
                raise _Invalid("Account links and local number settings cannot be imported.")
            try:
                contact = Contact.from_dict(raw)
            except (KeyError, TypeError, ValueError, AttributeError) as err:
                raise _Invalid("a contact is malformed") from err
            if contact.source_id != MANUAL_SOURCE:
                raise _Invalid("only manual contacts can be imported")
            if "quick_dial" in msg or "publish" in msg:
                contact = replace(contact, directory_only=not contact.extension,
                                  quick_dial=msg.get("quick_dial", False),
                                  share_override=contact.share_override if msg.get("publish", True) else "hide")
            incoming.append(_checked(in_region(contact, region)))
    except _Invalid as err:
        connection.send_error(msg["id"], "invalid_contact", str(err))
        return
    # A photo id only counts when its file is here: a client cannot attach another file.
    photos = getattr(runtime, "contact_photos", None)
    wanted = {c.photo for c in incoming if c.photo}
    present = await photos.async_existing(wanted) if photos is not None and wanted else set()
    incoming = [c if c.photo in present or not c.photo else replace(c, photo="") for c in incoming]
    if not incoming:
        connection.send_error(msg["id"], "invalid_contact", "No contacts can be imported. Existing contacts were kept.")
        return
    try:
        stored, plan = _plan_import(hass, entry, runtime, incoming, region, msg["mode"])
    except ValueError as err:
        connection.send_error(msg["id"], "namespace_conflict", str(err))
        return
    if runtime.contacts is not store or (
        "revision" in msg and msg["revision"] != plan.revision(store.revision, msg["mode"])
    ):
        connection.send_error(msg["id"], "preview_changed", "Contacts changed. Review the new preview before importing.")
        return
    merge = msg["mode"] == "merge"
    changes = plan.changes
    conflicts = plan.conflicts
    if conflicts and not msg["skip_conflicts"]:
        names = ", ".join(
            f"{c['name'] or c['incoming']} ({c['field']} used by {c['with'] or 'a route'})"
            for c in conflicts[:MAX_CONFLICTS_NAMED]
        )
        more = f" and {len(conflicts) - MAX_CONFLICTS_NAMED} more" if len(conflicts) > MAX_CONFLICTS_NAMED else ""
        connection.send_error(
            msg["id"], "namespace_conflict",
            f"{len(conflicts)} contact(s) conflict with existing routes: {names}{more}",
        )
        return
    if not merge and not changes:
        connection.send_error(msg["id"], "namespace_conflict", "No contacts can be imported. Existing contacts were kept.")
        return

    added = len(changes) if not merge else sum(1 for cid in changes if cid not in stored)
    updated = len(changes) - added if merge else 0
    if merge:
        if changes:
            store.upsert_manual(changes.values())
        removed = 0
    else:
        try:
            commit = _release_from_groups(
                hass, entry, runtime, [cid for cid in stored if cid not in changes], changes.values())
        except ValueError as err:
            connection.send_error(msg["id"], "namespace_conflict", str(err))
            return
        # A replacement import may reuse an old id for a different person.
        store.replace_manual(changes.values(), preserve_people=False)
        commit()
        removed = len(stored)
    connection.send_result(msg["id"], {
        "added": added, "updated": updated, "removed": removed,
        "skipped": [c["name"] or c["incoming"] for c in conflicts],
    })


# -- sources ------------------------------------------------------------------------------------------


def _collection_names(data: Any) -> list[str]:
    names = []
    for url in data.get("collections") or ():
        segments = [unquote(s) for s in urlsplit(str(url)).path.split("/") if s]
        if segments:
            names.append(segments[-1])
    return names


def _source_status(runtime, source) -> dict[str, Any]:
    manager = getattr(runtime, "contact_sync", None)
    status = manager.status().get(source.subentry_id) if manager is not None else None
    if status is not None:
        return _status_dict(status)
    enabled = bool(source.data.get("enabled", True))
    return {
        "source_id": source.subentry_id,
        "state": "idle" if enabled else "disabled",
        "last_success": None,
        "last_error": "",
        "count": len(runtime.contacts.contacts(source.subentry_id)) if enabled else 0,
        "next_sync": None,
    }


def _source_dict(runtime, source) -> dict[str, Any]:
    """A source's settings. The URL is reduced to its host: no path, login or password."""
    data = source.data
    return {
        "id": source.subentry_id,
        "title": source.title,
        "host": urlsplit(str(data.get("url") or "")).hostname or "",
        "collections": _collection_names(data),
        "share_mode": data.get("share_mode", "caller_id_only"),
        "share_categories": [str(c) for c in data.get("share_categories") or ()],
        "interval_minutes": data.get("interval_minutes"),
        "enabled": bool(data.get("enabled", True)),
        "precedence": precedence_of(data),
        "status": _source_status(runtime, source),
    }


def esp_stats(entry, runtime, book: ContactBook) -> dict[str, Any]:
    """What a managed ESP is offered, by the selection the LDAP server applies.

    ``internal`` is ``ldap_internal_count``, which does not subtract an ESP's
    own row (the firmware skips it per phone), so this is the conservative,
    phone-agnostic figure. The ranked contacts are the book's shared set in
    share order: manual contacts and the publishable remote ones. The first
    ``budget`` of them fit; the rest are left out.
    """
    reserve = runtime.contacts.settings().esp_reserve
    internal = ldap_internal_count(runtime)
    budget = esp_contact_budget(internal, reserve)
    ranked = [c for c in book.shared() if c.quick_dial and (c.source_id == MANUAL_SOURCE or is_publishable(c))]
    return {
        "internal": internal,
        "reserve": reserve,
        "budget": budget,
        "shared": len(ranked),
        "left_out": [c.id for c in ranked[budget:]],
    }


@_command({})
async def websocket_sources(hass, connection, msg, entry, runtime):
    book = _book(entry, runtime)
    esp = esp_stats(entry, runtime, book)
    shared_count = len(book.shared())
    warnings = []
    if shared_count > DESK_PHONE_RESULT_LIMIT:
        warnings.append("desk_phone_result_limit")
    if esp["budget"] == 0 and esp["shared"] > 0:
        warnings.append("esp_budget_exhausted")
    connection.send_result(msg["id"], {
        "entry_id": entry.entry_id,
        "sources": [_source_dict(runtime, source) for source in _sorted_sources(entry)],
        "ringtones": _ports(hass).ringtones(entry),
        "settings": _settings_dict(runtime),
        "shared_count": shared_count,
        "esp": esp,
        "warnings": warnings,
    })


@_command({vol.Required("source_id"): str})
async def websocket_sync_now(hass, connection, msg, entry, runtime):
    manager = getattr(runtime, "contact_sync", None)
    if manager is None:
        connection.send_error(msg["id"], "not_loaded", "Contact sync is not running")
        return
    if msg["source_id"] not in _address_books(entry):
        connection.send_error(msg["id"], "unknown_source", "Unknown address book")
        return
    try:
        status = await manager.async_sync_now(msg["source_id"])
    except KeyError:
        connection.send_error(msg["id"], "unknown_source", "Unknown address book")
        return
    connection.send_result(msg["id"], {"status": _status_dict(status)})


@_command({vol.Required("source_ids"): vol.All([str], vol.Length(max=MAX_BATCH))})
async def websocket_reorder_sources(hass, connection, msg, entry, runtime):
    sources = _address_books(entry)
    wanted = list(dict.fromkeys(msg["source_ids"]))
    if any(sid not in sources for sid in wanted):
        connection.send_error(msg["id"], "unknown_source", "Unknown address book")
        return
    order = wanted + [s.subentry_id for s in _sorted_sources(entry) if s.subentry_id not in wanted]
    # Each update starts the entry's update listener at once. The address-book
    # hook yields one tick and then only the last call, which sees the final
    # signature, reconciles and rebuilds: one reconcile, one rebuild.
    for position, source_id in enumerate(order):
        source = sources[source_id]
        if source.data.get("precedence") != position:
            hass.config_entries.async_update_subentry(entry, source, data={**source.data, "precedence": position})
    connection.send_result(msg["id"], {})


@_command({
    vol.Optional("home_region"): str,
    vol.Optional("esp_reserve"): int,
    vol.Optional("photo_folder"): str,
})
async def websocket_settings(hass, connection, msg, entry, runtime):
    if "home_region" in msg or "esp_reserve" in msg or "photo_folder" in msg:
        try:
            runtime.contacts.update_settings(
                home_region=msg.get("home_region"), esp_reserve=msg.get("esp_reserve"),
                photo_folder=msg.get("photo_folder"),
            )
        except ValueError as err:
            connection.send_error(msg["id"], "invalid_settings", str(err))
            return
    connection.send_result(msg["id"], {"settings": _settings_dict(runtime)})
