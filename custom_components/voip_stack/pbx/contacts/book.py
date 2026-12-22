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
        *, revision: str = "",
    ) -> None:
        self.revision = revision
        self._region = region
        self.generation = 0
        effective: dict[str, SourcePolicy] = {
            p.source_id: p for p in policies.values() if p.source_id != MANUAL_SOURCE
        }
        effective[MANUAL_SOURCE] = MANUAL_POLICY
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
        visible = [c for c in kept if self.is_shared(c)]
        # A local file is editable by the administrator. To directory consumers
        # it is a lookup source like CardDAV, never a set of PBX aliases.
        self._personal = tuple(c for c in kept if c.visible_to and c.share_override == "share"
                               and c.has_directory_target())
        self._shared: tuple[Contact, ...] = tuple(self._published(c) for c in visible)
        self._alphabetical = tuple(sorted(self._shared, key=lambda c: (c.display_name().casefold(), c.id)))
        self._rank = {(c.source_id, c.id): i for i, c in enumerate(self._shared)}
        self._shared_keys = frozenset((c.source_id, c.id) for c in visible)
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
        for contact in self._all:
            if self.is_shared(contact) or (contact.visible_to and contact.share_override == "share"
                                           and contact.has_directory_target()):
                yield self._published(contact), contact.visible_to

    def personal(self, viewer: str) -> tuple[Contact, ...]:
        """Additional publishable rows for one account, in source priority order."""
        return tuple(self._published(c) for c in self._personal if viewer in c.visible_to) if viewer else ()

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
