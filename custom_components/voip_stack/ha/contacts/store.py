# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Persistent contact store: manual contacts plus per-source synced partitions.

Manual contacts are authoritative. Synced partitions are a cache that a
re-sync replaces. Share overrides for synced contacts live in a separate map
so they survive a re-sync.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
import base64
import hmac
import logging
import re
import secrets
from typing import Any

from homeassistant.helpers.storage import Store
import phonenumbers

from .quick import QuickLists, destination_key, source_prefix, token
from ...pbx.contacts.book import DEFAULT_ESP_RESERVE
from ...pbx.contacts.model import MANUAL_SOURCE, AccountLink, Contact, ShareOverride

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
_VALID = object()
_SAVE_DELAY = 1.0
_ESP_RESERVE_RANGE = range(0, 57)
_OVERRIDE_VALUES = ("inherit", "share", "hide")
_DESTINATION_OVERRIDES = ("book", "hidden")
_PHOTO_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_PHOTO_FOLDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,63}")
_PERSON = re.compile(r"person\.[a-z0-9_]+")


@dataclass(frozen=True, slots=True)
class ContactSettings:
    home_region: str
    esp_reserve: int
    photo_folder: str = ""


def _number_ids(contact: Contact) -> Contact:
    """Allocate local row IDs on admission, never from a number, position or label."""
    if all(n.number_id for n in contact.numbers):
        return contact
    return replace(contact, numbers=tuple(
        n if n.number_id else replace(n, number_id=secrets.token_hex(16)) for n in contact.numbers
    ))


class ContactStore:
    def __init__(self, hass, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self.quick = QuickLists()
        self._linked: dict[AccountLink, str] = {}
        self._store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION,
            f"voip_stack.contacts.{entry_id}",
            private=True,
            atomic_writes=True,
        )
        self._manual: dict[str, Contact] = {}
        self._partitions: dict[str, dict[str, Contact]] = {}
        self._overrides: dict[str, str] = {}
        self._destination_visibility: dict[str, str] = {}
        self._hidden_books: set[str] = set()
        self._destination_viewers: dict[str, tuple[str, ...]] = {}
        self._sync_state: dict[str, dict[str, str]] = {}
        self._settings: dict[str, Any] = {}
        self._people: dict[str, str] = {}
        self._fallback_photos: dict[tuple[str, str], str] = {}
        self._subscribers: list[Callable[[], None]] = []
        self._loaded = False
        self._revision = secrets.token_hex(12)
        self._damaged_manual: Any = _VALID
        self._owners: dict[str, str] = {}

    # -- loading / saving -------------------------------------------------

    async def async_load(self) -> None:
        data = await self._store.async_load()
        self.quick = QuickLists(data.get("quick"), data.get("quick_pids")) if isinstance(data, Mapping) else QuickLists()
        upgraded = False
        self._manual = {}
        self._linked = {}
        self._damaged_manual = _VALID
        self._partitions = {}
        self._overrides = {}
        self._destination_visibility = {}
        self._hidden_books.clear()
        self._destination_viewers = {}
        self._sync_state = {}
        self._settings = {}
        self._people = {}
        self._fallback_photos = {}
        self._owners = {}
        if isinstance(data, Mapping):
            owners = data.get("owners")
            if isinstance(owners, Mapping):
                self._owners = {str(k): str(v) for k, v in owners.items()}
            self._load_partitions(data.get("partitions"))
            if self.manual_readable:
                try:
                    self._linked = self._index_links(self._manual)
                except ValueError:
                    self._damaged_manual = data["partitions"][MANUAL_SOURCE]
                else:
                    if any(not number.number_id for c in self._manual.values() for number in c.numbers):
                        self._manual = {key: _number_ids(c) for key, c in self._manual.items()}
                        upgraded = True
            people = data.get("people")
            if isinstance(people, Mapping):
                self._people = {key: value for key, value in people.items() if key in self._manual
                                and isinstance(value, str) and _PERSON.fullmatch(value)}
            overrides = data.get("overrides")
            if isinstance(overrides, Mapping):
                self._overrides = {
                    str(k): v for k, v in overrides.items() if v in ("share", "hide")
                }
            visibility = data.get("destination_visibility")
            if isinstance(visibility, Mapping):
                self._destination_visibility = {
                    key: value for key, value in visibility.items()
                    if isinstance(key, str) and key and key == key.strip() and value in _DESTINATION_OVERRIDES
                }
            viewers = data.get("destination_viewers")
            hidden_books = data.get("hidden_book_destinations")
            if isinstance(hidden_books, list):
                self._hidden_books = {k for k in hidden_books if isinstance(k, str)
                                      and self._destination_visibility.get(k) == "hidden"}
            if isinstance(viewers, Mapping):
                for key, ids in viewers.items():
                    if isinstance(ids, list) and ids and all(isinstance(i, str) and i for i in ids):
                        self._destination_viewers[key] = tuple(ids)
                    else:
                        self._destination_visibility[key] = "hidden"
            states = data.get("sync_state")
            if isinstance(states, Mapping):
                self._sync_state = {
                    str(k): {str(a): str(b) for a, b in v.items()}
                    for k, v in states.items()
                    if isinstance(v, Mapping)
                }
            self._load_settings(data.get("settings"))
        if upgraded:
            # A forwarding rule must never bind a key that could change on restart.
            await self._store.async_save(self._snapshot())
        self._revision = secrets.token_hex(12)
        self._loaded = True

    def _load_partitions(self, partitions: Any) -> None:
        if not isinstance(partitions, Mapping):
            return
        for source_id, rows in partitions.items():
            if not isinstance(rows, (list, tuple)):
                if source_id == MANUAL_SOURCE:
                    self._damaged_manual = rows
                continue
            bucket: dict[str, Contact] = {}
            for row in rows:
                try:
                    contact = Contact.from_dict(row, synced_partition=source_id != MANUAL_SOURCE)
                except (KeyError, TypeError, ValueError, AttributeError):
                    _LOGGER.warning("Ignoring an invalid stored contact")
                    continue
                if contact.source_id != str(source_id):
                    _LOGGER.warning("Ignoring a stored contact filed under the wrong source")
                    continue
                bucket[contact.id] = contact if source_id == MANUAL_SOURCE else self.quick.synced_numbers(contact)
            if source_id == MANUAL_SOURCE:
                self._manual = bucket
                if len(bucket) != len(rows):
                    # An unrelated CardDAV refresh must not overwrite unreadable
                    # manual records with the readable subset.
                    self._damaged_manual = rows
            else:
                self._partitions[str(source_id)] = bucket

    def _load_settings(self, stored: Any) -> None:
        if not isinstance(stored, Mapping):
            return
        region = stored.get("home_region")
        if stored.get("manual_share_mode") == "caller_id_only":
            self._settings["manual_share_mode"] = "caller_id_only"
        if isinstance(region, str) and (
            region == "" or region in phonenumbers.SUPPORTED_REGIONS
        ):
            self._settings["home_region"] = region
        reserve = stored.get("esp_reserve")
        if (
            isinstance(reserve, int)
            and not isinstance(reserve, bool)
            and reserve in _ESP_RESERVE_RANGE
        ):
            self._settings["esp_reserve"] = reserve
        token = stored.get("photo_token")
        if isinstance(token, str) and _PHOTO_TOKEN.fullmatch(token):
            self._settings["photo_token"] = token
        folder = stored.get("photo_folder")
        if isinstance(folder, str) and _PHOTO_FOLDER.fullmatch(folder):
            self._settings["photo_folder"] = folder

    def _require_loaded(self) -> None:
        if not self._loaded:
            raise RuntimeError("contact store not loaded")

    def _snapshot(self) -> dict[str, Any]:
        partitions = {
            source: [c.to_dict(synced_partition=True) for c in bucket.values()]
            for source, bucket in self._partitions.items()
        }
        partitions[MANUAL_SOURCE] = (
            [c.to_dict() for c in self._manual.values()] if self.manual_readable else self._damaged_manual
        )
        return {
            "partitions": partitions,
            "quick": self.quick.snapshot(),
            **({"quick_pids": selected} if (selected := self.quick.selected_pids()) else {}),
            "owners": dict(self._owners),
            "overrides": dict(self._overrides),
            **({"destination_viewers": {k: list(v) for k, v in self._destination_viewers.items()}}
               if self._destination_viewers else {}),
            **({"destination_visibility": dict(self._destination_visibility)} if self._destination_visibility else {}),
            **({"hidden_book_destinations": sorted(self._hidden_books)} if self._hidden_books else {}),
            "sync_state": {k: dict(v) for k, v in self._sync_state.items()},
            "settings": dict(self._settings),
            **({"people": dict(self._people)} if self._people else {}),
        }

    @property
    def revision(self) -> str:
        """Invalidate pending import previews on edits, sync changes or a reload."""
        return self._revision

    @property
    def quick_revision(self) -> str:
        """One revision for the panel, subscriptions and assignment checks."""
        return token(self.revision, self.quick.generation)

    def save_quick(self, viewer, keys) -> bool:
        self._require_loaded()
        if not self.quick.set(viewer, keys):
            return False
        self._store.async_delay_save(self._snapshot, _SAVE_DELAY)
        return True

    def _changed(self) -> None:
        self._revision = secrets.token_hex(12)
        self._store.async_delay_save(self._snapshot, _SAVE_DELAY)
        self._notify()

    def _notify(self) -> None:
        for callback in tuple(self._subscribers):
            try:
                callback()
            except Exception:
                _LOGGER.exception("Contact store subscriber failed")

    async def async_flush(self) -> None:
        self._require_loaded()
        await self._store.async_save(self._snapshot())

    async def async_remove(self) -> None:
        """Delete the storage file, including any pending delayed write."""
        await self._store.async_remove()
        self._damaged_manual = _VALID
        self._manual, self._partitions, self._owners = {}, {}, {}
        self._overrides, self._sync_state, self._settings = {}, {}, {}
        self._destination_visibility = {}
        self._hidden_books.clear()
        self._destination_viewers = {}
        self._people, self._fallback_photos = {}, {}
        self._linked = {}

    def subscribe(self, callback: Callable[[], None]) -> Callable[[], None]:
        self._subscribers.append(callback)

        def unsubscribe() -> None:
            if callback in self._subscribers:
                self._subscribers.remove(callback)

        return unsubscribe

    # -- reads --------------------------------------------------------------

    def contacts(self, source_id: str | None = None) -> tuple[Contact, ...]:
        if source_id == MANUAL_SOURCE:
            return tuple(self._manual.values())
        if source_id is not None:
            return self._remote(self._partitions.get(source_id, {}))
        out = list(self._manual.values())
        for bucket in self._partitions.values():
            out.extend(self._remote(bucket))
        return tuple(out)

    def _remote(self, bucket: Mapping[str, Contact]) -> tuple[Contact, ...]:
        out = []
        for contact in bucket.values():
            override = self._overrides.get(contact.id)
            out.append(replace(contact, share_override=override) if override else contact)
        return tuple(out)

    def settings(self) -> ContactSettings:
        region = self._settings.get("home_region")
        if region is None:
            region = (self._hass.config.country or "").upper()
        return ContactSettings(
            home_region=region,
            esp_reserve=int(self._settings.get("esp_reserve", DEFAULT_ESP_RESERVE)),
            photo_folder=self._settings.get("photo_folder", ""),
        )

    def person_for(self, identity: str) -> str:
        return self._people.get(identity, "")

    def _set_person(self, identity, person):
        if person:
            self._people[identity] = person
        else:
            self._people.pop(identity, None)

    async def async_adopt_people(self, entry):
        """Persist contact ownership before retiring old account assignments."""
        if not self.manual_readable:
            return
        revision = self.revision
        proposed = dict(self._people)
        clear = []
        for contact in self._manual.values():
            rows = [row for link in contact.account_links
                    if (row := entry.subentries.get(link.subentry_id)) and row.data.get("person")]
            if not rows:
                continue
            person = rows[0].data["person"]
            if (not isinstance(person, str) or not _PERSON.fullmatch(person)
                    or any(row.data["person"] != person for row in rows)):
                _LOGGER.warning("Review SIP person assignments on contact %s", contact.id)
                continue
            proposed[contact.id] = person
            clear.extend((row, person) for row in rows)
        if not clear:
            return
        try:
            await self._store.async_save({**self._snapshot(), "people": proposed})
            actual = await self._store.async_load()
            if not actual or actual.get("people") != proposed:
                _LOGGER.warning("Could not verify contact identities, keeping SIP assignments")
                return
            if self.revision != revision or any(
                entry.subentries.get(row.subentry_id) is not row or row.data.get("person") != original
                for row, original in clear
            ):
                _LOGGER.warning("Assignments changed during contact migration, keeping current identities")
                self._changed()
                return
            self._people = proposed
            for row, _ in clear:
                self._write_account_person(entry, row, "")
                _LOGGER.info("Moved person for SIP account %s to its contact", row.subentry_id)
        except Exception:
            _LOGGER.exception("Could not finish contact migration, keeping remaining SIP assignments")

    def _write_account_person(self, entry, row, person):
        data = dict(row.data)
        data.pop("person", None)
        if person:
            data["person"] = person
        if data != row.data:
            self._hass.config_entries.async_update_subentry(entry, row, data=data)

    def _move_people(self, links, edited=None):
        """Transfer identity only when ownership changes, never on a normal refresh."""
        if links == self._linked:
            return
        entry = self._hass.config_entries.async_get_entry(self._entry_id)
        if not entry:
            return
        for link, previous in self._linked.items():
            if link not in links and (row := entry.subentries.get(link.subentry_id)):
                if not row.data.get("person"):
                    self._write_account_person(entry, row, self.person_for(previous))
        for link, owner in links.items():
            if self._linked.get(link) == owner:
                continue
            row = entry.subentries.get(link.subentry_id)
            if not row:
                continue
            if owner != edited and not self.person_for(owner) and row.data.get("person"):
                self._set_person(owner, row.data["person"])
            self._write_account_person(entry, row, "")

    def update_person_references(self, previous: str, replacement: str | None) -> None:
        """Follow HA registry renames and release permanently removed people."""
        affected = [key for key, person in self._people.items() if person == previous]
        if not affected or previous == replacement:
            return
        for key in affected:
            if replacement:
                self._people[key] = replacement
            else:
                del self._people[key]
        self._changed()

    def fallback_photo(self, source: str, identity: str) -> str:
        return self._fallback_photos.get((source, identity), "")

    def set_fallback_photos(self, values: dict[tuple[str, str], str]) -> None:
        """Publish derived links without persisting a person's photo as an upload."""
        if values != self._fallback_photos:
            self._fallback_photos = values
            self._notify()

    def photo_ids(self) -> set[str]:
        """Photo ids currently referenced by a contact or SIP account."""
        ids = {c.photo for c in self._manual.values() if c.photo}
        ids.update(self._fallback_photos.values())
        for bucket in self._partitions.values():
            ids.update(c.photo for c in bucket.values() if c.photo)
        return ids

    def photo_token(self, pid: str) -> str:
        """Return a capability for one picture. The entry secret never leaves the store."""
        self._require_loaded()
        token = self._settings.get("photo_token")
        if token is None:
            token = self._settings["photo_token"] = secrets.token_urlsafe(32)
            # Not a book change: persist it, do not notify.
            self._store.async_delay_save(self._snapshot, _SAVE_DELAY)
        digest = hmac.digest(token.encode(), pid.encode(), "sha256")
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def matches_photo_token(self, token: str, pid: str) -> bool:
        return "photo_token" in self._settings and secrets.compare_digest(
            self.photo_token(pid).encode(), str(token).encode()
        )

    def manual_contact(self, identity: str) -> Contact | None:
        return self._manual.get(identity)

    def contact_for_account(self, entry_id: str, subentry_id: str) -> Contact | None:
        """A renamed login keeps its link. A new owner of the old login does not."""
        if not entry_id or not subentry_id:
            return None
        identity = self._linked.get(AccountLink(entry_id, subentry_id))
        return self._manual.get(identity) if identity is not None else None

    def sync_state(self, source_id: str) -> Mapping[str, str] | None:
        state = self._sync_state.get(source_id)
        return None if state is None else dict(state)

    # -- settings -----------------------------------------------------------

    def update_settings(
        self, *, home_region: str | None = None, esp_reserve: int | None = None, photo_folder: str | None = None
    ) -> None:
        self._require_loaded()
        if home_region is not None:
            region = home_region.strip().upper()
            if region and region not in phonenumbers.SUPPORTED_REGIONS:
                raise ValueError(f"Unknown region code: {home_region}")
        if esp_reserve is not None and (
            isinstance(esp_reserve, bool) or esp_reserve not in _ESP_RESERVE_RANGE
        ):
            raise ValueError("esp_reserve must be between 0 and 56")
        if photo_folder is not None:
            folder = photo_folder.strip()
            if folder and not _PHOTO_FOLDER.fullmatch(folder):
                raise ValueError("Use a single folder name under config/voip_stack")
            self._settings["photo_folder"] = folder
        if home_region is not None:
            self._settings["home_region"] = region
        if esp_reserve is not None:
            self._settings["esp_reserve"] = esp_reserve
        self._changed()

    # -- synced partitions --------------------------------------------------

    def _check_source(self, source_id: str, contacts: tuple[Contact, ...] = ()) -> None:
        self._require_loaded()
        if source_id == MANUAL_SOURCE:
            raise ValueError("The manual source is not a synced partition")
        for contact in contacts:
            if contact.source_id != source_id:
                raise ValueError(
                    f"Contact {contact.id} belongs to {contact.source_id}, not {source_id}"
                )

    def _with_local_choices(self, source_id: str, rows: tuple[Contact, ...]) -> tuple[Contact, ...]:
        """Sync may change a name or number, never a local presentation choice."""
        current = self._partitions.get(source_id, {})
        return tuple(replace(row, quick_dial=previous.quick_dial, ringtone_id=previous.ringtone_id,
                             visible_to=previous.visible_to)
                     if (previous := current.get(row.id)) is not None else replace(row, quick_dial=False)
                     for row in map(self.quick.synced_numbers, rows))

    def replace_partition(self, source_id: str, contacts: Iterable[Contact]) -> None:
        rows = tuple(contacts)
        self._check_source(source_id, rows)
        for old in self._partitions.get(source_id, {}).values():
            self.quick.remember_numbers(old)
        rows = self._with_local_choices(source_id, rows)
        fresh = {c.id: c for c in rows}
        changed = self._partitions.get(source_id) != fresh
        self._partitions[source_id] = fresh
        prefix = f"{source_id}:"
        for contact_id in [
            k for k in self._overrides if k.startswith(prefix) and k not in fresh
        ]:
            del self._overrides[contact_id]
            changed = True
        if changed:
            self._changed()

    def apply_delta(
        self,
        source_id: str,
        upserts: Iterable[Contact],
        removed_uids: Iterable[str],
    ) -> None:
        rows = tuple(upserts)
        self._check_source(source_id, rows)
        removed = set(removed_uids)
        existing = self._partitions.get(source_id, {})
        gone = [c.id for c in existing.values() if c.remote_uid in removed]
        for identity in {*gone, *(c.id for c in rows)}:
            if old := existing.get(identity):
                self.quick.remember_numbers(old)
        rows = self._with_local_choices(source_id, rows)
        fresh = [c for c in rows if existing.get(c.id) != c]
        if not gone and not fresh:
            return
        bucket = self._partitions.setdefault(source_id, {})
        for contact_id in gone:
            del bucket[contact_id]
            self._overrides.pop(contact_id, None)
        for contact in rows:
            bucket[contact.id] = contact
        self._changed()

    def drop_partition(self, source_id: str) -> None:
        self._check_source(source_id)
        prefix = source_prefix(source_id)
        self.quick.prune(lambda key: not key.startswith(prefix))
        self._partitions.pop(source_id, None)
        self._sync_state.pop(source_id, None)
        self._owners.pop(source_id, None)
        prefix = f"{source_id}:"
        for contact_id in [k for k in self._overrides if k.startswith(prefix)]:
            del self._overrides[contact_id]
        self._changed()

    def bind_partition(self, source_id: str, identity: str) -> bool:
        """Discard state, contacts and overrides if a subentry now points elsewhere."""
        self._check_source(source_id)
        if self._owners.get(source_id) == identity:
            return False
        dropped = source_id in self._partitions or source_id in self._sync_state
        if dropped:
            self.drop_partition(source_id)
        self._owners[source_id] = identity
        return dropped

    def clear_sync_state(self, source_id: str) -> None:
        """Forget a source's sync state but keep its contacts. Not a book change: no notification."""
        self._require_loaded()
        if self._sync_state.pop(source_id, None) is not None:
            self._store.async_delay_save(self._snapshot, _SAVE_DELAY)

    def set_sync_state(self, source_id: str, state: Mapping[str, str]) -> None:
        self._require_loaded()
        self._sync_state[source_id] = {str(k): str(v) for k, v in state.items()}
        # Sync bookkeeping never changes the book: persist it, do not notify.
        self._store.async_delay_save(self._snapshot, _SAVE_DELAY)

    # -- manual contacts ----------------------------------------------------

    @property
    def manual_readable(self) -> bool:
        return self._damaged_manual is _VALID

    def _require_manual(self) -> None:
        self._require_loaded()
        if not self.manual_readable:
            raise ValueError("Some saved contacts cannot be read. Repair the data or explicitly replace it.")

    def _unique(self, contacts: Iterable[Contact]) -> dict[str, Contact]:
        self._require_loaded()
        out: dict[str, Contact] = {}
        for contact in contacts:
            if contact.source_id != MANUAL_SOURCE:
                raise ValueError(f"Contact {contact.id} is not a manual contact")
            if contact.id in out:
                raise ValueError(f"Duplicate contact id: {contact.id}")
            out[contact.id] = _number_ids(contact)
        return out

    def _index_links(self, contacts: Mapping[str, Contact]) -> dict[AccountLink, str]:
        linked: dict[AccountLink, str] = {}
        numbers: set[str] = set()
        for contact in contacts.values():
            for link in contact.account_links:
                if link.entry_id != self._entry_id or link in linked:
                    raise ValueError("This SIP account is already linked or belongs to another entry")
                linked[link] = contact.id
            for number in contact.numbers:
                if number.number_id:
                    if number.number_id in numbers:
                        raise ValueError("Duplicate contact number reference")
                    numbers.add(number.number_id)
        return linked

    def check_manual(self, contact: Contact, *, person: str | None = None) -> None:
        """Validate a staged edit without persisting it or allocating a number ID."""
        self._require_manual()
        if person and not _PERSON.fullmatch(person):
            raise ValueError("Select one Home Assistant person")
        self._index_links({**self._manual, contact.id: contact})

    def upsert_manual(
        self, contacts: Iterable[Contact], *, person: str | None = None, resolve_assignments: bool = False,
    ) -> None:
        self._require_manual()
        incoming = self._unique(contacts)
        previous = {k: self._manual[k] for k in incoming if k in self._manual}
        edited = None
        identity_changed = False
        if person is not None:
            if len(incoming) != 1 or (person and not _PERSON.fullmatch(person)):
                raise ValueError("Select one Home Assistant person")
            edited = next(iter(incoming))
            identity_changed = resolve_assignments or person != self.person_for(edited)
        if not identity_changed and all(k in previous and c.to_dict() == previous[k].to_dict()
                                        for k, c in incoming.items()):
            return
        linked = self._index_links({**self._manual, **incoming})
        self._move_people(linked, edited)
        if identity_changed:
            self._set_person(edited, person)
            # A new shared assignment supersedes any unresolved SIP assignments.
            if entry := self._hass.config_entries.async_get_entry(self._entry_id):
                for link in incoming[edited].account_links:
                    if (row := entry.subentries.get(link.subentry_id)) and row.data.get("person"):
                        self._write_account_person(entry, row, "")
        self.quick.manual_changed(previous, incoming)
        self._manual.update(incoming)
        self._linked = linked
        self._changed()

    def replace_manual(self, contacts: Iterable[Contact], *, preserve_people: bool = True) -> None:
        incoming = self._unique(contacts)
        linked = self._index_links(incoming)
        self._move_people(linked)
        self._linked = linked
        self.quick.manual_changed(self._manual, incoming)
        self._manual = incoming
        self._people = {key: value for key, value in self._people.items() if preserve_people and key in self._manual}
        self._damaged_manual = _VALID
        self._changed()

    def remove_manual(self, ids: Iterable[str]) -> int:
        self._require_manual()
        removed = 0
        ids = set(ids)
        if self._linked:
            self._move_people({link: owner for link, owner in self._linked.items() if owner not in ids})
        for contact_id in ids:
            if (contact := self._manual.pop(contact_id, None)) is not None:
                self.quick.manual_changed({contact_id: contact}, {})
                for link in contact.account_links:
                    self._linked.pop(link, None)
                self._people.pop(contact_id, None)
                removed += 1
        if removed:
            self._changed()
        return removed

    # -- sharing ------------------------------------------------------------

    @property
    def manual_share_mode(self) -> str:
        return self._settings.get("manual_share_mode", "all")

    def destination_visibility(self, subentry_id: str) -> str:
        """Native destinations keep their default quick dial entry until changed."""
        return self._destination_visibility.get(subentry_id, "quick")

    def destination_viewers(self, subentry_id: str) -> tuple[str, ...]:
        return self._destination_viewers.get(subentry_id, ())

    def set_destination_visibility(self, subentry_id: str, visibility: str,
                                   visible_to: tuple[str, ...] = ()) -> None:
        """Persist only exceptions, keyed by the native destination's stable owner."""
        self._require_loaded()
        if not isinstance(subentry_id, str) or not subentry_id or subentry_id != subentry_id.strip():
            raise ValueError("Invalid destination subentry ID")
        if visibility != "quick" and visibility not in _DESTINATION_OVERRIDES:
            raise ValueError("Invalid destination visibility")
        if visibility == self.destination_visibility(subentry_id) and visible_to == self.destination_viewers(subentry_id):
            return
        self._write_destination(subentry_id, visibility, visible_to)
        self._changed()

    def _write_destination(self, subentry_id, visibility, visible_to):
        if visibility != "hidden":
            self._hidden_books.discard(subentry_id)
        elif self.destination_visibility(subentry_id) == "book":
            self._hidden_books.add(subentry_id)
        if visible_to and visibility != "hidden":
            self._destination_viewers[subentry_id] = visible_to
        else:
            self._destination_viewers.pop(subentry_id, None)
        if visibility == "quick":
            self._destination_visibility.pop(subentry_id, None)
        else:
            self._destination_visibility[subentry_id] = visibility

    def set_contact_visibility(self, source: str, identity: str, *, value: ShareOverride,
                               quick_dial: bool, visible_to: tuple[str, ...]) -> None:
        """Save quick access and recipients together, with no intermediate public state."""
        self._require_manual()
        if value not in _OVERRIDE_VALUES or (visible_to and value != "share"):
            raise ValueError("Invalid contact visibility")
        bucket = self._manual if source == MANUAL_SOURCE else self._partitions[source]
        old = bucket[identity]
        policy = old.share_override if source == MANUAL_SOURCE else self._overrides.get(identity, "inherit")
        if (policy, old.quick_dial, old.visible_to) == (value, quick_dial, visible_to):
            return
        self._write_visibility(bucket, old, value, quick_dial, visible_to)
        self._changed()

    def _write_visibility(self, bucket, old, value, quick_dial, visible_to):
        source, identity = old.source_id, old.id
        if source != MANUAL_SOURCE:
            if value == "inherit":
                self._overrides.pop(identity, None)
            else:
                self._overrides[identity] = value
        bucket[identity] = replace(old, quick_dial=quick_dial, visible_to=visible_to,
                                   share_override=value if source == MANUAL_SOURCE else old.share_override)

    def apply_visibility(self, contacts, destinations, *, manual_mode=None, source_changed=False):
        """Publish the preflighted batch in one turn without changing any quick list."""
        self._require_manual()
        if manual_mode is not None:
            if manual_mode == "caller_id_only":
                self._settings["manual_share_mode"] = manual_mode
            else:
                self._settings.pop("manual_share_mode", None)
        for source, identity, value, viewers in contacts:
            bucket = self._manual if source == MANUAL_SOURCE else self._partitions[source]
            row = bucket[identity]
            self._write_visibility(bucket, row, value, row.quick_dial, viewers)
        for identity, hide, viewers in destinations:
            book = identity in self._hidden_books or self.destination_visibility(identity) == "book"
            self._write_destination(identity, "hidden" if hide else "book" if book else "quick", viewers)
        if contacts or destinations or manual_mode is not None or source_changed:
            self._changed()

    def prune_directory_accounts(self, valid_account_ids: set[str], valid_destination_ids: set[str]) -> None:
        """Losing the last viewer must never publish an entry to everyone."""
        self._require_loaded()
        valid = {destination_key(owner) for owner in valid_destination_ids}
        changed = self.quick.prune(lambda key: not key.startswith("d") or key in valid, valid_account_ids)
        for key in self._destination_viewers.keys() | self._destination_visibility.keys():
            if key not in valid_destination_ids:
                self._hidden_books.discard(key)
                self._destination_viewers.pop(key, None)
                self._destination_visibility.pop(key, None)
                changed = True
                continue
            before = self.destination_viewers(key)
            keep = tuple(v for v in before if v in valid_account_ids)
            if keep != before:
                changed = True
                if keep:
                    self._destination_viewers[key] = keep
                else:
                    self._destination_viewers.pop(key)
                    self._destination_visibility[key] = "hidden"
        for bucket in (self._manual, *self._partitions.values()):
            for key, old in tuple(bucket.items()):
                keep = tuple(v for v in old.visible_to if v in valid_account_ids)
                links = tuple(link for link in old.account_links if link.subentry_id in valid_account_ids)
                if old.visible_to == keep and old.account_links == links:
                    continue
                new = replace(old, visible_to=keep, account_links=links)
                if old.visible_to and not keep:
                    if old.source_id == MANUAL_SOURCE:
                        new = replace(new, share_override="hide")
                    else:
                        self._overrides[old.id] = "hide"
                if old.account_links and not links and not new.has_directory_target():
                    # Only discard a bare account label. A person's own data,
                    # including a private mobile or email, must survive the deletion.
                    if (bucket is self._manual and not new.numbers and not new.organization and not new.email
                            and not new.categories and not new.photo and key not in self._people
                            and not new.ringtone_id):
                        del bucket[key]
                        changed = True
                        continue
                    new = replace(new, share_override="hide")
                bucket[key] = new
                changed = True
        if changed:
            if self.manual_readable:
                self._linked = self._index_links(self._manual)
            self._changed()

    def set_presentation(self, refs: list[tuple[str, str]], *, quick_dial: bool | None,
                         ringtone_id: str | None) -> None:
        """Check every reference before changing a selection and publish only once."""
        self._require_loaded()
        updated = []
        for source, identity in dict.fromkeys(refs):
            if source == MANUAL_SOURCE:
                self._require_manual()
                bucket = self._manual
            else:
                bucket = self._partitions.get(source, {})
            old = bucket[identity]
            if ((quick_dial is None or quick_dial == old.quick_dial)
                    and (ringtone_id is None or ringtone_id == old.ringtone_id)):
                continue
            updated.append((bucket, replace(old,
                quick_dial=old.quick_dial if quick_dial is None else quick_dial,
                ringtone_id=old.ringtone_id if ringtone_id is None else ringtone_id)))
        for bucket, contact in updated:
            bucket[contact.id] = contact
        if updated:
            self._changed()

    def set_share_override(self, contact_id: str, value: ShareOverride) -> None:
        self._require_loaded()
        if value not in _OVERRIDE_VALUES:
            raise ValueError(f"Invalid share override: {value}")
        if contact_id in self._manual:
            self._require_manual()
            if self._manual[contact_id].share_override == value:
                return
            self._manual[contact_id] = replace(self._manual[contact_id], share_override=value)
        elif contact_id in self._overrides or any(
            contact_id in bucket for bucket in self._partitions.values()
        ):
            if self._overrides.get(contact_id, "inherit") == value:
                return
            if value == "inherit":
                self._overrides.pop(contact_id, None)
            else:
                self._overrides[contact_id] = value
        else:
            raise KeyError(contact_id)
        self._changed()
