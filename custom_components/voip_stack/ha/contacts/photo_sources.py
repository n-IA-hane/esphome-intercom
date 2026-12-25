# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Resolve optional local pictures into the existing per-entry JPEG store."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
import os
from pathlib import Path
import re
from urllib.parse import unquote

from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval

from ...pbx.contacts.model import MANUAL_SOURCE
from ...pbx.contacts.numbers import dialable

_UPLOADED = re.compile(r"/api/image/serve/([0-9a-f]{32})/(?:original|\d+x\d+)")
_TYPES = {".jpg", ".jpeg", ".png", ".webp"}


@dataclass(frozen=True, slots=True)
class _Target:
    person: str
    picture: str
    aliases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Resolved:
    pid: str
    from_person: bool


def _aliases(name, numbers):
    numbers = (dialable(str(number)) for number in numbers if re.fullmatch(r"[+0-9() .#*-]+", str(number)))
    return tuple(dict.fromkeys(value for value in (*numbers, str(name).strip().casefold()) if value))


async def _person_file(hass, picture: str) -> Path | None:
    """Resolve HA upload ids through its media source. Never fetch a URL."""
    if match := _UPLOADED.fullmatch(picture):
        from homeassistant.components import media_source

        try:
            media = await media_source.async_resolve_media(hass, f"media-source://image_upload/{match[1]}", None)
        except (HomeAssistantError, KeyError, ValueError, OSError, RuntimeError):
            return None
        if media.path is not None and media.mime_type.startswith("image/"):
            return Path(media.path)
    if picture.startswith("/local/"):
        parts = unquote(picture[7:].partition("?")[0]).split("/")
        if all(part and not part.startswith(".") and "\\" not in part and "\0" not in part for part in parts):
            return Path(hass.config.path("www", *parts))
    return None


def _folder_files(folder: Path | None, targets) -> dict[str, Path | None]:
    """Index immediate children only. Two files with the same stem are ambiguous."""
    files: dict[str, Path | None] = {}
    if folder is None:
        return files
    wanted = {name for row in targets.values() for name in row.aliases}
    try:
        if folder.resolve(strict=True) != folder.absolute():
            return files
        with os.scandir(folder) as entries:
            for item in entries:
                path = Path(item.path)
                key = path.stem.casefold()
                if key in wanted and path.suffix.casefold() in _TYPES and item.is_file(follow_symlinks=False):
                    files[key] = None if key in files else path
    except (OSError, RuntimeError):
        return {}
    return files


class ContactPhotoSources:
    """One refresh owner per entry. A newer edit supersedes an unfinished read."""

    def __init__(self, hass, entry, runtime, accounts):
        self.hass, self.entry, self.accounts = hass, entry, accounts
        self.store, self.photos = runtime.contacts, runtime.contact_photos
        self._targets = {}
        self._folder = ""
        self._people = set()
        self._unwatch = self._interval = self._task = None
        self._cache = {}
        self._resolved = {}
        self._revision = 0
        self._closed = False

    @callback
    def attach(self):
        self.photos.sources = self
        self._unsubscribe = self.store.subscribe(self.refresh)
        self._unlisten = self.entry.add_update_listener(self._entry_changed)
        self.entry.async_on_unload(self.close)
        self.refresh()

    async def _entry_changed(self, _hass, _entry):
        self.refresh()

    @callback
    def _person_changed(self, _event):
        self.refresh()

    @callback
    def _scan(self, _now):
        # A long initial import must be able to finish before the next scan.
        if self._task is None:
            self.refresh(force=True)

    def origin(self, key):
        photo = self._resolved.get(key)
        return ("person" if photo.from_person else "folder") if photo else ""

    def sip_person_photo(self, endpoint_id: str) -> str:
        """Only the current SIP account's explicit person can supply a call icon."""
        key = ("sip_account", endpoint_id)
        photo = self._resolved.get(key)
        if self._closed or photo is None or not photo.from_person:
            return ""
        target = self._targets[key]
        # A call can arrive before an account or state change listener runs.
        if not any(identity == endpoint_id and data.get("enabled", True) and data.get("person") == target.person
                   for identity, data in self.accounts()):
            return ""
        state = self.hass.states.get(target.person)
        if state is None or state.attributes.get("entity_picture") != target.picture:
            return ""
        return photo.pid

    def _publish(self, resolved):
        self._resolved = resolved
        self.store.set_fallback_photos({key: value.pid for key, value in resolved.items()})

    def _snapshot(self, folder):
        rows = {}
        counts = Counter()

        def add(key, person, name, numbers, explicit=False):
            aliases = _aliases(name, numbers) if folder else ()
            counts.update(aliases)
            if not isinstance(person, str) or not re.fullmatch(r"person\.[a-z0-9_]+", person):
                person = ""
            if explicit or not (person or aliases):
                return
            state = self.hass.states.get(person) if person else None
            picture = state.attributes.get("entity_picture") if state is not None else ""
            local = isinstance(picture, str) and picture.startswith(("/api/image/serve/", "/local/"))
            rows[key] = _Target(person, picture if local else "", aliases)

        # Include explicit photos in the ambiguity check. A name must identify
        # just one row across the directory, even when only one needs a fallback.
        for contact in self.store.contacts(None if folder else MANUAL_SOURCE):
            person = self.store.person_for(contact.id) if contact.source_id == MANUAL_SOURCE else ""
            if not folder and not person:
                continue
            preferred = contact.preferred_number()
            add((contact.source_id, contact.id), person, contact.display_name(),
                (contact.extension, preferred.raw if preferred else "", *(n.raw for n in contact.numbers)), contact.photo)
        for identity, data in self.accounts():
            if data.get("enabled", True):
                add(("sip_account", identity), data.get("person") or "", data.get("name") or "",
                    (data.get("extension") or "", data.get("username") or ""))
        return {key: _Target(row.person, row.picture, tuple(a for a in row.aliases if counts[a] == 1))
                for key, row in rows.items()}

    @callback
    def refresh(self, *, force=False):
        if self._closed:
            return
        folder = self.store.settings().photo_folder
        targets = self._snapshot(folder)
        if not force and targets == self._targets and folder == self._folder:
            return
        people = {row.person for row in targets.values() if row.person}
        if people != self._people:
            if self._unwatch is not None:
                self._unwatch()
            self._unwatch = async_track_state_change_event(self.hass, people, self._person_changed) if people else None
            self._people = people
        if targets and self._interval is None:
            self._interval = async_track_time_interval(self.hass, self._scan, timedelta(minutes=1))
        elif not targets and self._interval is not None:
            self._interval()
            self._interval = None
        self._revision += 1
        # Revoke changed associations before any asynchronous work.
        retained = {}
        for key, photo in self._resolved.items():
            old, new = self._targets[key], targets.get(key)
            if new is None:
                continue
            if photo.from_person:
                if old.person == new.person and old.picture == new.picture:
                    retained[key] = photo
            elif folder == self._folder and old == new:
                retained[key] = photo
        self._targets, self._folder = targets, folder
        self._publish(retained)
        if not targets:
            self._cache = {}
        if targets and self._task is None:
            self._task = self.entry.async_create_task(
                self.hass, self._run(), "voip_stack contact photo sources", eager_start=False)

    def _resolve(self, targets, folder, paths, revision):
        files = _folder_files(folder, targets)
        cache, resolved = {}, {}
        for key, row in targets.items():
            if self._closed or revision != self._revision:
                break
            candidates = (paths.get(row.picture), *(files.get(name) for name in row.aliases))
            for index, path in enumerate(candidates):
                if path is None:
                    continue
                if path not in cache:
                    cache[path] = self.photos.store_local(path, self._cache.get(path))
                if pid := cache[path][1]:
                    resolved[key] = _Resolved(pid, from_person=index == 0)
                    break
        return cache, resolved

    async def _run(self):
        try:
            while not self._closed and self._targets:
                revision, targets = self._revision, self._targets
                folder = Path(self.hass.config.path("voip_stack", self._folder)) if self._folder else None
                paths = {picture: await _person_file(self.hass, picture)
                         for picture in {t.picture for t in targets.values() if t.picture}}
                if self._closed or revision != self._revision:
                    continue
                cache, resolved = await self.hass.async_add_executor_job(self._resolve, targets, folder, paths, revision)
                if cache != self._cache and self.photos.on_write is not None:
                    self.photos.on_write()
                if self._closed or revision != self._revision:
                    continue
                self._cache = cache
                self._publish(resolved)
                break
        finally:
            self._task = None

    async def wait(self):
        if self._task is not None:
            await asyncio.shield(self._task)

    async def close(self):
        if self._closed:
            return
        self._closed = True
        self.photos.sources = None
        self._unsubscribe()
        self._unlisten()
        for cancel in (self._unwatch, self._interval):
            if cancel is not None:
                cancel()
        await self.wait()
