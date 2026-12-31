"""Ordered references owned by a SIP account, isolated from the public roster."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
import secrets
from time import monotonic

from ...pbx.contacts.model import MANUAL_SOURCE, dialable
from ...pbx.contacts.book import ldap_contact_uid
from ...pbx.contacts.portable import portable_sip_uris
from .projection import publishable_target, remote_dial_target, remote_numbers


def token(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


def destination_key(subentry_id):
    return "d" + token(subentry_id)


def source_prefix(source):
    return "c" + token(source) + "."


def card_key(contact):
    return source_prefix(contact.source_id) + token(contact.id)


def number_key(contact, number):
    if contact.source_id == MANUAL_SOURCE:
        suffix = token(number.number_id or dialable(number.raw))
    else:
        suffix = number.selected_ref or (token("pid", number.pids[0]) if number.pids else token(dialable(number.raw)))
    return card_key(contact) + "." + suffix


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


def starts_starred(key):
    """Every VoIP Stack destination starts as a favorite. A contact only has the stars it was given."""
    return key.startswith("d")


def starred_card(key):
    """The contact behind a star on one of its numbers or on its SIP address."""
    return key.rsplit(".", 1)[0] if key.count(".") == 2 else key


@dataclass(frozen=True, slots=True)
class QuickLayout:
    """One account's favorites: the stars it was given and the destinations it removed."""

    order: tuple[str, ...] = ()
    excluded: frozenset[str] = frozenset()
    # An arranged list keeps its sequence. New destinations go last.
    ordered: bool = False

    @property
    def references(self):
        return self.excluded.union(self.order)

    def filter(self, keep):
        return QuickLayout(tuple(k for k in self.order if keep(k)),
                           frozenset(k for k in self.excluded if keep(k)), self.ordered)

    def resolve(self, destinations):
        inherited = [k for k in destinations if k not in self.excluded]
        return dict.fromkeys((*self.order, *inherited) if self.ordered else (*inherited, *self.order))

    def add(self, keys):
        """Star new keys at the end. A destination in its default place needs no entry."""
        listed = [k for k in keys if k not in self.order and (self.ordered or not starts_starred(k))]
        return QuickLayout((*self.order, *listed), self.excluded.difference(keys), self.ordered)

    def remove(self, keys):
        return QuickLayout(tuple(k for k in self.order if k not in keys),
                           self.excluded.union(k for k in keys if starts_starred(k)), self.ordered)


class QuickLists:
    """Account favorites indexed by stable destination and phone number references."""

    def __init__(self, data=None, pids=None):
        self.generation = secrets.token_hex(12)
        self._lists = {}
        self._undo = {}
        self._revision = {}
        self._index = defaultdict(set)
        self._pids = {}
        if isinstance(data, Mapping):
            for viewer, row in data.items():
                if isinstance(row, list):
                    row = {"order": row, "ordered": True}
                if not isinstance(row, Mapping):
                    continue
                order, excluded = (row.get(k, []) for k in ("order", "excluded"))
                if all(isinstance(keys, list) and all(isinstance(k, str) for k in keys) for keys in (order, excluded)):
                    self.set(viewer, QuickLayout(tuple(dict.fromkeys(order)),
                                                 frozenset(filter(starts_starred, excluded)).difference(order),
                                                 bool(row.get("ordered"))))
        if isinstance(pids, Mapping):
            for key, aliases in pids.items():
                if key in self._index and isinstance(aliases, list) and all(isinstance(p, str) for p in aliases):
                    card, _, suffix = key.rpartition(".")
                    self._pids.setdefault(card, {})[suffix] = tuple(aliases)

    def snapshot(self):
        return {viewer: {"order": list(row.order), "excluded": sorted(row.excluded), "ordered": row.ordered}
                for viewer, row in self._lists.items()}

    def selected_pids(self):
        return {f"{card}.{suffix}": list(aliases) for card, choices in self._pids.items()
                for suffix, aliases in choices.items()}

    def remember_numbers(self, contact):
        """Before replacing a card, retain its native aliases only for selected TELs."""
        if not self._index:
            return
        for number in contact.numbers:
            if number.pids and (key := number_key(contact, number)) in self._index:
                card, _, suffix = key.rpartition(".")
                known = self._pids.setdefault(card, {})
                known[suffix] = tuple(sorted(set(known.get(suffix, ())).union(number.pids)))

    def synced_numbers(self, contact):
        """Match global TEL identities one to one within this exact card and source."""
        native = any(n.pids for n in contact.numbers)
        if not native and not self._pids:
            return contact
        card = card_key(contact)
        known = self._pids.get(card, {})
        if not native and not known:
            return contact
        aliases = defaultdict(set)
        for suffix, pids in known.items():
            for pid in pids:
                aliases[pid].add(suffix)
        matches = [{s for pid in n.pids for s in aliases.get(pid, ())} for n in contact.numbers]
        uses = Counter(s for candidates in matches for s in candidates)
        repeated = Counter(pid for n in contact.numbers for pid in n.pids)
        literals = Counter(token(dialable(n.raw)) for n in contact.numbers)
        numbers = []
        for number, candidates in zip(contact.numbers, matches, strict=True):
            literal = token(dialable(number.raw))
            chosen = ""
            if (any(repeated[pid] > 1 for pid in number.pids) or len(candidates) > 1
                    or any(uses[s] > 1 for s in candidates)):
                # No position, label or ordering heuristic can disambiguate these TELs.
                number = replace(number, pids=())
                chosen = token("unbound", literal) if literal in known else ""
            elif candidates:
                chosen, = candidates
                if chosen == token("pid", number.pids[0]):
                    chosen = ""
            elif literal in known:
                # A different property has reused the number previously selected.
                chosen = "" if number.pids else token("unbound", literal)
            elif number.pids and literals[literal] == 1 and f"{card}.{literal}" in self._index:
                # A pre-PID reference can be upgraded only on the same dial string.
                chosen = literal
            numbers.append(replace(number, selected_ref=chosen) if number.selected_ref != chosen else number)
        return replace(contact, numbers=tuple(numbers))

    def revision(self, viewer):
        return self._revision.get(viewer, "")

    def layout(self, viewer):
        return self._lists.get(viewer)

    def viewers(self, key, allowed):
        """The accounts that have this star, from the reverse index and without building any list."""
        known = self._index.get(key, ())
        if starts_starred(key):
            return sorted(allowed.difference(v for v in known if key in self._lists[v].excluded))
        return sorted(allowed.intersection(known))

    def cards(self, viewer=None):
        """Contacts starred by one account, or by any account."""
        if viewer is None:
            keys = self._index
        else:
            layout = self.layout(viewer)
            keys = layout.order if layout else ()
        return {starred_card(k) for k in keys if not starts_starred(k)}

    def remember_change(self, viewer, client, revision, previous):
        # Only the previous order is retained, never published or serialized.
        self._undo[viewer] = (client, revision, monotonic() + 30, previous)

    def previous_order(self, viewer, client, revision):
        saved = self._undo.get(viewer)
        if not saved or saved[:2] != (client, revision) or monotonic() > saved[2]:
            raise ValueError("phonebook_changed")
        return saved[3]

    def set(self, viewer, layout):
        previous = self.layout(viewer)
        if layout == QuickLayout():
            layout = None
        if previous == layout:
            return False
        self._undo.pop(viewer, None)
        old = previous.references if previous else set()
        new = layout.references if layout else set()
        if layout is None:
            del self._lists[viewer]
        else:
            self._lists[viewer] = layout
        for key in new - old:
            self._index[key].add(viewer)
        for key in old - new:
            users = self._index[key]
            users.discard(viewer)
            if not users:
                del self._index[key]
                card, _, suffix = key.rpartition(".")
                if card in self._pids:
                    self._pids[card].pop(suffix, None)
                    if not self._pids[card]:
                        del self._pids[card]
        self.generation = self._revision[viewer] = secrets.token_hex(12)
        return True

    def prune(self, keep, accounts=None):
        changed = False
        for viewer, layout in tuple(self._lists.items()):
            if accounts is not None and viewer not in accounts:
                self.set(viewer, None)
                self._revision.pop(viewer, None)
                changed = True
            else:
                changed |= self.set(viewer, layout.filter(keep))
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
            if not new or not (new.extension or new.sip_uris):
                removed.add(card_key(old))
        if removed:
            self.prune(lambda key: key not in removed)
