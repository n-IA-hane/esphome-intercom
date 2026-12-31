# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Turn the previous shared favorites into one list per account, once.

Until 2027.1 a favorite came from a flag on the contact or destination, plus
additions and exclusions on each account. Every account keeps exactly the list
it showed, in the same order. Nothing else reads the previous format.
"""

from __future__ import annotations

from collections.abc import Mapping

from ...pbx.contacts.book import ContactBook
from ...pbx.contacts.model import MANUAL_SOURCE
from ..contacts.quick import QuickLayout, destination_key, recipients, source_prefix, starts_starred, token
from .account_records import is_sip_account
from .quick_contacts import choices, default_order


def _strings(value):
    return [key for key in value if isinstance(key, str)] if isinstance(value, list) else []


def _number_replaces_line(contact):
    """A linked person kept one automatic favorite: the SIP line, or the preferred public number."""
    return any(n.preferred and not n.private for n in contact.numbers)


class _Previous:
    """The former default rule, shared by every account of one entry."""

    def __init__(self, entry, before):
        runtime = entry.runtime_data
        self.entry, self.lists = entry, before["lists"]
        self.books = {destination_key(key) for key in before["books"]}
        self.flagged = set(before["contacts"])
        self.book = book = runtime.directory.contact_book
        self.first = {}
        self.lines = {}
        for contact in runtime.contacts.contacts():
            if source_prefix(contact.source_id) + token(contact.id) not in self.flagged:
                continue
            shown = book.projected_contact(contact)
            public = [n for n in contact.numbers if not n.private]
            linked = contact.source_id == MANUAL_SOURCE and bool(contact.account_links)
            if linked and len(contact.account_links) == 1 and public:
                self.lines[contact.source_id, contact.id] = (
                    destination_key(contact.account_links[0].subentry_id), not _number_replaces_line(contact))
            if linked and any(not n.private for n in shown.numbers) and not _number_replaces_line(shown):
                continue
            if first := next(recipients(contact, ContactBook._published(shown)), None):
                self.first[contact.source_id, contact.id] = first["key"]

    def layout(self, viewer):
        catalog = {row["key"]: row for row in choices(self.entry, viewer, include_all=True)}
        listed = {(c.source_id, c.id) for c, _ in self.book.listed_contacts(viewer)}
        lines = dict(line for owner, line in self.lines.items() if owner in listed)
        destinations = [k for k in catalog if starts_starred(k)]
        automatic = {k for k in destinations if lines.get(k, k not in self.books)}
        contacts = {key for owner, key in self.first.items() if owner in listed and key in catalog}
        saved = self.lists.get(viewer)
        if isinstance(saved, list):
            order = _strings(saved)
            added, ordered = set(order), True
            excluded = (automatic | contacts | set(destinations)).difference(order)
        else:
            saved = saved if isinstance(saved, Mapping) else {}
            order, ordered = _strings(saved.get("order")), bool(saved.get("ordered"))
            added = set(_strings(saved.get("added"))).intersection(order)
            excluded = set(_strings(saved.get("excluded"))).difference(order)
        inherited = [row["key"] for row in sorted((catalog[k] for k in automatic | contacts), key=default_order)
                     if row["key"] not in excluded]
        starred = added.union(inherited)
        shown = ([k for k in order if k in starred] + inherited) if ordered else inherited + order
        shown = [k for k in dict.fromkeys(shown) if k in catalog]
        # A hidden destination that was no favorite stays out when it becomes visible.
        quiet = {k for k in self.books.union(lines) if not lines.get(k, k not in self.books)}
        removed = {k for k in excluded if starts_starred(k)}.union(quiet - added - set(shown))
        # Contacts this account cannot see yet keep their star for when they are shown.
        hidden = [key for owner, key in self.first.items() if owner not in listed and key not in excluded]
        layout = QuickLayout(tuple(dict.fromkeys([k for k in shown if not starts_starred(k)] + [
            k for k in order if k in added and k not in catalog and not starts_starred(k)] + hidden)),
            frozenset(removed))
        defaults = [row["key"] for row in sorted((catalog[k] for k in destinations), key=default_order)]
        if not ordered and [k for k in layout.resolve(defaults) if k in catalog] == shown:
            return layout
        # Keep the former slot of anything that is only hidden for now.
        for index, key in enumerate(order):
            if key not in catalog and (key in added or starts_starred(key)) and key not in removed:
                shown.insert(index, key)
        shown = tuple(dict.fromkeys([*shown, *hidden]))
        return QuickLayout(shown, frozenset(removed.difference(shown)), True)


def upgrade_favorites(entry):
    """Convert every account, disabled ones included, once the live directory exists."""
    store = entry.runtime_data.contacts
    previous = _Previous(entry, store.favorites_before)
    store.finish_favorites({account.subentry_id: previous.layout(account.subentry_id)
                            for account in entry.subentries.values() if is_sip_account(account)})
