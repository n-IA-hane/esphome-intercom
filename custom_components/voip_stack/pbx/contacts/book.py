# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""In-memory contact read model: priority, sharing, caller lookup, budgets."""

from __future__ import annotations

import hashlib
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace

from .model import MANUAL_SOURCE, Contact, ShareMode
from .numbers import caller_keys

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


def _digits(text: str) -> str:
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
        self._tier_count = len(order)

        kept = [c for c in contacts if c.enabled and c.source_id in effective]
        kept.sort(
            key=lambda c: (
                self._tier_of[c.source_id],
                c.display_name().casefold(),
                c.id,
            )
        )
        self._all: tuple[Contact, ...] = tuple(kept)
        # Project each published row once, retaining source order across audiences.
        # No public route means no public contact, even for an account-only
        # card. Only group independently visible lines, within its audience.
        self._line_groups = {
            c.id: c.visible_to for c in kept
            if c.source_id == MANUAL_SOURCE and len(c.account_links) > 1 and not c.has_directory_target()
            and (c.share_override == "share" or
                 (c.share_override == "inherit" and not c.visible_to and manual_share_mode == "all"))
        }
        self._published_by_id = {}
        for original in kept:
            scoped = original.visible_to and original.share_override == "share" and original.has_directory_target()
            if scoped or self.is_shared(original):
                public = self._published(original)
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
        self._rank_by_id: dict[str, int] = {}
        for i, c in enumerate(self._shared):
            self._rank_by_id.setdefault(c.id, i)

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
        audience = self._line_groups.get(contact_id)
        return audience is not None and (not audience or viewer in audience)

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

    def share_rank(self, contact_id: str) -> int | None:
        return self._rank_by_id.get(contact_id)

    def caller_name(self, caller: str) -> str:
        contact = self.caller_contact(caller)
        return contact.display_name() if contact else ""

    def listed_number(self, number: str, viewer: str) -> tuple[Contact, str] | None:
        """Return the unique visible contact and its original spelling of this number."""
        keys = caller_keys(number, self._region)
        candidates = {identity for key in keys for tier in self._index.get(key, {}).values()
                      for identity in tier}
        # A manual directory-only card is published under the imported source.
        candidates.update(("imported", identity) for source, identity in tuple(candidates)
                          if source == MANUAL_SOURCE)
        match = None
        for _, contact in self.listed_contacts(viewer, candidates):
            raw = next((item.raw for item in contact.numbers if item.e164 in keys), "")
            if raw:
                if match is not None:
                    return None
                match = contact, raw
        return match

    def caller_contact(self, caller: str) -> Contact | None:
        """Use the same unambiguous match for the name and the ringtone."""
        keys = caller_keys(caller, self._region)
        if not keys:
            return None
        for tier in range(self._tier_count):
            for key in keys:
                hits = self._index.get(key, {}).get(tier)
                if not hits:
                    continue
                if len(hits) == 1:
                    return next(iter(hits.values()))
                return None
        return None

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
        digits = _digits(text)
        matched: list[Contact] = []
        for c in self._all:
            if source_id is not None and c.source_id != source_id:
                continue
            if shared is not None and ((c.source_id, c.id) in self._shared_keys) != shared:
                continue
            if shared:
                c = self._published(c)
            if text and not self._matches(c, text, digits):
                continue
            matched.append(c)
        offset = max(0, offset)
        return matched[offset : offset + max(0, limit)], len(matched)

    @staticmethod
    def _matches(c: Contact, text: str, digits: str) -> bool:
        if (text in c.display_name().casefold() or text in c.organization.casefold()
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


def contact_matches(contact: Contact, query: str) -> bool:
    """Apply the same field matching as ``ContactBook.search`` to the supplied view."""
    text = (query or "").strip().casefold()
    if not text:
        return True
    return ContactBook._matches(contact, text, _digits(text))
