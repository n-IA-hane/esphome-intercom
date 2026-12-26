"""Ordered references owned by a SIP account, isolated from the public roster."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from hashlib import sha256
import secrets
from time import monotonic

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


@dataclass(frozen=True, slots=True)
class QuickLayout:
    """Only explicit additions and exclusions change membership. Order is independent."""

    order: tuple[str, ...] = ()
    added: frozenset[str] = frozenset()
    excluded: frozenset[str] = frozenset()
    ordered: bool = False

    @property
    def references(self):
        return self.excluded.union(self.order)

    def filter(self, keep):
        order = tuple(k for k in self.order if keep(k))
        return QuickLayout(order, self.added.intersection(order),
                           frozenset(k for k in self.excluded if keep(k)), self.ordered)

    def resolve(self, defaults):
        inherited = [k for k in defaults if k not in self.excluded]
        if not self.ordered:
            return dict.fromkeys((*inherited, *self.order))
        selected = self.added.union(inherited)
        return dict.fromkeys([k for k in self.order if k in selected] + inherited)


class QuickLists:
    """Account exceptions indexed by stable destination and phone number references."""

    def __init__(self, data=None, pids=None):
        self.generation = secrets.token_hex(12)
        self._lists = {}
        self.legacy = set()
        self._undo = {}
        self._revision = {}
        self._index = defaultdict(set)
        self._pids = {}
        if isinstance(data, Mapping):
            for viewer, row in data.items():
                if isinstance(row, list) and all(isinstance(k, str) for k in row):
                    self.set(viewer, tuple(dict.fromkeys(row)))
                elif isinstance(row, Mapping):
                    fields = [row.get(k, []) for k in ("order", "added", "excluded")]
                    if not all(isinstance(keys, list) and all(isinstance(k, str) for k in keys) for keys in fields):
                        continue
                    order, added, excluded = fields
                    self.set(viewer, QuickLayout(tuple(dict.fromkeys(order)), frozenset(added).intersection(order),
                                                 frozenset(excluded).difference(order), bool(row.get("ordered"))))
        if isinstance(pids, Mapping):
            for key, aliases in pids.items():
                if key in self._index and isinstance(aliases, list) and all(isinstance(p, str) for p in aliases):
                    card, _, suffix = key.rpartition(".")
                    self._pids.setdefault(card, {})[suffix] = tuple(aliases)

    def snapshot(self):
        return {viewer: list(row.order) if viewer in self.legacy else {
            "order": list(row.order), "added": sorted(row.added),
            "excluded": sorted(row.excluded), "ordered": row.ordered,
        } for viewer, row in self._lists.items()}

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

    def get(self, viewer):
        layout = self.layout(viewer)
        return layout.order if layout else None

    def viewers(self, key, automatic, allowed):
        """Use the reverse index for a row, without building each account's layout."""
        if automatic:
            return sorted(allowed.difference(v for v in self._index.get(key, ()) if key in self._lists[v].excluded))
        return sorted(allowed.intersection(self.personal_viewers(key)))

    def personal_viewers(self, key):
        return tuple(v for v in self._index.get(key, ()) if key in self._lists[v].added)

    def referencing(self, key):
        return tuple(self._index.get(key, ()))

    def remember_change(self, viewer, client, revision, previous):
        # Only the previous order is retained, never published or serialized.
        self._undo[viewer] = (client, revision, monotonic() + 30, previous)

    def previous_order(self, viewer, client, revision):
        saved = self._undo.get(viewer)
        if not saved or saved[:2] != (client, revision) or monotonic() > saved[2]:
            raise ValueError("phonebook_changed")
        return saved[3]

    def set(self, viewer, keys):
        previous = self.layout(viewer)
        legacy = isinstance(keys, tuple)
        layout = QuickLayout(keys, frozenset(keys), ordered=True) if legacy else keys
        if previous == layout and legacy == (viewer in self.legacy):
            return False
        self._undo.pop(viewer, None)
        self.legacy.discard(viewer)
        if legacy:
            self.legacy.add(viewer)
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
                filtered = layout.filter(keep)
                changed |= self.set(viewer, filtered.order if viewer in self.legacy else filtered)
        return changed

    def _move_inherited(self, previous, current):
        """Keep the former shared slot or exclusion. Personal stars stay on their chosen number."""
        if (not current.use_linked_quick_dial() or len(current.account_links) != 1
                or not previous.quick_dial or previous.account_links != current.account_links):
            return
        old = next((n for n in previous.numbers if n.preferred and not n.private), None)
        if old is None:
            return
        source = number_key(previous, old)
        destination = destination_key(current.account_links[0].subentry_id)
        for viewer in self.referencing(source):
            if (viewer == current.account_links[0].subentry_id
                    or any(card.visible_to and viewer not in card.visible_to for card in (previous, current))):
                continue
            row = self.layout(viewer)
            if viewer in self.legacy or source in row.added or destination in row.references:
                continue
            if source in row.excluded:
                self.set(viewer, replace(row, excluded=row.excluded | {destination}))
            elif row.ordered:
                self.set(viewer, replace(row, order=tuple(destination if k == source else k for k in row.order)))

    def manual_changed(self, previous, current):
        if not self._lists:
            return
        removed = set()
        for identity, old in previous.items():
            new = current.get(identity)
            if new is old:
                continue
            if new:
                self._move_inherited(old, new)
            before = {number_key(old, n) for n in old.numbers}
            after = {number_key(new, n) for n in new.numbers} if new else set()
            removed.update(before - after)
            if not new or old.sip_uris[:1] != new.sip_uris[:1] or old.extension != new.extension:
                removed.add(card_key(old))
        if removed:
            self.prune(lambda key: key not in removed)
