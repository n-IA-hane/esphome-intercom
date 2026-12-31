# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One public directory projection of the existing persistent phone owners."""

from collections.abc import Callable, Iterable, Iterator
from copy import deepcopy
from dataclasses import dataclass, replace
import logging
from typing import TYPE_CHECKING, overload
from urllib.parse import unquote

from .directory import DirectoryService, GroupKind
from .directory_aliases import contact_key_reference, directory_account_username
from .roster import RosterEntry, RosterError, find_entry
from .feature_address import parse_person_route
from ..account.identity import normalize_roster_key
from ..contacts.model import dialable

if TYPE_CHECKING:
    from ..contacts.book import ContactBook
    from ..contacts.model import Contact, ContactNumber

_LOGGER = logging.getLogger(__name__)
_PRIVATE_FIELDS = {"password", "auth_password", "secret", "token", "pin", "pin_hash", "authorization"}


def _caller_alias(value: str) -> str:
    """Keep control digits literal, while accepting familiar number formatting."""
    text = unquote(value).strip().casefold()
    return text if any(mark in text for mark in "*#;,") else normalize_roster_key(value)


def directory_destination_kind(row: RosterEntry) -> str:
    """Public directory category independent of a registration or receiving client."""
    if row.addressing.managed_account and not row.addressing.application:
        return "sip_account"
    if row.service is not None:
        return "assist" if row.service.kind is DirectoryService.ASSIST else row.service.kind.value
    if row.group is not None:
        if row.group.kind is GroupKind.RING:
            return "ring_group"
        return "conference" if row.group.kind is GroupKind.CONFERENCE else "group"
    if row.addressing.service_label in {"ring_group", "conference"}:
        return row.addressing.service_label
    if row.addressing.service_label:
        return "service"
    # Older public rows can declare a category without the application details.
    if row.reference.endpoint_kind in {"group", "service"}:
        return row.reference.endpoint_kind
    return "contact"


@overload
def public_metadata(value: dict[str, object]) -> dict[str, object]: ...


@overload
def public_metadata(value: object) -> object: ...


def public_metadata(value: object) -> object:
    """Own public metadata while keeping credentials outside the directory."""
    if isinstance(value, dict):
        return {key: public_metadata(item) for key, item in value.items()
                if str(key).casefold() not in _PRIVATE_FIELDS}
    if isinstance(value, (list, tuple)):
        return type(value)(public_metadata(item) for item in value)
    return deepcopy(value)


@dataclass(frozen=True, slots=True)
class CallerReference:
    """Private, non-routable facts from a single admitted directory lookup."""

    number: str
    name: str
    key: tuple[str, str]
    has_photo: bool
    ringtone_id: str
    revision: object

    def current(self, directory: "PhoneDirectory | None") -> bool:
        if directory is None or directory.closed:
            return False
        if self.revision is directory.caller_revision:
            return True
        # A refresh may revoke the original match, never substitute a namesake.
        name, contact = directory.caller_match(self.number)
        return name == self.name and contact is not None and (contact.source_id, contact.id) == self.key


class PhoneDirectory:
    """A derived runtime snapshot, never another account or persistence store."""

    def __init__(self, entries: Iterable[RosterEntry] = ()) -> None:
        self._entries: dict[str, RosterEntry] = {}
        self._public_aliases: dict[str, list[RosterEntry]] | None = None
        self._subscribers: set[Callable[[], None]] = set()
        self.generation = 0
        self.contact_generation = 0
        self.caller_revision = object()
        self._contact_book: "ContactBook | None" = None
        self._refresh_generation = 0
        self.closed = False
        self.advertise_host = ""
        self.replace(entries)

    @staticmethod
    def _key(identity: object) -> str:
        key = str(identity or "").strip().casefold()
        if not key:
            raise RosterError("Directory entries require an identity")
        return key

    @staticmethod
    def _copy(entry: RosterEntry) -> RosterEntry:
        return replace(entry, metadata=public_metadata(entry.projected_metadata()),
            account_username=directory_account_username(entry))

    def snapshot(self) -> tuple[RosterEntry, ...]:
        return tuple(self._copy(entry) for entry in self._entries.values())

    def listing_current(self, row: RosterEntry) -> bool:
        """Fail closed while a store change is awaiting a rebuilt directory."""
        return not row.listing_revision or (
            self._contact_book is not None and row.listing_revision == self._contact_book.revision)

    def listed_destinations(self, viewer: str = "", *, personal_only: bool = False) -> tuple[RosterEntry, ...]:
        """Only published service rows or additions for the authenticated viewer."""
        return tuple(self._copy(row) for row in self._entries.values() if row.enabled and self.listing_current(row) and (
            (viewer and viewer in row.visible_to)
            or (not personal_only and row.metadata.get("directory_destination")
                and row.metadata.get("directory_shared", True))))

    def key_contact(self, reference: str) -> RosterEntry | None:
        wanted = str(reference).casefold()
        matches = [entry for entry in self._entries.values()
                   if str(contact_key_reference(entry) or "").casefold() == wanted]
        if len(matches) > 1:
            raise ValueError("invalid_phone_key_target")
        return self._copy(matches[0]) if matches and matches[0].enabled else None

    def dial_users(self, entry: RosterEntry, values: Iterable[str] | None = None) -> Iterator[str]:
        """Return public SIP users that the PBX routes to this directory record."""
        from .routing import RouteAction, RouteReason
        from .router import resolve_ha_router

        admitted = self._entries.get(self._key(entry.reference.endpoint_id or entry.id))
        contact = contact_key_reference(entry) is not None
        if values is None:
            first = entry.number if contact and not (entry.sip_uri or entry.address) else entry.extension
            media = entry.service_identity(DirectoryService.MEDIA)
            if media and admitted is not None and admitted.enabled and admitted.service == entry.service:
                # A display name may contain spaces. Prefer the actual SIP user
                # of the speaker when no short extension was assigned.
                if not first and not self._matching_rows(normalize_roster_key(media)):
                    yield media
                    return
            values = (first, entry.display_name)
        for value in dict.fromkeys(filter(None, values)):
            try:
                route = resolve_ha_router(value, self._matching_rows(normalize_roster_key(value)), trunk_ready=contact)
            except ValueError:
                continue
            if admitted is not None and route.entry is admitted and (
                route.action is not RouteAction.REJECT or route.reason is RouteReason.TARGET_UNREACHABLE
            ):
                yield value

    def _matching_rows(self, key: str) -> list[RosterEntry]:
        # Project aliases once per directory generation so an LDAP search can
        # check every number without rescanning the entire phonebook for each.
        if self._public_aliases is None:
            aliases: dict[str, list[RosterEntry]] = {}
            for row in self._entries.values():
                values = (row.account_username, row.id, row.name, *row.person_aliases, row.extension, row.number)
                for alias in {normalize_roster_key(value) for value in values if value}:
                    aliases.setdefault(alias, []).append(row)
            self._public_aliases = aliases
        return self._public_aliases.get(key, [])

    def get(self, identity: str) -> RosterEntry | None:
        entry = self._entries.get(self._key(identity))
        return self._copy(entry) if entry is not None else None


    def resolve(self, target: str) -> RosterEntry | None:
        key = normalize_roster_key(str(target or ""))
        rows = (entry for entry in self._matching_rows(key) if entry.enabled) if key else ()
        entry = find_entry(rows, target)
        return self._copy(entry) if entry is not None else None

    def contact_destination(self, target: str, viewer: str = "") -> RosterEntry | None:
        """Select a public number of ``Alex`` or ``mobile+Alex`` among the caller's visible contacts."""
        if self._contact_book is None:
            return None
        route, name = parse_person_route(target) or (None, target)
        people: list[dict[str, RosterEntry]] = []
        for contact in self._contact_book.named(name, viewer):
            numbers: tuple[ContactNumber, ...]
            if route is None:
                default = contact.default_number()
                if default is None and contact.numbers:
                    raise RosterError("This person has several numbers and no default")
                numbers = (default,) if default else ()
            else:
                numbers = tuple(n for n in contact.numbers if route.of(n.label) is route)
            people.append({item.e164 or number: RosterEntry(
                id=contact.id, name=contact.display_name(), number=number,
                metadata={"contact_source": contact.source_id})
                for item in numbers if (number := dialable(item.raw))})
        if not people:
            return None
        found = people[0]
        if len(found) > 1 or any(other.keys() != found.keys() for other in people):
            # A number found on only one of two people with this name could be the wrong person's.
            raise RosterError("Several people or numbers match this name")
        return next(iter(found.values()), None)

    def resolve_reference(self, target: str) -> RosterEntry | None:
        """Adapt saved configuration references with the same ambiguity checks."""
        entry = find_entry((row for row in self._entries.values() if row.enabled),
                                     target, include_internal_ids=True)
        return self._copy(entry) if entry is not None else None

    def caller_display_name(self, user: str) -> str:
        """Return a name only for a unique published caller number or SIP user."""
        return self.caller_match(user)[0]

    def identify_caller(self, user: str) -> tuple[str, CallerReference | None]:
        """Bind the contact for later local presentation without retaining its private fields."""
        name, contact = self.caller_match(user)
        if contact is None:
            return name, None
        return name, CallerReference(user, name, (contact.source_id, contact.id),
                                     bool(contact.photo), contact.ringtone_id, self.caller_revision)

    def caller_match(self, user: str) -> "tuple[str, Contact | None]":
        """Keep the contact supplying a ringtone consistent with the selected name."""
        key = _caller_alias(user)
        matches = [
            row for row in self._matching_rows(normalize_roster_key(user))
            if row.enabled and not row.addressing.application and self.listing_current(row)
            and any(_caller_alias(value) == key for value in (row.id, row.extension, row.number) if value)
        ]
        literal = matches[0] if len(matches) == 1 and matches[0].name else None
        if literal is not None and not literal.metadata.get("contact_source"):
            return literal.name, None
        book = self._contact_book
        candidates = book.caller_candidates(user) if book is not None else ()
        if len(candidates) > 1:
            return "", None
        contact = candidates[0] if candidates else None
        if literal is not None:
            if _caller_alias(literal.number) != key:
                return literal.name, None
            if not contact:
                # Never turn an explicit international number into a domestic
                # contact by dropping the plus in the roster's alias index.
                if user.strip().startswith("+") and not literal.number.strip().startswith("+"):
                    return "", None
                return literal.name, None
        return (contact.display_name(), contact) if contact is not None else ("", None)

    @property
    def contact_book(self) -> "ContactBook | None":
        return self._contact_book

    def set_contact_book(self, book: "ContactBook | None") -> None:
        """Attach the lookup-only contact book without touching routing rows.

        ``generation`` stays put: LDAP record caching keys on it, and a book
        change must not invalidate routing or directory projections.
        """
        self._contact_book = self._with_lines(book)
        self.contact_generation += 1
        self.caller_revision = object()

    def _with_lines(self, book: "ContactBook | None") -> "ContactBook | None":
        if book is None:
            return None
        return book.with_lines((row.linked_contact_id, row.account_username, row.extension)
                               for row in self._entries.values()
                               if row.linked_contact_id and row.addressing.managed_account)

    def begin_refresh(self) -> int:
        self._refresh_generation += 1
        return self._refresh_generation

    def owns_refresh(self, generation: int) -> bool:
        return not self.closed and generation == self._refresh_generation

    def replace(self, entries: Iterable[RosterEntry], *, refresh_generation: int | None = None) -> bool:
        if self.closed or (refresh_generation is not None and refresh_generation != self._refresh_generation):
            return False
        wanted = {}
        for entry in entries:
            key = self._key(entry.reference.endpoint_id or entry.id)
            if key in wanted:
                raise RosterError("Duplicate directory identity")
            wanted[key] = self._copy(entry)
        if list(wanted.items()) == list(self._entries.items()):
            # A change in the publication revision alone does not affect routing.
            if any(row.listing_revision != self._entries[key].listing_revision for key, row in wanted.items()):
                self._entries = wanted
                self._public_aliases = None
            return False
        self._entries = wanted
        self._changed()
        return True

    def remove(self, identity: str) -> bool:
        if self.closed or self._entries.pop(self._key(identity), None) is None:
            return False
        self._refresh_generation += 1
        self._changed()
        return True

    def upsert(self, entry: RosterEntry) -> bool:
        if self.closed:
            return False
        key = self._key(entry.reference.endpoint_id or entry.id)
        owned = self._copy(entry)
        if self._entries.get(key) == owned:
            return False
        self._refresh_generation += 1
        self._entries[key] = owned
        self._changed()
        return True

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        if self.closed:
            raise RuntimeError("Directory is closed")
        self._subscribers.add(callback)
        return lambda: self._subscribers.discard(callback)

    def _changed(self) -> None:
        self._public_aliases = None
        self.caller_revision = object()
        book = self._with_lines(self._contact_book)
        if book is not self._contact_book:
            self._contact_book = book
            self.contact_generation += 1
        self.generation += 1
        for subscriber in tuple(self._subscribers):
            try:
                subscriber()
            except Exception as error:
                _LOGGER.warning("Directory observer failed (%s)", type(error).__name__)

    def close(self) -> None:
        self.closed = True
        self._refresh_generation += 1
        self._entries.clear()
        self._public_aliases = None
        self._subscribers.clear()
