# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Entry-owned directory refresh and Home Assistant presentation."""

from ...core.legacy_identifiers import LEGACY_ACCOUNT_CARD_MODE

import asyncio
import contextlib
import logging

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from ..runtime.esphome_inventory import entity_role
from ..directory.directory_runtime import async_refresh_directory as refresh_directory_entries
from ..runtime.phonebook import CONTACTS_UPDATED, PHONEBOOK_UPDATED
from ..runtime.ports import PhonebookRuntimePort
from ..presentation.phonebook_runtime import format_entry_unified
from ..presentation.phonebook_references import visible_references
from ...pbx.plan.roster import dump_roster_json
from ..runtime.entry import runtime_data

_LOGGER = logging.getLogger(__name__)


def _is_camera_projection_entity(entity: object) -> bool:
    return getattr(entity, "platform", None) == "esphome" and entity_role(entity) == "camera"


def entry_phonebook(hass, runtime) -> PhonebookRuntimePort:
    """Return the coordinator owned by this exact config-entry runtime."""
    if runtime.phonebook is None:
        runtime.phonebook = PhonebookCoordinator(hass, runtime)
    return runtime.phonebook


class PhonebookCoordinator(PhonebookRuntimePort):
    """Track inputs and deliver only a committed entry-owned directory."""

    def __init__(self, hass: HomeAssistant, runtime) -> None:
        self.hass = hass
        self.runtime = runtime
        self.phonebook = ""
        self.roster_json = dump_roster_json([])
        self.account_directory = ""
        self.count = 0
        self._name_conflicts: tuple[str, ...] | None = None
        self._tracked_entities: set[str] = set()
        self._unsub_registry = None
        self._recompute_task: asyncio.Task | None = None
        self._recompute_requested = False
        self.closed = False

    def _current(self) -> bool:
        return not self.closed and runtime_data(self.hass) is self.runtime and self.runtime.phonebook is self

    async def async_start(self) -> None:
        """Attach to HA once and build the initial view before platforms start."""
        if self.closed or self._unsub_registry is not None:
            return
        self._unsub_registry = self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed)
        try:
            self._refresh_camera_entities(initial=True)
            await self.async_refresh()
        except BaseException:
            await self.async_close()
            raise

    @callback
    def _registry_changed(self, event) -> None:
        if not self._current():
            return
        entity_id = event.data.get("entity_id") or ""
        entity = er.async_get(self.hass).async_get(entity_id)
        if entity_id.startswith("person."):
            from ..configuration.account_records import update_person_references
            from ..configuration.entry import config_entry

            old_id = event.data.get("old_entity_id") or ""
            if entry := config_entry(self.hass):
                if event.data.get("action") == "update" and old_id.startswith("person.") and entity:
                    previous, replacement = old_id, entity_id
                elif event.data.get("action") == "remove" and entity is None:
                    previous, replacement = entity_id, None
                else:
                    return
                update_person_references(self.hass, entry, previous, replacement)
                if self.runtime.contacts is not None:
                    self.runtime.contacts.update_person_references(previous, replacement)
            return
        if (_is_camera_projection_entity(entity) or entity_id in self._tracked_entities
                or event.data.get("old_entity_id") in self._tracked_entities):
            self._refresh_camera_entities()
            self._schedule_recompute()

    @callback
    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._recompute_task is not None and self.runtime.phonebook is self and self.runtime.directory is not None:
            self.runtime.directory.begin_refresh()
        if self._unsub_registry is not None:
            self._unsub_registry()
            self._unsub_registry = None
        self._recompute_requested = False
        if self._recompute_task is not None:
            self._recompute_task.cancel()

    async def async_close(self) -> None:
        self.close()
        if self._recompute_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._recompute_task

    @callback
    def request_refresh(self) -> None:
        """Coalesce a committed account change without delaying SIP replies."""
        self._schedule_recompute()

    def _schedule_recompute(self) -> None:
        if not self._current():
            return
        self._recompute_requested = True
        if self._recompute_task is None or self._recompute_task.done():
            self._recompute_task = self.hass.async_create_task(self._drain_recomputes())

    async def _drain_recomputes(self) -> None:
        try:
            while self._current() and self._recompute_requested:
                self._recompute_requested = False
                await self._recompute()
        finally:
            self._recompute_task = None
            if self._recompute_requested:
                self._schedule_recompute()

    async def async_refresh(self, *, deliver=False) -> None:
        if not self._current():
            return
        self._schedule_recompute()
        if self._recompute_task is not None:
            await asyncio.shield(self._recompute_task)
        if deliver and self._current() and self.runtime.phone_provisioning is not None:
            self.runtime.phone_provisioning.schedule()

    @callback
    def _refresh_camera_entities(self, initial=False) -> bool:
        entity_registry = er.async_get(self.hass)
        new_set = {
            e.entity_id
            for e in entity_registry.entities.values()
            if _is_camera_projection_entity(e)
        }
        if new_set == self._tracked_entities and not initial:
            return False
        self._tracked_entities = new_set

        return True

    async def _recompute(self) -> None:
        compact_rows = []

        def prepare_peers(live_peers):
            peers = live_peers
            compact_rows.extend(format_entry_unified(peer) for peer in peers)
            return peers

        rows = await refresh_directory_entries(self.hass, prepare_peers=prepare_peers)
        if not self._current():
            return
        if rows is None:
            # A concurrent directory refresh won. Re-read its current inputs
            # before publishing the legacy projection or attempting delivery.
            if self.runtime.directory is not None and not self.runtime.directory.closed:
                self._recompute_requested = True
            return
        from ..diagnostics.configuration_issues import async_sync_extension_issues

        async_sync_extension_issues(self.hass, rows)
        self._report_name_conflicts(rows)
        phonebook = ",".join(compact_rows)
        published = self._published_rows(rows)
        directory = self.runtime.directory
        book = directory.contact_book if directory is not None else None
        scoped = any(row.visible_to or row.addressing.managed_account for row in rows) or (book is not None and book.has_personal_contacts())
        self.account_directory = f"{directory.generation}:{directory.contact_generation}" if scoped else ""
        roster_json = dump_roster_json(published, account_directory=self.account_directory)
        changed = self.phonebook != phonebook or self.roster_json != roster_json
        if changed:
            self.phonebook, self.roster_json, self.count = phonebook, roster_json, len(published)
            from ..presentation.action_descriptions import async_update_phone_service_selectors

            await async_update_phone_service_selectors(self.hass, self.runtime.directory)
            if not self._current():
                return
            async_dispatcher_send(self.hass, PHONEBOOK_UPDATED, self)
            phones = getattr(self.runtime, "physical_phones", None)
            if (update := getattr(phones, "quick_contacts_changed", None)):
                update()
        if changed and self._current() and self.runtime.phone_provisioning is not None:
            # Deliver LDAP configuration/refresh commands, never directory rows.
            self.runtime.phone_provisioning.schedule()
        async_dispatcher_send(self.hass, CONTACTS_UPDATED)

    def _published_rows(self, rows):
        """The shared set only: what handsets see is what dashboard cards see.

        Hidden manual contacts and caller-ID-only remote contacts stay out of
        the sensor. Any HA user can read sensor state, so a personal address
        book must not leak into it.
        """
        from ...pbx.plan.roster import parse_roster_json
        from ..contacts.projection import publishable_target, remote_roster_entry
        from ...pbx.contacts.model import MANUAL_SOURCE

        published = [row for row in rows if not row.visible_to and row.metadata.get("directory_shared", True)]
        directory = self.runtime.directory
        book = directory.contact_book if directory is not None else None
        if book is not None:
            for contact in book.shared():
                if contact.source_id == MANUAL_SOURCE or not (target := publishable_target(contact)):
                    continue
                try:
                    # One entry at a time: a bad remote contact must never stop the sensor.
                    published.extend(parse_roster_json([remote_roster_entry(contact, target)]))
                except ValueError:  # RosterError
                    _LOGGER.debug("Skipping a remote contact the roster cannot hold")
        from ..configuration.voicemail_config import mailbox_codes
        return visible_references(published, rows, book, codes=mailbox_codes(self.hass))

    @callback
    def _report_name_conflicts(self, entries) -> None:
        """Explain ambiguous dial aliases without forbidding shared labels."""
        from ...pbx.plan.roster import RosterError, find_entry
        from ...pbx.account.identity import normalize_roster_key

        entries = tuple(entry for entry in entries if entry.enabled)
        names = {}
        for entry in entries:
            key = normalize_roster_key(entry.display_name)
            if key:
                names.setdefault(key, []).append(entry)
        conflicts = []
        for matches in names.values():
            if len(matches) < 2:
                continue
            ambiguous = []
            for label in sorted({entry.display_name for entry in matches}):
                try:
                    find_entry(entries, label)
                except RosterError:
                    ambiguous.append(label)
            # A public group/service name or account login can take precedence
            # over a presentation alias. Use the real resolver's decision.
            if not ambiguous:
                continue
            destinations = []
            for entry in matches:
                metadata = entry.metadata or {}
                kind = (
                    "Assist pipeline" if metadata.get("virtual_endpoint") == "assist_pipeline"
                    else "browser phone" if metadata.get("endpoint_kind") == "browser"
                    else "group" if metadata.get("group_type")
                    else "phone/contact"
                )
                username = (f", username {entry.id}" if metadata.get("endpoint_kind") in
                            {"sip_account", "esphome", "browser", LEGACY_ACCOUNT_CARD_MODE} else "")
                extension = f", extension {entry.extension}" if entry.extension else ""
                destinations.append(f"{entry.display_name} ({kind}{username}{extension})")
            conflicts.append(f"{', '.join(ambiguous)}: " + "; ".join(sorted(destinations)))
        current = tuple(sorted(conflicts))
        if current == self._name_conflicts:
            return
        self._name_conflicts = current
        notification_id = "voip_stack_duplicate_phonebook_names"
        if not current:
            persistent_notification.async_dismiss(self.hass, notification_id)
            return
        message = (
            "Phones may share a display name. The following names are ambiguous "
            "when dialed without a username or extension:\n\n"
            + "\n".join(f"- {conflict}" for conflict in current)
            + "\n\nUse the configured username or extension to select the intended "
            "destination. Renaming its display label is optional."
        )
        _LOGGER.warning("Ambiguous VoIP dial names: %s. Use a username or extension.",
                      " | ".join(current))
        persistent_notification.async_create(
            self.hass, message, title="VoIP Stack: ambiguous dial names",
            notification_id=notification_id,
        )
