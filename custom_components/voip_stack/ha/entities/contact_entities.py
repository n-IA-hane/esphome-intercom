# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Show the shared phonebook as Home Assistant devices.

Contacts stay in the contact store, the only place where they are saved. A
person with a SIP account gets the entities on that account's device. Everyone
else gets a device under the optional second configuration entry, which can be
removed at any time without touching a contact. Only what the shared phonebook
publishes is shown: no private number, hidden contact or restricted contact.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from itertools import islice
import logging
from typing import Any, NamedTuple
from types import SimpleNamespace

from homeassistant.components.image import ImageEntity
from homeassistant.components.select import SelectEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY, ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, discovery_flow, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity
from homeassistant.util import dt as dt_util

from ...pbx.contacts.model import MANUAL_SOURCE, Contact
from ...pbx.contacts.numbers import dialable
from ...pbx.plan.feature_address import PersonRoute
from ..configuration.account_records import is_sip_account, name_calls
from ..configuration.const import DOMAIN
from ..configuration.device_identifiers import CONTACT_PREFIX, contact_device_key
from ..configuration.entry import CONTACTS_KIND, config_entry, is_contacts_entry
from ..contacts.projection import number_labels, publishable_target, remote_dial_target
from ..contacts.quick import card_key, number_key
from ..contacts.websocket import delete_contacts
from ..runtime.entry import runtime_data
from ..runtime.errors import service_error
from ..runtime.phonebook import CONTACTS_UPDATED
from ..services.contact_update import device_contact, require_manual, update_contact
from ..web.authorization import async_require_service_admin
from .endpoint_device import endpoint_device_info

_LOGGER = logging.getLogger(__name__)

CONTACT_MODEL = "Phonebook contact"
CONTACT_PLATFORMS = [Platform.IMAGE, Platform.SELECT, Platform.SENSOR]
CHANGED_TOGETHER = 50


class Person(NamedTuple):
    """One shared contact and the account device that shows it, if any."""

    key: str
    owner: Contact
    public: Contact
    subentry_id: str
    default: tuple[str, str]


@dataclass(frozen=True, slots=True)
class Row:
    """What one entity shows. The first fields identify it, the others may change."""

    platform: Platform
    unique_id: str
    subentry_id: str
    translation_key: str
    position: int = 1
    value: str = field(default="", compare=False)
    choices: dict[str, str] = field(default_factory=dict, compare=False)
    number: str = field(default="", compare=False)
    person: Person | None = field(default=None, compare=False)


def shared_people(hass: HomeAssistant) -> list[Person] | None:
    """Everyone the shared phonebook lists, or None while it is not available."""
    entry, runtime = config_entry(hass), runtime_data(hass)
    if entry is None:
        return []
    directory = getattr(runtime, "directory", None)
    if directory is None or directory.closed or directory.contact_book is None or not runtime.contacts.manual_readable:
        return None
    people = []
    for owner, public in directory.contact_book.listed_contacts(""):
        target = remote_dial_target(public) if owner.source_id == MANUAL_SOURCE else publishable_target(public)
        if target and (any(target) or public.extension):
            people.append(Person(CONTACT_PREFIX + card_key(owner), owner, public, _shown_on(entry, owner),
                                 name_calls(entry, owner, public)))
    return people


def _shown_on(entry: ConfigEntry, owner: Contact) -> str:
    """The first linked account. Disabling it changes which phone rings, not where the person is shown."""
    return next((link.subentry_id for link in owner.account_links if link.entry_id == entry.entry_id
                 and (row := entry.subentries.get(link.subentry_id)) is not None and is_sip_account(row)), "")


def person_rows(person: Person) -> Iterator[Row]:
    """The photo, every public number, the email address and what the name alone calls."""
    owner, account = person.owner, person.subentry_id
    listed, seen = number_labels(person.public), Counter()
    choices = {PersonRoute.EXTENSION.value: PersonRoute.EXTENSION.value} if account else {}
    chosen, called = person.default
    for number in owner.numbers:
        value = dialable(number.raw)
        if number.private or listed.pop(value, None) is None:
            continue
        kind = PersonRoute.of(number.label).value
        seen[kind] += 1
        option = kind if seen[kind] == 1 else f"{kind}_{seen[kind]}"
        choices[option] = value
        if (kind, value) == person.default:
            chosen = option
        yield Row(Platform.SENSOR, CONTACT_PREFIX + number_key(owner, number), account,
                  "contact_" + kind, seen[kind], value, person=person)
    if owner.email:
        yield Row(Platform.SENSOR, person.key + ".email", account, "contact_email", value=owner.email, person=person)
    if owner.photo:
        yield Row(Platform.IMAGE, person.key + ".photo", account, "contact_photo", value=owner.photo, person=person)
    if chosen in choices:
        yield Row(Platform.SELECT, person.key + ".default", account, "contact_default", value=chosen,
                  choices=choices, number=called, person=person)


class ContactEntities:
    """Keep the devices and entities of one configuration entry equal to the phonebook."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass, self.entry = hass, entry
        self.standalone = is_contacts_entry(entry)
        self._add: dict[str, Any] = {}
        self._live: dict[str, ContactEntity] = {}
        self._stale: list[tuple[Any, Any, Any]] = []
        self._missing: dict[str, Row] = {}
        self._working = False
        self._accounts: dict[str, DeviceInfo] = {}
        self._shown: tuple | None = None

    @callback
    def attach(self, platform: str, add) -> None:
        self._add[platform] = add

    @callback
    def start(self) -> None:
        self.entry.async_on_unload(async_dispatcher_connect(self.hass, CONTACTS_UPDATED, self.sync))
        if self.standalone:
            self.entry.async_on_unload(self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._renamed))
        self.sync()

    def _inputs(self) -> tuple:
        """Everything that can change a row. The contact book is replaced on every change."""
        entry, runtime = config_entry(self.hass), runtime_data(self.hass)
        accounts = () if entry is None else tuple(
            (row.subentry_id, row.data.get("username"), row.data.get("extension"), row.data.get("enabled", True))
            for row in entry.subentries.values())
        return getattr(getattr(runtime, "directory", None), "contact_book", None), accounts

    @property
    def _unloading(self) -> bool:
        """The platforms close before the listeners do. Nothing can be added in between."""
        return self.entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS

    @callback
    def sync(self) -> None:
        inputs = self._inputs()
        if self._unloading or (self._shown is not None and self._shown[0] is inputs[0] and self._shown[1] == inputs[1]):
            return
        if (everyone := shared_people(self.hass)) is None:
            return  # The PBX is loading. What is shown stays until its phonebook is ready.
        people = [person for person in everyone if bool(person.subentry_id) is not self.standalone]
        self._stale = []
        if self.standalone:
            self._sync_devices(people)
        else:
            self._accounts = self._account_devices(people)
        ready = [person for person in people if self.standalone or person.subentry_id in self._accounts]
        # An account can be configured before its phone is ready. Its rebuild must not be skipped.
        self._shown = inputs if len(ready) == len(people) else None
        wanted = {row.unique_id: row for person in ready for row in person_rows(person)}
        self._forget_stale(wanted)
        self._missing = {}
        for unique_id, row in wanted.items():
            if (live := self._live.get(unique_id)) is not None:
                live.refresh(row)
            else:
                self._missing[unique_id] = row
        if (self._stale or self._missing) and not self._working:
            self.entry.async_create_task(self.hass, self._work(), "contact entities")
        if not self.standalone and len(people) < len(everyone):
            self._offer_devices()

    async def _work(self) -> None:
        """Remove and add a few at a time, so that a large phonebook never holds up a call."""
        self._working = True
        try:
            while (self._stale or self._missing) and not self._unloading:
                if self._stale:
                    for registry, remove, record in self._stale[:CHANGED_TOGETHER]:
                        # The other entry can have taken over the same entity ID in the meantime.
                        current = registry.async_get(record.id)
                        if current is not None and current.config_entry_id == record.config_entry_id:
                            remove(getattr(current, "entity_id", current.id))
                    del self._stale[:CHANGED_TOGETHER]
                else:
                    await self._add_missing(list(islice(self._missing, CHANGED_TOGETHER)))
                await asyncio.sleep(0)
        finally:
            self._working = False

    async def _add_missing(self, unique_ids: list[str]) -> None:
        photos = getattr(runtime_data(self.hass), "contact_photos", None)
        pictures = {row.value for unique_id in unique_ids if (row := self._missing[unique_id]).platform is Platform.IMAGE}
        saved = await photos.async_stored_at(pictures) if photos and pictures else dict.fromkeys(pictures)
        added: dict[tuple[str, str], list[ContactEntity]] = {}
        for unique_id in unique_ids:
            # The phonebook can change while the photo files are read.
            row = self._missing.get(unique_id)
            if row is None or self._stale or self._unloading or (row.platform is Platform.IMAGE and row.value not in saved):
                continue
            del self._missing[unique_id]
            entity = self._live[unique_id] = _ENTITIES[row.platform](self.hass, row, self._device(row.person))
            if isinstance(entity, ContactPhoto):
                entity.saved_at(saved[row.value])
            added.setdefault((row.platform, row.subentry_id), []).append(entity)
        for (platform, subentry_id), entities in added.items():
            self._add[platform](entities, config_subentry_id=subentry_id or None)

    def _forget_stale(self, wanted: dict[str, Row]) -> None:
        """Drop what the phonebook no longer has, and rows that must be created again elsewhere."""
        registry = er.async_get(self.hass)
        for record in er.async_entries_for_config_entry(registry, self.entry.entry_id):
            if not record.unique_id.startswith(CONTACT_PREFIX):
                continue
            row, live = wanted.get(record.unique_id), self._live.get(record.unique_id)
            if row is None or (live is not None and live.row != row):
                self._stale.append((registry, registry.async_remove, record))
        for unique_id, live in tuple(self._live.items()):
            if wanted.get(unique_id) != live.row:
                # Its record may be gone already: the user removed it, or it went with a deleted account.
                del self._live[unique_id]
        for unique_id in wanted.keys() - self._live.keys():
            # Linking moves a person between the two entries. HA remembers the entity IDs.
            entity_id = registry.async_get_entity_id(wanted[unique_id].platform, DOMAIN, unique_id)
            if entity_id and (record := registry.async_get(entity_id)).config_entry_id != self.entry.entry_id:
                self._stale.append((registry, registry.async_remove, record))

    def _account_devices(self, people: list[Person]) -> dict[str, DeviceInfo]:
        endpoints = runtime_data(self.hass).endpoints
        wanted = {person.subentry_id for person in people}
        return {subentry_id: info for endpoint_id, subentry_id in endpoints.subentry_ids.items()
                if subentry_id in wanted and (endpoint := endpoints.get(endpoint_id)) is not None
                and (info := endpoint_device_info(endpoint)) is not None}

    def _device(self, person: Person) -> DeviceInfo:
        """Home Assistant creates the device together with its first entity."""
        if not self.standalone:
            return self._accounts[person.subentry_id]
        return DeviceInfo(identifiers={(DOMAIN, person.key)}, name=person.owner.display_name(),
                          manufacturer="VoIP Stack", model=CONTACT_MODEL, entry_type=dr.DeviceEntryType.SERVICE)

    def _sync_devices(self, people: list[Person]) -> None:
        registry, names = dr.async_get(self.hass), {person.key: person.owner.display_name() for person in people}
        for device in dr.async_entries_for_config_entry(registry, self.entry.entry_id):
            if (name := names.get(CONTACT_PREFIX + contact_device_key(device))) is None:
                self._stale.append((registry, registry.async_remove_device, device))
            elif name != device.name:
                registry.async_update_device(device.id, name=name)

    def _offer_devices(self) -> None:
        """Propose the second entry once. Home Assistant remembers an ignored proposal."""
        if not any(entry.unique_id == CONTACTS_KIND for entry in self.hass.config_entries.async_entries(DOMAIN)):
            discovery_flow.async_create_flow(self.hass, DOMAIN, {"source": SOURCE_INTEGRATION_DISCOVERY},
                                             {"kind": CONTACTS_KIND})

    @callback
    def _renamed(self, event: Event) -> None:
        """A device renamed in Home Assistant renames the contact, so the shown name can be called."""
        if event.data["action"] != "update" or "name_by_user" not in event.data["changes"]:
            return
        registry = dr.async_get(self.hass)
        device = registry.async_get(event.data["device_id"])
        if device is None or not device.name_by_user:
            return
        contact = device_contact(self.hass, device)
        if contact is None or contact.source_id != MANUAL_SOURCE:
            return
        try:
            update_contact(self.hass, config_entry(self.hass), runtime_data(self.hass), contact,
                           {"name": device.name_by_user})
        except HomeAssistantError as err:
            _LOGGER.warning("The contact %s keeps its name: %s", contact.display_name(), err)
        registry.async_update_device(device.id, name_by_user=None)


@callback
def attach_contact_entities(entry: ConfigEntry, platform: Platform, add) -> bool:
    """Give a platform to the entry's owner. True when the entry has no other entities."""
    runtime, standalone = getattr(entry, "runtime_data", None), is_contacts_entry(entry)
    owner = runtime if standalone else getattr(runtime, "entity_managers", {}).get("contacts")
    if owner is not None:
        owner.attach(platform, add)
    return standalone


async def async_setup_contacts_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    entry.runtime_data = ContactEntities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, CONTACT_PLATFORMS)
    entry.runtime_data.start()
    return True


async def async_remove_contact_device(hass: HomeAssistant, device) -> bool:
    """Deleting the device deletes the contact, as in the Contacts panel."""
    if shared_people(hass) is None:
        raise service_error("The phonebook is not available", "phonebook_unavailable")
    contact = device_contact(hass, device)
    if contact is None:
        return True
    require_manual(contact)
    delete_contacts(hass, config_entry(hass), runtime_data(hass), [contact.id])
    return True


class ContactEntity(Entity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, row: Row, device: DeviceInfo) -> None:
        self._attr_unique_id = row.unique_id
        self._attr_device_info = device
        self._attr_translation_key = row.translation_key
        if row.position > 1:
            self._attr_translation_key += "_more"
            self._attr_translation_placeholders = {"position": str(row.position)}
        self.row = row
        self.show(row)

    def show(self, row: Row) -> None:
        raise NotImplementedError

    @callback
    def refresh(self, row: Row) -> None:
        changed = (row.value, row.choices, row.number) != (self.row.value, self.row.choices, self.row.number)
        self.row = row
        if changed:
            self.show(row)
            if self.hass is not None:
                self.async_write_ha_state()


class ContactSensor(ContactEntity, SensorEntity):
    """A number or an email address."""

    def show(self, row: Row) -> None:
        self._attr_native_value = row.value


class ContactDefaultSelect(ContactEntity, SelectEntity):
    """What the name alone calls: the state is the type and ``number`` the exact address."""

    def show(self, row: Row) -> None:
        self._attr_options = list(row.choices)
        self._attr_current_option = row.value
        self._attr_extra_state_attributes = {"number": row.number}

    async def async_select_option(self, option: str) -> None:
        await async_require_service_admin(self.hass, SimpleNamespace(context=self._context))
        runtime, owner = runtime_data(self.hass), self.row.person.owner
        # The phonebook row carries a borrowed photo. Only the stored contact can be saved again.
        contact = runtime.contacts.manual_contact(owner.id) if owner.source_id == MANUAL_SOURCE else owner
        update_contact(self.hass, config_entry(self.hass), runtime, contact,
                       {"default_number": self.row.choices[option]})


class ContactPhoto(ContactEntity, ImageEntity):
    _attr_content_type = "image/jpeg"

    def __init__(self, hass: HomeAssistant, row: Row, device: DeviceInfo) -> None:
        ImageEntity.__init__(self, hass)
        ContactEntity.__init__(self, hass, row, device)

    def show(self, row: Row) -> None:
        self._attr_image_last_updated = dt_util.utcnow()

    def saved_at(self, saved: datetime | None) -> None:
        """The file time keeps the state unchanged across restarts."""
        self._attr_image_last_updated = saved

    async def async_image(self) -> bytes | None:
        photos = getattr(runtime_data(self.hass), "contact_photos", None)
        return await photos.async_read(self.row.value) if photos is not None else None


_ENTITIES = {Platform.IMAGE: ContactPhoto, Platform.SELECT: ContactDefaultSelect, Platform.SENSOR: ContactSensor}
