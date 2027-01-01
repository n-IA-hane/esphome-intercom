# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Keep each address-book source's partition of the contact store current.

One-way sync: the remote is the master. A failed sync keeps the last good
snapshot. Manual contacts and every other roster owner are never touched.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import hashlib
import logging
import re
from typing import Any, Literal

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ...drivers.contacts.carddav import CardDavAdapter
from ...pbx.contacts.model import MANUAL_SOURCE
from ...pbx.contacts.source import ContactSourceAdapter, SourceError
from ...pbx.contacts.vcard import ParsedCard, cards_to_contacts
from .photos import PhotoStore
from .runtime import ADDRESS_BOOK_SUBENTRY
from .store import ContactStore

_LOGGER = logging.getLogger(__name__)

SYNC_TIMEOUT = 120.0
CANCEL_WAIT = 5.0
START_DELAY = 5.0
EDIT_DELAY = 1.0
BACKOFF_BASE = 60.0
DEFAULT_INTERVAL_MINUTES = 60
MIN_INTERVAL_MINUTES = 5
MAX_INTERVAL_MINUTES = 1440

_HTTP_STATUS = re.compile(r"HTTP status (\d{3})")

type SourceState = Literal["idle", "syncing", "error", "disabled"]


@dataclass(frozen=True, slots=True)
class SourceStatus:
    source_id: str
    state: SourceState
    last_success: datetime | None
    last_error: str
    count: int
    next_sync: datetime | None


def build_adapter(hass: HomeAssistant, data: Any) -> CardDavAdapter:
    """The CardDAV adapter for one address-book subentry's data."""
    url = str(data.get("url") or "")
    if url.lower().startswith("http://") and not data.get("allow_http", False):
        raise SourceError("protocol", "unencrypted http is not allowed for this source")
    verify = bool(data.get("verify_tls", True))
    return CardDavAdapter(
        async_get_clientsession(hass, verify_ssl=verify),
        url=url,
        username=str(data.get("username") or ""),
        password=str(data.get("password") or ""),
        collections=tuple(str(item) for item in data.get("collections") or ()),
        verify_tls=verify,
    )


def default_adapter_for(hass: HomeAssistant) -> Callable[[Any], ContactSourceAdapter]:
    def adapter_for(subentry) -> ContactSourceAdapter:
        return build_adapter(hass, subentry.data)

    return adapter_for


def _interval(data: Any) -> int:
    value = data.get("interval_minutes", DEFAULT_INTERVAL_MINUTES)
    if isinstance(value, bool) or not isinstance(value, int):
        return DEFAULT_INTERVAL_MINUTES
    return min(max(value, MIN_INTERVAL_MINUTES), MAX_INTERVAL_MINUTES)


def address_book_signature(entry) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """Everything that decides the source set and each source's policy and connection."""
    rows = []
    for subentry in sorted(entry.subentries.values(), key=lambda item: item.subentry_id):
        if subentry.subentry_type == ADDRESS_BOOK_SUBENTRY:
            rows.append((subentry.subentry_id, tuple(sorted((k, repr(v)) for k, v in subentry.data.items()))))
    return tuple(rows)


def _connection(data: Any) -> tuple:
    """The fields that change what a sync would do. Policy edits are not among them."""
    return (
        bool(data.get("enabled", True)),
        str(data.get("url") or ""),
        str(data.get("username") or ""),
        str(data.get("password") or ""),
        tuple(str(item) for item in data.get("collections") or ()),
        bool(data.get("verify_tls", True)),
        bool(data.get("allow_http", False)),
        _interval(data),
    )


def _identity(connection: tuple) -> tuple:
    """Url, username and collections: what the persisted sync state belongs to."""
    return connection[1], connection[2], connection[4]


def _failure_text(err: BaseException) -> str:
    """Only the error kind and an HTTP status. Never a URL, a header or a message body."""
    if isinstance(err, SourceError):
        match = _HTTP_STATUS.search(str(err))
        return f"{err.kind} HTTP {match.group(1)}" if match else str(err.kind)
    if isinstance(err, TimeoutError):
        return "timeout"
    return type(err).__name__


@dataclass(eq=False, slots=True)
class _Source:
    source_id: str
    connection: tuple = field(repr=False)
    enabled: bool
    interval: timedelta
    failures: int = 0
    state: SourceState = "idle"
    last_success: datetime | None = None
    last_error: str = ""
    next_sync: datetime | None = None
    retired: bool = False
    timer: Callable[[], None] | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)


class SourceSyncManager:
    def __init__(
        self,
        hass: HomeAssistant,
        entry,
        store: ContactStore,
        adapter_for: Callable[[Any], ContactSourceAdapter],
        *,
        photos: PhotoStore | None = None,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._store = store
        self._adapter_for = adapter_for
        self._photos = photos
        self._sources: dict[str, _Source] = {}
        self._stopped = False

    # -- lifecycle ----------------------------------------------------------

    async def async_start(self) -> None:
        self._stopped = False
        await self.async_reconcile_entry(first_delay=START_DELAY)

    async def async_stop(self) -> None:
        self._stopped = True
        tasks = []
        for source in self._sources.values():
            tasks.extend(self._retire(source))
        self._sources.clear()
        await self._wait(tasks)

    async def async_reconcile(self) -> None:
        """Diff the address-book subentries against the running sources."""
        await self.async_reconcile_entry()

    async def async_reconcile_entry(self, *, first_delay: float = EDIT_DELAY) -> bool:
        """Reconcile and report whether the store changed (so the book was already rebuilt)."""
        if self._stopped:
            return False
        changed = False
        current = {
            sid: sub for sid, sub in self._entry.subentries.items() if sub.subentry_type == ADDRESS_BOOK_SUBENTRY
        }
        tasks: list[asyncio.Task[None]] = []
        for sid in [sid for sid in self._sources if sid not in current]:
            tasks.extend(self._retire(self._sources.pop(sid)))
            changed |= self._drop(sid)
        for sid, subentry in current.items():
            connection = _connection(subentry.data)
            existing = self._sources.get(sid)
            if existing is not None and existing.connection == connection:
                continue
            if existing is not None:
                tasks.extend(self._retire(existing))
            identity = _identity(connection)
            changed |= self._store.bind_partition(sid, hashlib.sha256(repr(identity).encode()).hexdigest())
            same_owner = existing is not None and _identity(existing.connection) == identity
            source = _Source(
                source_id=sid,
                connection=connection,
                enabled=connection[0],
                interval=timedelta(minutes=_interval(subentry.data)),
                last_success=existing.last_success if same_owner else None,
            )
            self._sources[sid] = source
            if source.enabled:
                self._arm(source, first_delay)
            else:
                source.state = "disabled"
                changed |= self._drop(sid)
        # A partition whose subentry is gone (removed while the entry was unloaded).
        for sid in {c.source_id for c in self._store.contacts()} - {MANUAL_SOURCE, *current}:
            changed |= self._drop(sid)
        await self._wait(tasks)
        return changed

    @staticmethod
    async def _wait(tasks: list[asyncio.Task[None]]) -> None:
        """Wait briefly for cancelled tasks. One that ignores cancellation cannot hang the caller."""
        if not tasks:
            return
        _done, pending = await asyncio.wait(tasks, timeout=CANCEL_WAIT)
        if pending:
            _LOGGER.debug("%d contact sync task(s) did not stop after cancellation", len(pending))

    def _retire(self, source: _Source) -> list[asyncio.Task[None]]:
        source.retired = True
        if source.timer is not None:
            source.timer()
            source.timer = None
        source.next_sync = None
        task, source.task = source.task, None
        if task is None or task.done():
            return []
        task.cancel()
        return [task]

    def _drop(self, source_id: str) -> bool:
        """Drop a partition. True when the store changed."""
        if self._store.contacts(source_id) or self._store.sync_state(source_id) is not None:
            self._store.drop_partition(source_id)
            return True
        return False

    # -- status -------------------------------------------------------------

    def status(self) -> dict[str, SourceStatus]:
        return {sid: self._status_of(source) for sid, source in self._sources.items()}

    def _status_of(self, source: _Source) -> SourceStatus:
        state = source.state
        if not source.enabled:
            state = "disabled"
        elif source.retired and state == "syncing":
            state = "idle"
        return SourceStatus(
            source_id=source.source_id,
            state=state,
            last_success=source.last_success,
            last_error=source.last_error,
            count=len(self._store.contacts(source.source_id)) if source.enabled else 0,
            next_sync=source.next_sync,
        )

    # -- scheduling ---------------------------------------------------------

    def _arm(self, source: _Source, delay: float) -> None:
        if source.timer is not None:
            source.timer()
        source.next_sync = dt_util.utcnow() + timedelta(seconds=delay)

        @callback
        def fire(_now: datetime) -> None:
            source.timer = None
            if not source.retired and not self._stopped:
                self._start(source)

        source.timer = async_call_later(self._hass, delay, fire)

    def _start(self, source: _Source) -> asyncio.Task[None]:
        """The source's one in-flight sync, started when none is running."""
        if source.task is not None and not source.task.done():
            return source.task
        if source.timer is not None:
            source.timer()
            source.timer = None
        source.next_sync = None
        source.task = self._entry.async_create_background_task(
            self._hass, self._sync(source), f"voip_stack contact sync {source.source_id}"
        )
        return source.task

    async def async_sync_now(self, source_id: str) -> SourceStatus:
        source = self._sources.get(source_id)
        if source is None:
            raise KeyError(source_id)
        if not source.enabled:
            return self._status_of(source)
        await asyncio.wait({self._start(source)})
        return self._status_of(source)

    # -- one sync -----------------------------------------------------------

    def _current(self, source: _Source):
        """The live subentry when this sync's result may still be applied."""
        if source.retired or self._stopped:
            return None
        subentry = self._entry.subentries.get(source.source_id)
        if subentry is None or _connection(subentry.data) != source.connection:
            return None
        return subentry

    async def _sync(self, source: _Source) -> None:
        sid = source.source_id
        source.state = "syncing"
        try:
            subentry = self._current(source)
            if subentry is None:
                return
            adapter = self._adapter_for(subentry)
            async with asyncio.timeout(SYNC_TIMEOUT):
                result = await adapter.async_fetch(self._store.sync_state(sid))
            photo_for = await self._store_photos(sid, result.upserts)
            # A removed, disabled or edited source must not be resurrected.
            if self._current(source) is None:
                _LOGGER.debug("Discarding a sync result for a source that changed meanwhile")
                return
            contacts = cards_to_contacts(
                result.upserts, source_id=sid, region=self._store.settings().home_region,
                photo_for=photo_for,
            )
            if result.full:
                self._store.replace_partition(sid, contacts, kept_uids=result.kept_uids)
            else:
                self._store.apply_delta(sid, contacts, result.removed_uids)
            self._store.set_sync_state(sid, result.state)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            if self._current(source) is None:
                return
            self._failed(source, err)
        else:
            source.failures = 0
            source.state = "idle"
            source.last_error = ""
            source.last_success = dt_util.utcnow()
            self._arm(source, source.interval.total_seconds())
        finally:
            if source.state == "syncing":
                source.state = "idle"

    async def _store_photos(
        self, source_id: str, cards: tuple[ParsedCard, ...]
    ) -> Callable[[ParsedCard], str] | None:
        """Keep the photos of changed cards; an unchanged card keeps its stored photo.

        A card is unchanged when its etag matches the stored contact's and that
        contact's photo file is still there. A photo that fails to decode leaves
        its contact without a photo; it never fails the sync.
        """
        if self._photos is None:
            return None
        cards = tuple(card for card in cards if card.photo and not card.is_group)
        if not cards:
            return None
        stored = {c.remote_uid: c for c in self._store.contacts(source_id)}
        kept = {
            id(card): stored[card.uid].photo
            for card in cards
            if card.etag and card.uid in stored and stored[card.uid].remote_etag == card.etag
            and stored[card.uid].photo
        }
        present = await self._photos.async_existing(set(kept.values())) if kept else set()
        found = {key: pid for key, pid in kept.items() if pid in present}
        todo = [card for card in cards if id(card) not in found]
        for card, pid in zip(todo, await self._photos.async_store_many([c.photo for c in todo]), strict=True):
            found[id(card)] = pid
        return lambda card: found.get(id(card), "")

    def _failed(self, source: _Source, err: BaseException) -> None:
        source.state = "error"
        source.last_error = _failure_text(err)
        delay = min(source.interval.total_seconds(), BACKOFF_BASE * 2**source.failures)
        source.failures += 1
        # No URL, header or message: only the error kind or class name.
        _LOGGER.warning("Contact source sync failed (%s); retrying in %d s", source.last_error, delay)
        self._arm(source, delay)


async def async_apply_address_book_update(hass: HomeAssistant, entry, runtime) -> None:
    """Apply an address-book subentry change in place: no reload, one rebuild."""
    signature = address_book_signature(entry)
    previous = getattr(runtime, "entry_address_book_signature", None)
    runtime.entry_address_book_signature = signature
    # Setup records the baseline; a runtime without one has nothing to diff.
    if previous is None or previous == signature:
        return
    # Update listeners start eagerly, so a caller that edits several address
    # books back to back runs this once per edit. Yield once: every call but the
    # last then sees a newer signature and leaves the work to that last call.
    await asyncio.sleep(0)
    if address_book_signature(entry) != signature:
        return
    manager = getattr(runtime, "contact_sync", None)
    # Dropping a partition notifies the store, which rebuilds the book itself.
    rebuilt = await manager.async_reconcile_entry() if manager is not None else False
    if not rebuilt and getattr(runtime, "contacts", None) is not None:
        from . import runtime as contacts_runtime

        contacts_runtime.async_rebuild_contacts(hass, entry, runtime)
