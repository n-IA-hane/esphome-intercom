# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""In-memory contact read model: priority, sharing, caller lookup, budgets."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections.abc import Iterable, Mapping
from copy import copy
from dataclasses import dataclass, replace

from ..account.identity import normalize_roster_key
from .model import MANUAL_SOURCE, Contact, ShareMode
from .numbers import caller_keys, dialable

ESP_MAX_CONTACTS = 64
DEFAULT_ESP_RESERVE = 8


@dataclass(frozen=True, slots=True)
class SourcePolicy:
    source_id: str
    precedence: int
    share_mode: ShareMode
    share_categories: frozenset[str] = frozenset()


MANUAL_POLICY = SourcePolicy(MANUAL_SOURCE, -1, "all")


def esp_contact_budget(internal_count: int, reserve: int) -> int:
    return max(0, ESP_MAX_CONTACTS - internal_count - reserve)


def ldap_contact_uid(contact: Contact) -> str:
    digest = hashlib.sha256(f"{contact.source_id}\0{contact.id}".encode()).hexdigest()
    return "c" + digest[:20]


def linked_contact_id(contact: Contact) -> str:
    """Keep local account links when a directory-only card is published as imported."""
    if contact.source_id == MANUAL_SOURCE or (contact.source_id == "imported" and contact.directory_only):
        return contact.id
    return ""


_NOT_DIGITS = re.compile(r"[^0-9]+")


def _digits(text: str) -> str:
    if text.isascii():
        return _NOT_DIGITS.sub("", text)
    out: list[str] = []
    for ch in text:
        value = unicodedata.decimal(ch, None)
        if value is not None:
            out.append(str(value))
    return "".join(out)


class ContactBook:
    def __init__(
        self,
        contacts: Iterable[Contact],
        policies: Mapping[str, SourcePolicy],
        region: str,
        *, revision: str = "", manual_share_mode: ShareMode = "all",
    ) -> None:
        self.revision = revision
        self._region = region
        self.generation = 0
        effective: dict[str, SourcePolicy] = {
            p.source_id: p for p in policies.values() if p.source_id != MANUAL_SOURCE
        }
        effective[MANUAL_SOURCE] = replace(MANUAL_POLICY, share_mode=manual_share_mode)
        self._policies = effective
        self._folded_categories = {
            sid: frozenset(c.casefold() for c in p.share_categories)
            for sid, p in effective.items()
        }
        # Tier order: manual first, then sources by (precedence, source_id).
        order = sorted(
            effective.values(),
            key=lambda p: (p.source_id != MANUAL_SOURCE, p.precedence, p.source_id),
        )
        self._tier_of = {p.source_id: i for i, p in enumerate(order)}

        kept = [c for c in contacts if c.enabled and c.source_id in effective]
        kept.sort(
            key=lambda c: (
                self._tier_of[c.source_id],
                c.display_name().casefold(),
                c.id,
            )
        )
        self._all: tuple[Contact, ...] = tuple(kept)
        self._linked = {c.id: c for c in kept if c.source_id == MANUAL_SOURCE and c.account_links}
        self._projected: dict[str, Contact] = {}
        self._publish()

        # e164 -> tier -> distinct contacts
        index: dict[str, dict[int, dict[tuple[str, str], Contact]]] = {}
        for c in kept:
            tier = self._tier_of[c.source_id]
            for number in c.numbers:
                if number.e164:
                    index.setdefault(number.e164, {}).setdefault(tier, {})[
                        (c.source_id, c.id)
                    ] = c
        self._index = index

    def with_lines(self, lines: Iterable[tuple[str, str, str]]) -> ContactBook:
        """Publish a linked SIP address once, even if a vCard repeats it as TEL.

        All linked lines reserve their own aliases. Each viewer still needs
        permission to see the line. Never alter the original number, favorite
        key, forwarding reference or an in-flight reader's snapshot.
        """
        if not self._linked:
            return self
        aliases: dict[str, dict[str, set[str]]] = {}
        for identity, username, extension in lines:
            if identity in self._linked and username:
                targets = aliases.setdefault(identity, {})
                for address in (username, extension):
                    if address:
                        targets.setdefault(address, set()).add(username)
        projected = {}
        for identity, targets in aliases.items():
            owner = self._linked[identity]
            numbers = tuple(n for n in owner.numbers if n.private or dialable(n.raw) not in targets)
            if len(numbers) == len(owner.numbers):
                continue
            selected = {dialable(n.raw) for n in owner.numbers if n.preferred and not n.private}
            projected[identity] = replace(owner, numbers=numbers,
                                          quick_dial=owner.quick_dial and selected.isdisjoint(targets))
        if projected == self._projected:
            return self
        result = copy(self)
        result._projected = projected
        result._publish()
        return result

    def projected_contact(self, contact: Contact) -> Contact:
        if contact.source_id == MANUAL_SOURCE:
            return self._projected.get(contact.id, contact)
        return contact

    def linked_listing(self, identity: str) -> Contact | None:
        """Only manual routing rows whose listed numbers differ from their stored fields."""
        contact = self._projected.get(identity)
        return self._published(contact) if contact is not None else None

    def _publish(self) -> None:
        # Project each published row once, retaining source order across audiences.
        # No public route means no public contact, even for an account-only
        # card. Only group independently visible lines, within its audience.
        manual_share_mode = self._policies[MANUAL_SOURCE].share_mode
        self._line_audiences = {
            c.id: c.visible_to for c in self._linked.values()
            if not self.projected_contact(c).has_directory_target()
            and (c.share_override == "share" or
                 (c.share_override == "inherit" and not c.visible_to and manual_share_mode == "all"))
        }
        self._line_groups = {identity for identity in self._line_audiences
                             if len(self._linked[identity].account_links) > 1}
        self._published_by_id = {}
        for original in self._all:
            projected = self.projected_contact(original)
            scoped = original.visible_to and original.share_override == "share" and projected.has_directory_target()
            if scoped or self.is_shared(original):
                public = self._published(projected)
                self._published_by_id[public.source_id, original.id] = (original, public)
        # A SIP shortcut inherits the card's audience only where the account itself
        # is listed. Never guess which account to call on a multi-account card.
        self.linked_favorites = {
            c.account_links[0].subentry_id: c for c, _ in self._published_by_id.values()
            if c.quick_dial and len(c.account_links) == 1 and c.source_id == MANUAL_SOURCE
            and any(not n.private for n in c.numbers)
        }
        self._shared = tuple(p for c, p in self._published_by_id.values() if not c.visible_to)
        self._personal = tuple((c.visible_to, p) for c, p in self._published_by_id.values() if c.visible_to)
        self._alphabetical = tuple(sorted(self._shared, key=lambda c: (c.display_name().casefold(), c.id)))
        self._rank = {(c.source_id, c.id): i for i, c in enumerate(self._shared)}
        self._shared_keys = frozenset((c.source_id, c.id) for c, _ in self._published_by_id.values() if not c.visible_to)
        self._names: dict[str, list[tuple[Contact, Contact]]] | None = None
        self._rank_by_id: dict[str, int] = {}
        for i, c in enumerate(self._shared):
            self._rank_by_id.setdefault(c.id, i)

    def all(self) -> tuple[Contact, ...]:
        return self._all

    def directory_contacts(self) -> Iterable[tuple[Contact, tuple[str, ...]]]:
        """Yield the directory's public fields with separate private account restrictions."""
        for original, public in self._published_by_id.values():
            yield public, original.visible_to

    def listed_contacts(
        self, viewer: str, selected: Iterable[tuple[str, str]] | None = None,
    ) -> Iterable[tuple[Contact, Contact]]:
        """Join authorized directory fields to their owner without exposing private data."""
        pairs = (self._published_by_id.values() if selected is None else
                 (self._published_by_id[k] for k in selected if k in self._published_by_id))
        for original, public in pairs:
            if not original.visible_to or viewer in original.visible_to:
                yield original, public

    def personal(self, viewer: str) -> tuple[Contact, ...]:
        """Additional publishable rows for one account, in source priority order."""
        return tuple(public for allowed, public in self._personal if viewer in allowed) if viewer else ()

    def group_lines(self, contact_id: str, viewer: str) -> bool:
        """Allow grouping without exposing the underlying contact or its key."""
        audience = self._line_audiences.get(contact_id)
        return contact_id in self._line_groups and (not audience or viewer in audience)

    def line_contacts(self, viewer: str, visible: Iterable[str]) -> Iterable[Contact]:
        """A contact whose only public TEL is an extension keeps its authorized name."""
        if not self._projected or not self._line_audiences:
            return
        for identity in dict.fromkeys(visible):
            audience = self._line_audiences.get(identity)
            if identity in self._projected and audience is not None and (not audience or viewer in audience):
                yield self._published(self._projected[identity])

    def linked_row_id(self, contact_id: str, viewer: str) -> str:
        """Resolve an account's local link to the row already published to this viewer."""
        for _, card in self.listed_contacts(viewer, ((MANUAL_SOURCE, contact_id), ("imported", contact_id))):
            if linked_contact_id(card):
                return card.id if card.source_id == MANUAL_SOURCE else ldap_contact_uid(card)
        return ""

    def has_line_groups(self) -> bool:
        return bool(self._line_groups)

    def has_personal_contacts(self) -> bool:
        return bool(self._personal)

    def is_shared(self, contact: Contact) -> bool:
        contact = self.projected_contact(contact)
        if contact.visible_to:
            return False
        if not contact.has_directory_target() and (
            contact.email or contact.account_links or any(n.private for n in contact.numbers)
        ):
            return False
        if contact.share_override == "share":
            return True
        if contact.share_override == "hide":
            return False
        policy = self._policies.get(contact.source_id)
        if policy is None:
            return False
        if policy.share_mode == "all":
            return True
        if policy.share_mode == "categories":
            folded = self._folded_categories[contact.source_id]
            return any(c.casefold() in folded for c in contact.categories)
        return False

    @staticmethod
    def _published(contact: Contact) -> Contact:
        public = contact.public_copy()
        if contact.use_linked_quick_dial():
            public = replace(public, quick_dial=False)
        if contact.source_id == MANUAL_SOURCE and contact.directory_only:
            return replace(public, source_id="imported")
        return public

    def shared(self) -> tuple[Contact, ...]:
        return self._shared

    def alphabetical(self) -> tuple[Contact, ...]:
        """Only published numbers, in one stable order across all sources."""
        return self._alphabetical

    def named(self, name: str, viewer: str = "") -> tuple[Contact, ...]:
        """Visible contacts with this name that come first.

        ``mobile+Alex`` must mean the person that ``Alex`` alone calls: a linked or saved
        contact first, then an imported or synced one by source priority.
        """
        if self._names is None:
            self._names = {}
            for original, public in self._published_by_id.values():
                self._names.setdefault(normalize_roster_key(public.display_name()), []).append((original, public))
        visible = [((not (original.account_links or original.has_route()), self._tier_of[original.source_id]), public)
                   for original, public in self._names.get(normalize_roster_key(name), ())
                   if not original.visible_to or viewer in original.visible_to]
        best = min((rank for rank, _ in visible), default=None)
        return tuple(public for rank, public in visible if rank == best)

    def share_rank(self, contact_id: str) -> int | None:
        return self._rank_by_id.get(contact_id)

    def caller_name(self, caller: str) -> str:
        contact = self.caller_contact(caller)
        return contact.display_name() if contact else ""

    def _number_key(self, number: str) -> str:
        """Choose the number before applying source priority or viewer permissions.

        A national match, even a hidden or ambiguous one, rules out guessing a
        different country from the same digits. Explicit country codes stand alone.
        """
        return next((key for key in caller_keys(number, self._region) if key in self._index), "")

    def _number_owners(self, key: str) -> tuple[Contact, ...]:
        """Resolve source priority once, before applying a viewer's permissions."""
        tiers = self._index.get(key)
        return tuple(tiers[min(tiers)].values()) if tiers else ()

    def listed_number(self, number: str, viewer: str) -> tuple[Contact, str] | None:
        """Display only the public number belonging to the caller ID match."""
        key = self._number_key(number)
        owners = self._number_owners(key)
        if len(owners) != 1:
            return None
        owner = owners[0]
        source = "imported" if owner.source_id == MANUAL_SOURCE and owner.directory_only else owner.source_id
        for original, contact in self.listed_contacts(viewer, [(source, owner.id)]):
            if original is owner:
                return next(((contact, item.raw) for item in contact.numbers if item.e164 == key), None)
        return None

    def caller_candidates(self, caller: str) -> tuple[Contact, ...]:
        """Return the matching owners in the highest priority source only."""
        return self._number_owners(self._number_key(caller))

    def caller_contact(self, caller: str) -> Contact | None:
        """Use the same unambiguous match for the name and the ringtone."""
        hits = self.caller_candidates(caller)
        return hits[0] if len(hits) == 1 else None

    def search(
        self,
        query: str,
        *,
        source_id: str | None = None,
        shared: bool | None = None,
        offset: int = 0,
        limit: int = 100,
    ) -> tuple[list[Contact], int]:
        text = (query or "").strip().casefold()
        digits = _query_digits(text)
        matched: list[Contact] = []
        for c in self._all:
            if source_id is not None and c.source_id != source_id:
                continue
            if shared is not None and ((c.source_id, c.id) in self._shared_keys) != shared:
                continue
            if shared:
                c = self._published(self.projected_contact(c))
            if text and not self._matches(c, text, digits):
                continue
            matched.append(c)
        offset = max(0, offset)
        return matched[offset : offset + max(0, limit)], len(matched)

    @staticmethod
    def _matches(c: Contact, text: str, digits: str) -> bool:
        name = c.display_name().casefold()
        if (all(word in name for word in text.split()) or text in c.organization.casefold()
                or text in c.extension.casefold() or text in c.email.casefold()):
            return True
        if any(text in cat.casefold() for cat in c.categories):
            return True
        if digits:
            if digits in _digits(c.extension):
                return True
            for n in c.numbers:
                if digits in _digits(n.raw) or digits in _digits(n.e164):
                    return True
        return False


def _query_digits(text: str) -> str:
    """A name such as Studio 2 must not match every number that contains a 2."""
    return "" if any(ch.isalpha() for ch in text) else _digits(text)


def contact_matches(contact: Contact, query: str) -> bool:
    """Apply the same field matching as ``ContactBook.search`` to the supplied view."""
    text = (query or "").strip().casefold()
    if not text:
        return True
    return ContactBook._matches(contact, text, _query_digits(text))
