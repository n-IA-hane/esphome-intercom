# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Build the contact book from the store and subentries, then wire it to the directory."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from functools import lru_cache
import logging
from typing import Any

from homeassistant.core import HomeAssistant, callback

from ...pbx.contacts.book import MANUAL_POLICY, ContactBook, SourcePolicy
from ...pbx.contacts.model import MANUAL_SOURCE, Contact
from ...pbx.contacts.numbers import normalize_number

_LOGGER = logging.getLogger(__name__)

ADDRESS_BOOK_SUBENTRY = "address_book"
SHARE_MODES = ("caller_id_only", "all", "categories")


def precedence_of(data: Any) -> int:
    """A source's precedence from its subentry data; anything invalid is 0."""
    value = data.get("precedence", 0)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value


def _categories(value: Any) -> frozenset[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return frozenset()
    return frozenset(str(item).strip() for item in value if str(item).strip())


def source_policies(entry) -> dict[str, SourcePolicy]:
    """The manual policy plus one policy per enabled address-book source."""
    policies: dict[str, SourcePolicy] = {MANUAL_SOURCE: MANUAL_POLICY}
    for subentry in entry.subentries.values():
        if subentry.subentry_type != ADDRESS_BOOK_SUBENTRY:
            continue
        data = subentry.data
        if not data.get("enabled", True):
            continue
        mode = data.get("share_mode", "caller_id_only")
        policies[subentry.subentry_id] = SourcePolicy(
            source_id=subentry.subentry_id,
            precedence=precedence_of(data),
            share_mode=mode if mode in SHARE_MODES else "caller_id_only",
            share_categories=_categories(data.get("share_categories", ())),
        )
    return policies


@lru_cache(maxsize=65536)
def _e164(raw: str, region: str) -> str:
    return normalize_number(raw, region)


def account_owns_name(entry, contact):
    """Only an explicit link can reserve this label for its own SIP login."""
    if not contact or not contact.name or not entry:
        return False
    for link in contact.account_links:
        account = entry.subentries.get(link.subentry_id)
        if (link.entry_id == entry.entry_id and account and account.subentry_type == "phone"
                and account.data.get("kind") == "sip_account"
                and str(account.data.get("username") or "").strip().casefold() == contact.name.strip().casefold()):
            return True
    return False


def in_region(contact: Contact, region: str) -> Contact:
    """Re-derive every e164 so a region change needs no re-sync."""
    return replace(
        contact,
        numbers=tuple(replace(n, e164=_e164(n.raw, region)) for n in contact.numbers),
    )


def build_book(entry, store) -> ContactBook:
    region = store.settings().home_region
    contacts = (in_region(with_contact_photo(store, contact), region) for contact in store.contacts())
    return ContactBook(contacts, source_policies(entry), region, revision=getattr(store, 'revision', ''),
                       manual_share_mode=getattr(store, "manual_share_mode", "all"))


def with_contact_photo(store, contact: Contact) -> Contact:
    """Keep uploaded and embedded photos authoritative over local defaults."""
    if not contact.photo and (pid := store.fallback_photo(contact.source_id, contact.id)):
        return replace(contact, photo=pid)
    return contact


def is_ranked_row(row) -> bool:
    """True for a store manual contact row: it is ranked and budgeted for ESPs.

    Every other directory row (accounts, groups, services, SIP device and
    Automation contacts) is internal and is never trimmed.
    """
    return (getattr(row, "metadata", None) or {}).get("contact_source") == MANUAL_SOURCE


def ldap_internal_count(runtime) -> int:
    """Directory rows no ESP budget can trim: every enabled, shared, non-ranked row.

    This is the phone-agnostic view of the count the LDAP server uses when it
    trims for a managed ESP (``is_ranked_row`` decides what is trimmable). It
    does not subtract an ESP's own row, because the firmware skips that row
    per phone, so the figure is the conservative one: a given ESP may hold one
    slot more. Rows the LDAP encoder rejects are counted too.
    """
    directory = getattr(runtime, "directory", None)
    if directory is None:
        return 0
    return sum(
        1
        for row in directory.snapshot()
        if row.enabled
        and (row.metadata or {}).get("directory_shared", True)
        and row.metadata.get("quick_dial", True)
        and not is_ranked_row(row)
    )


def current_book(entry) -> ContactBook | None:
    """The book installed in the entry's directory, or None before setup built one."""
    directory = getattr(getattr(entry, "runtime_data", None), "directory", None)
    return getattr(directory, "contact_book", None)


def export_contacts(entry, store) -> list[dict[str, Any]]:
    """Every stored contact, manual and synced, for the admin export. No credentials."""
    book = current_book(entry) or build_book(entry, store)
    titles = {
        s.subentry_id: s.title
        for s in entry.subentries.values()
        if s.subentry_type == ADDRESS_BOOK_SUBENTRY
    }
    rows = []
    for contact in store.contacts():
        item = contact.public_copy().to_dict()
        item["shared"] = contact.enabled and book.is_shared(contact)
        item["source_title"] = (
            "manual" if contact.source_id == MANUAL_SOURCE else titles.get(contact.source_id, "")
        )
        rows.append(item)
    return rows


@callback
def async_rebuild_contacts(hass: HomeAssistant, entry, runtime) -> None:
    """Rebuild the book from the store and subentries, then request one delivery."""
    directory = runtime.directory
    if directory is None or directory.closed:
        return
    directory.set_contact_book(build_book(entry, runtime.contacts))
    # The entry's coordinator is created before this is attached. It
    # coalesces overlapping requests into one recompute.
    coordinator = runtime.phonebook
    if coordinator is not None:
        hass.async_create_task(coordinator.async_refresh(deliver=True))


@callback
def async_attach_contacts(hass: HomeAssistant, entry, runtime) -> Callable[[], None]:
    """Install the book now and rebuild it, with one refresh, on every store change."""
    from ...pbx.plan.phone_directory import PhoneDirectory

    store = runtime.contacts
    if runtime.directory is None:
        runtime.directory = PhoneDirectory()
    runtime.directory.set_contact_book(build_book(entry, store))

    @callback
    def changed() -> None:
        async_rebuild_contacts(hass, entry, runtime)

    unsubscribe = store.subscribe(changed)
    entry.async_on_unload(unsubscribe)
    return unsubscribe
