"""Ordered references owned by a SIP account, isolated from the public roster."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from hashlib import sha256
import secrets

from ...pbx.contacts.model import MANUAL_SOURCE
from ...pbx.contacts.book import ldap_contact_uid
from ...pbx.contacts.portable import portable_sip_uris
from .projection import publishable_target, remote_dial_target, remote_numbers
from ...pbx.contacts.numbers import dialable


def token(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


def destination_key(subentry_id):
    return "d" + token(subentry_id)


def source_prefix(source):
    return "c" + token(source) + "."


def card_key(contact):
    return source_prefix(contact.source_id) + token(contact.id)


def number_key(contact, number):
    # Manual numbers already own IDs. CardDAV has no durable per-number ID.
    # Only a chosen reference is persisted, never an ID on every imported TEL.
    identity = number.number_id if contact.source_id == MANUAL_SOURCE else ""
    return card_key(contact) + "." + token(identity or dialable(number.raw))


def recipients(owner, contact):
    manual = contact.source_id == MANUAL_SOURCE
    target = remote_dial_target(contact) if manual else publishable_target(contact)
    if not target:
        return
    number, uri = target
    uri = next(portable_sip_uris(contact.sip_uris[:1] if manual else [uri]), "")
    identity = contact.id if manual else ldap_contact_uid(contact)
    base = dict(id=identity, name=contact.display_name(), kind="contact")
    if uri or (manual and not number and contact.extension):
        yield dict(base, key=card_key(owner), label=contact.extension or uri,
                   sip_uri=uri, extension=contact.extension if manual else "", number="")
    by_number = {dialable(n.raw): n for n in reversed(owner.numbers) if not n.private}
    for value in remote_numbers(contact):
        yield dict(base, key=number_key(owner, by_number[value]), label=value,
                   sip_uri="", extension="", number=value)


class QuickLists:
    """Missing means automatic. An empty tuple is a deliberately empty layout."""

    def __init__(self, data=None):
        self.generation = secrets.token_hex(12)
        self._lists = {}
        self._revision = {}
        self._index = defaultdict(set)
        if isinstance(data, Mapping):
            for viewer, keys in data.items():
                if isinstance(keys, list) and all(isinstance(k, str) for k in keys):
                    self.set(viewer, tuple(dict.fromkeys(keys)))

    def snapshot(self):
        return {viewer: list(keys) for viewer, keys in self._lists.items()}

    def revision(self, viewer):
        return self._revision.get(viewer, "")

    def get(self, viewer):
        return self._lists.get(viewer)

    def viewers(self, key, automatic, allowed):
        """Use the reverse index for a row, without building each account's layout."""
        users = self._index.get(key, set()) & allowed
        if automatic:
            users.update(allowed - self._lists.keys())
        return sorted(users)

    def set(self, viewer, keys):
        previous = self.get(viewer)
        if previous == keys:
            return False
        for key in previous or ():
            users = self._index[key]
            users.discard(viewer)
            if not users:
                del self._index[key]
        if keys is None:
            del self._lists[viewer]
        else:
            self._lists[viewer] = keys
            for key in keys:
                self._index[key].add(viewer)
        self.generation = self._revision[viewer] = secrets.token_hex(12)
        return True

    def prune(self, keep, accounts=None):
        changed = False
        for viewer, keys in tuple(self._lists.items()):
            if accounts is not None and viewer not in accounts:
                self.set(viewer, None)
                self._revision.pop(viewer, None)
                changed = True
            else:
                changed |= self.set(viewer, tuple(key for key in keys if keep(key)))
        return changed

    def manual_changed(self, previous, current):
        if not self._lists:
            return
        removed = set()
        for identity, old in previous.items():
            new = current.get(identity)
            if new is old:
                continue
            before = {number_key(old, n) for n in old.numbers}
            after = {number_key(new, n) for n in new.numbers} if new else set()
            removed.update(before - after)
            if not new or old.sip_uris[:1] != new.sip_uris[:1] or old.extension != new.extension:
                removed.add(card_key(old))
        if removed:
            self.prune(lambda key: key not in removed)
