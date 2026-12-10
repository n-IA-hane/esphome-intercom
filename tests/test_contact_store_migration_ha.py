"""Address-book contacts move into the contact store; device contacts stay subentries."""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigSubentry
from pytest_homeassistant.common import MockConfigEntry

from .support.ha_frontend import prepare_frontend_dependency
from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_managed_phones_ha import phone_lab as phone_lab

pytestmark = pytest.mark.ha

PIZZA_NUMBER = "+12025550123"


def contact_row(contact_id, name, **fields):
    return {"id": contact_id, "name": name, "extension": "", "address": "", "sip_uri": "",
            "number": "", "port": 0, "enabled": True, "ha_bridge": False, "metadata": {}, **fields}


def add_contact_subentry(hass, entry, data):
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="contact", title=data["name"], unique_id="contact:" + data["id"], data=data))


def populate(hass, entry):
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data

    # add_contact has always stored its default conference_ring flag in metadata.
    add_contact_subentry(hass, entry, contact_row(
        "Pizza", "Pizza", number=PIZZA_NUMBER, metadata={"conference_ring": False}))
    add_contact_subentry(hass, entry, contact_row(
        "Doorbell", "Doorbell", sip_uri="sip:8001@192.0.2.20", metadata={"sip_profile": "dahua"}))
    add_contact_subentry(hass, entry, contact_row(
        "Auto", "Auto", ha_bridge=True,
        metadata={"virtual_endpoint": "automation", "automation_timeout": 30}))
    group = normalize_group_data({"kind": "ring", "name": "Reception", "members": ["Pizza"]})
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="group", title="Reception", unique_id="group:" + group["group_id"], data=group))


def contact_titles(entry):
    return {row.title for row in entry.subentries.values() if row.subentry_type == "contact"}


async def stored_ids(hass, entry):
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    store = ContactStore(hass, entry.entry_id)
    await store.async_load()
    return [contact.id for contact in store.contacts(MANUAL_SOURCE)]


@pytest.fixture
def legacy_entry(hass):
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config

    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({}),
                            version=7, minor_version=7)
    entry.add_to_hass(hass)
    populate(hass, entry)
    return entry


@pytest.fixture
async def lab(phone_lab, monkeypatch):
    """The phone lab with a loaded contact store attached to its runtime."""
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.ha.services import phonebook_services, services

    hass = phone_lab.hass
    store = ContactStore(hass, phone_lab.entry.entry_id)
    await store.async_load()
    phone_lab.runtime.contacts = store
    phone_lab.store = store
    phone_lab.refresh = AsyncMock()
    monkeypatch.setattr(phonebook_services, "_runtime_route_mappings", lambda _: [])
    await services.async_register_services(
        hass, phonebook_services.build_phonebook_service_handlers(phone_lab.refresh))
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(hass)
    return phone_lab


def manual_ids(lab):
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    return [contact.id for contact in lab.store.contacts(MANUAL_SOURCE)]


async def test_migration_moves_only_address_book(hass, legacy_entry):
    from custom_components.voip_stack import async_migrate_entry

    assert await async_migrate_entry(hass, legacy_entry)
    assert (legacy_entry.version, legacy_entry.minor_version) == (8, 1)
    assert await stored_ids(hass, legacy_entry) == ["Pizza"]
    assert contact_titles(legacy_entry) == {"Doorbell", "Auto"}
    assert any(row.subentry_type == "group" for row in legacy_entry.subentries.values())


async def test_migration_is_idempotent(hass, legacy_entry):
    from custom_components.voip_stack.ha.configuration.migrations import async_migrate_address_book_contacts

    assert await async_migrate_address_book_contacts(hass, legacy_entry) == 1
    assert await async_migrate_address_book_contacts(hass, legacy_entry) == 0
    assert await stored_ids(hass, legacy_entry) == ["Pizza"]
    assert contact_titles(legacy_entry) == {"Doorbell", "Auto"}


async def test_migration_resumes_after_an_interrupted_run(hass, legacy_entry):
    """A crash after the flush but before the subentry removal must not duplicate or overwrite."""
    from custom_components.voip_stack.ha.configuration.migrations import async_migrate_address_book_contacts
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.pbx.contacts.legacy import contact_from_roster_record
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE

    store = ContactStore(hass, legacy_entry.entry_id)
    await store.async_load()
    edited = contact_from_roster_record(contact_row("Pizza", "Pizza", number="+12025550199"), region="US")
    store.upsert_manual([edited])
    await store.async_flush()

    assert await async_migrate_address_book_contacts(hass, legacy_entry) == 0
    again = ContactStore(hass, legacy_entry.entry_id)
    await again.async_load()
    (pizza,) = again.contacts(MANUAL_SOURCE)
    assert pizza.numbers[0].raw == "+12025550199"
    assert contact_titles(legacy_entry) == {"Doorbell", "Auto"}
    assert legacy_entry.version == 8


def failing_disk():
    """Fail where HA's file layer does: Store logs the WriteError and returns normally."""
    from homeassistant.helpers import storage
    from homeassistant.util.file import WriteError

    return patch.object(storage._FileStoreIO, "async_write", AsyncMock(side_effect=WriteError("disk full")))


async def test_failed_write_keeps_every_subentry_and_the_old_version(hass, legacy_entry, caplog):
    from custom_components.voip_stack import async_migrate_entry
    from custom_components.voip_stack.ha.configuration.migrations import async_migrate_address_book_contacts

    with failing_disk() as write:
        with pytest.raises(OSError, match="could not be written"):
            await async_migrate_address_book_contacts(hass, legacy_entry)
        assert await async_migrate_entry(hass, legacy_entry) is False
    assert write.await_count >= 2
    assert "Error writing config for voip_stack.contacts" in caplog.text
    assert legacy_entry.version == 7
    assert contact_titles(legacy_entry) == {"Pizza", "Doorbell", "Auto"}
    assert await stored_ids(hass, legacy_entry) == []

    # Once the fault clears the next attempt migrates normally.
    assert await async_migrate_entry(hass, legacy_entry) is True
    assert (legacy_entry.version, legacy_entry.minor_version) == (8, 1)
    assert await stored_ids(hass, legacy_entry) == ["Pizza"]
    assert contact_titles(legacy_entry) == {"Doorbell", "Auto"}


async def test_only_contacts_verified_on_disk_lose_their_subentry(hass, legacy_entry):
    """A write that stores a different value than expected is not success."""
    from custom_components.voip_stack.ha.configuration.migrations import async_migrate_address_book_contacts
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    original = ContactStore.async_load
    calls = []

    async def stale_second_load(self):
        calls.append(1)
        if len(calls) == 1:
            return await original(self)
        self._manual = {}
        self._loaded = True

    with patch.object(ContactStore, "async_load", stale_second_load):
        with pytest.raises(OSError):
            await async_migrate_address_book_contacts(hass, legacy_entry)
    assert contact_titles(legacy_entry) == {"Pizza", "Doorbell", "Auto"}
    assert legacy_entry.version == 7


async def test_version_8_entry_is_not_remigrated_or_downgraded(hass, legacy_entry):
    from custom_components.voip_stack import async_migrate_entry

    assert await async_migrate_entry(hass, legacy_entry)
    assert await async_migrate_entry(hass, legacy_entry)
    assert (legacy_entry.version, legacy_entry.minor_version) == (8, 1)
    assert await stored_ids(hass, legacy_entry) == ["Pizza"]


async def test_migrated_contact_still_routes(lab):
    from custom_components.voip_stack.ha.configuration.migrations import async_migrate_address_book_contacts
    from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory

    populate(lab.hass, lab.entry)
    assert await async_migrate_address_book_contacts(lab.hass, lab.entry) == 1
    await lab.store.async_load()
    await async_refresh_directory(lab.hass)
    directory = lab.runtime.directory
    assert directory.resolve("Pizza").number == PIZZA_NUMBER
    assert directory.resolve_reference("Pizza").number == PIZZA_NUMBER
    assert directory.resolve("Reception").metadata["members"] == ["Pizza"]
    assert directory.resolve("Doorbell").sip_uri == "sip:8001@192.0.2.20"


async def test_set_contacts_replaces_both_stores(lab):
    from custom_components.voip_stack.pbx.contacts.legacy import contact_from_roster_record

    populate(lab.hass, lab.entry)
    lab.store.upsert_manual([contact_from_roster_record(contact_row("A", "A", number="+12025550100"), region="US")])
    await lab.hass.services.async_call("voip_stack", "set_contacts", {"roster_json": (
        '[{"id": "B", "name": "B", "number": "+12025550124"},'
        ' {"id": "C", "name": "C", "ha_bridge": true,'
        '  "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}}]')}, blocking=True)
    assert manual_ids(lab) == ["B"]
    assert contact_titles(lab.entry) == {"C"}
    lab.refresh.assert_awaited()


async def test_set_contacts_with_a_plain_roster_empties_the_subentries(lab):
    populate(lab.hass, lab.entry)
    await lab.hass.services.async_call("voip_stack", "set_contacts", {"roster_json": (
        '[{"id": "B", "name": "B", "number": "+12025550124"}]')}, blocking=True)
    assert manual_ids(lab) == ["B"]
    assert not contact_titles(lab.entry)


async def test_clear_contacts_clears_both(lab):
    populate(lab.hass, lab.entry)
    await lab.hass.services.async_call("voip_stack", "set_contacts", {"roster_json": (
        '[{"id": "B", "name": "B", "number": "+12025550124"}]')}, blocking=True)
    await lab.hass.services.async_call("voip_stack", "clear_contacts", {}, blocking=True)
    assert manual_ids(lab) == []
    assert not contact_titles(lab.entry)


async def test_add_contact_routes_by_shape(lab):
    await lab.hass.services.async_call("voip_stack", "add_contact",
        {"name": "Pizza", "number": PIZZA_NUMBER}, blocking=True)
    assert manual_ids(lab) == ["Pizza"] and not contact_titles(lab.entry)
    await lab.hass.services.async_call("voip_stack", "add_contact",
        {"name": "Door", "address": "192.0.2.9"}, blocking=True)
    assert manual_ids(lab) == ["Pizza"] and contact_titles(lab.entry) == {"Door"}


async def test_remove_contact_routes_by_shape(lab):
    for fields in ({"name": "Pizza", "number": PIZZA_NUMBER}, {"name": "Door", "address": "192.0.2.9"}):
        await lab.hass.services.async_call("voip_stack", "add_contact", fields, blocking=True)
    await lab.hass.services.async_call("voip_stack", "remove_contact", {"name": "Pizza"}, blocking=True)
    assert manual_ids(lab) == [] and contact_titles(lab.entry) == {"Door"}
    await lab.hass.services.async_call("voip_stack", "remove_contact", {"name": "Door"}, blocking=True)
    assert not contact_titles(lab.entry)


@pytest.mark.parametrize("service,data", [
    ("add_contact", {"name": "Other", "number": "+12025550199"}),
    ("remove_contact", {"name": "Pizza"}),
])
async def test_add_and_remove_fail_closed_when_the_saved_contacts_do_not_parse(lab, service, data):
    from homeassistant.exceptions import HomeAssistantError
    from custom_components.voip_stack.pbx.contacts.legacy import contact_from_roster_record

    lab.store.upsert_manual([contact_from_roster_record(contact_row("Pizza", "Pizza", number=PIZZA_NUMBER), region="US")])
    add_contact_subentry(lab.hass, lab.entry, contact_row("Door", "Door", address="192.0.2.9"))
    add_contact_subentry(lab.hass, lab.entry, contact_row("Broken", "Broken", number="1", metadata=["not", "a", "mapping"]))
    with pytest.raises(HomeAssistantError, match="left unchanged"):
        await lab.hass.services.async_call("voip_stack", service, data, blocking=True)
    assert manual_ids(lab) == ["Pizza"]
    assert contact_titles(lab.entry) == {"Door", "Broken"}
    lab.refresh.assert_not_awaited()
    # set_contacts is the documented way out: it replaces everything.
    await lab.hass.services.async_call("voip_stack", "set_contacts", {"roster_json": "[]"}, blocking=True)
    assert manual_ids(lab) == [] and not contact_titles(lab.entry)


async def test_service_round_trip_keeps_every_stored_field(lab):
    """add_contact rewrites the whole manual set; multi-number data must survive it."""
    from custom_components.voip_stack.pbx.contacts.model import MANUAL_SOURCE, Contact, ContactNumber

    rich = Contact(
        id="rich", source_id=MANUAL_SOURCE, name="Rich", organization="Acme",
        numbers=(ContactNumber("+12025550111", "+12025550111", "cell", True),
                 ContactNumber("+12025550112", "+12025550112", "work", False)),
        sip_uris=("sip:rich@example.net", "sip:rich2@example.net"),
        categories=frozenset({"family"}), share_override="hide",
    )
    lab.store.upsert_manual([rich])
    await lab.hass.services.async_call("voip_stack", "add_contact",
        {"name": "Other", "number": "+12025550199"}, blocking=True)
    assert manual_ids(lab) == ["rich", "Other"]
    assert next(c for c in lab.store.contacts(MANUAL_SOURCE) if c.id == "rich") == rich


async def test_namespace_conflict_sees_store_contacts(lab):
    from custom_components.voip_stack.pbx.contacts.legacy import contact_from_roster_record
    from homeassistant.config_entries import SOURCE_USER

    lab.store.upsert_manual([contact_from_roster_record(
        contact_row("Pizza", "Pizza", number=PIZZA_NUMBER, extension="300"), region="US")])
    result = await lab.hass.config_entries.subentries.async_init(
        (lab.entry.entry_id, "phone"), context={"source": SOURCE_USER})
    result = await lab.hass.config_entries.subentries.async_configure(result["flow_id"], {
        "name": "Account editor", "username": "editor-account", "password": "isolated-editor-password",
        "extension": "300",
    })
    assert result["type"] == "form" and result["errors"].get("base") == "phone_alias_conflict"


async def test_store_contacts_feed_the_validation_sites(lab):
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.configuration.store import manual_contact_dicts
    from custom_components.voip_stack.pbx.contacts.legacy import contact_from_roster_record

    add_contact_subentry(lab.hass, lab.entry, contact_row("Door", "Door", address="192.0.2.9"))
    lab.store.upsert_manual([contact_from_roster_record(contact_row("Pizza", "Pizza", number=PIZZA_NUMBER), region="US")])
    assert [row["id"] for row in contact_dicts(lab.entry)] == ["Door"]
    assert [row["id"] for row in manual_contact_dicts(lab.entry)] == ["Door", "Pizza"]
    assert manual_contact_dicts(lab.entry)[1]["number"] == PIZZA_NUMBER


async def test_without_a_runtime_everything_stays_a_subentry(hass):
    """Before setup there is no store: the service writer keeps today's behavior."""
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.configuration.store import store_manual_roster_entries
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({}), version=8)
    entry.add_to_hass(hass)
    store_manual_roster_entries(hass, [RosterEntry("p", name="Pizza", number=PIZZA_NUMBER)])
    assert [row["id"] for row in contact_dicts(entry)] == ["p"]
