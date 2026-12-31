"""The shared phonebook as Home Assistant devices, through the real flow, registries and actions."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
import io
import json
from types import SimpleNamespace

from PIL import Image
import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.components.config import device_registry
from homeassistant.config_entries import SOURCE_IGNORE, SOURCE_USER, ConfigEntryState, ConfigSubentry
from homeassistant.core import Context
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .support.ha_frontend import prepare_frontend_dependency
from .test_contact_actions_ha import SECRET, actions as actions
from .test_contacts_websocket_ha import book_lab as book_lab, lab as lab, remote, ws as ws
from .test_linked_contacts_ha import account
from .test_person_name_routing_ha import HOME, MOBILE, OFFICE, called, calls as calls, number, person
from .test_trunk_access_ha import _custom_integrations as _custom_integrations

pytestmark = pytest.mark.ha
DOMAIN = "voip_stack"
PLATFORMS = ["image", "select", "sensor"]
OTHER = "+9613888888"


@pytest.fixture
async def book(actions):
    """The PBX entry with its own person entities. ``add`` runs the flow of the second entry."""
    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook
    from custom_components.voip_stack.ha.entities.contact_entities import ContactEntities

    hass, entry, runtime = actions.hass, actions.entry, actions.runtime
    hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source",
                                   "network", "stream", "web_rtc", "stt", "tts", "voip_stack"})
    prepare_frontend_dependency(hass)
    phonebook = entry_phonebook(hass, runtime)
    del phonebook.async_refresh  # The lab replaces it. Here the real rebuild must reach the entities.
    owner = runtime.entity_managers["contacts"] = ContactEntities(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    owner.start()
    publish = actions.publish

    async def refresh(*contacts):
        await publish(*contacts)
        await phonebook.async_refresh()
        await hass.async_block_till_done()

    async def add():
        flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        assert (flow["type"], flow["step_id"]) == (FlowResultType.FORM, "contacts")
        done = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
        assert done["type"] is FlowResultType.CREATE_ENTRY
        await hass.async_block_till_done()
        return done["result"]

    def shown(name):
        """Device model and every entity of one person: ``{translation key: state}``."""
        devices = [d for d in dr.async_get(hass).devices if d.name == name]
        assert len(devices) <= 1
        if not devices:
            return None
        rows = [row for row in er.async_entries_for_device(er.async_get(hass), devices[0].id)
                if row.translation_key and row.translation_key.startswith("contact_")]
        return devices[0].model, {row.translation_key + str(row.original_name or "")[-2:].strip()
                                  if row.translation_key.endswith("_more") else row.translation_key:
                                  hass.states.get(row.entity_id).state for row in rows}

    def entity(name, key):
        device = next(d for d in dr.async_get(hass).devices if d.name == name)
        return next(row for row in er.async_entries_for_device(er.async_get(hass), device.id)
                    if row.translation_key == key)

    actions.publish, actions.add, actions.shown, actions.entity = refresh, add, shown, entity
    yield actions
    await hass.async_block_till_done()


async def test_every_shared_person_is_one_device(book):
    desk = account(book, "dan", "418", "Dan desk")
    await book.publish(
        person("d", "Dan Example", number(MOBILE, "cell"), number(OFFICE, "work"), links=[desk], email="dan@example.com"),
        person("a", "Alex Outside", number(OFFICE, "work"), number(HOME, "home"), number("+9611555509", "work")),
        person("o", "One Number", number(HOME, "home")))
    assert book.shown("Alex Outside") is None
    entry = await book.add()
    assert book.shown("Dan desk") == ("SIP account", {
        "contact_mobile": MOBILE, "contact_work": OFFICE, "contact_email": "dan@example.com", "contact_default": "extension"})
    # A linked person has no second device. Several numbers without a choice have no default.
    assert book.shown("Dan Example") is None
    assert book.shown("Alex Outside") == ("Phonebook contact", {
        "contact_work": OFFICE, "contact_home": HOME, "contact_work_more2": "+9611555509"})
    assert book.shown("One Number") == ("Phonebook contact", {"contact_home": HOME, "contact_default": "home"})
    assert book.entity("One Number", "contact_home").config_entry_id == entry.entry_id
    assert book.entity("Dan desk", "contact_mobile").config_subentry_id == desk["subentry_id"]


async def test_private_hidden_and_restricted_data_never_becomes_an_entity(book):
    desk = account(book, "dan", "418", "Dan desk")
    await book.publish(
        person("d", "Dan Example", number(SECRET, "cell", private=True, preferred=True), number(HOME, "home"), links=[desk]),
        person("p", "Only Private", number(SECRET, "cell", private=True)),
        person("h", "Hidden Person", number(MOBILE, "cell"), share_override="hide"),
        person("r", "Restricted Person", number(OFFICE, "work"), share_override="share", visible_to=(desk["subentry_id"],)))
    await book.add()
    assert book.shown("Dan desk")[1] == {"contact_home": HOME, "contact_default": "extension"}
    assert [book.shown(name) for name in ("Only Private", "Hidden Person", "Restricted Person")] == [None] * 3
    assert not any(value in state.state or value in str(state.attributes)
                   for state in book.hass.states.async_all() for value in (SECRET, OFFICE))


async def test_linking_moves_the_same_entities_and_unlinking_returns_them(book):
    desk = account(book, "dan", "418", "Dan desk")
    await book.publish(person("d", "Dan Example", number(MOBILE, "cell")))
    await book.add()
    outside = book.entity("Dan Example", "contact_mobile")
    linked = replace(book.store.manual_contact("d"), account_links=person("x", "X", links=[desk]).account_links)
    await book.publish(linked)
    assert book.shown("Dan Example") is None
    inside = book.entity("Dan desk", "contact_mobile")
    assert (inside.entity_id, inside.unique_id) == (outside.entity_id, outside.unique_id)
    assert book.hass.states.get(inside.entity_id).state == MOBILE
    assert book.shown("Dan desk")[1]["contact_default"] == "extension"
    await book.publish(replace(book.store.manual_contact("d"), account_links=()))
    assert book.shown("Dan Example") == ("Phonebook contact", {"contact_mobile": MOBILE, "contact_default": "mobile"})
    assert book.entity("Dan Example", "contact_mobile").entity_id == outside.entity_id
    assert book.shown("Dan desk")[1] == {}


async def test_disabling_the_main_account_changes_the_phone_and_not_the_device(book):
    main, second = account(book, "dan", "405", "Dan desk"), account(book, "dan-mobile", "401", "Dan softphone")
    await book.publish(person("d", "Dan Example", number(MOBILE, "cell"), links=[main, second]))
    before = book.entity("Dan desk", "contact_mobile")
    assert called(book.route("Dan Example")) == "dan"
    row = book.entry.subentries[main["subentry_id"]]
    for enabled, phone, extension in ((False, "dan-mobile", "401"), (True, "dan", "405")):
        book.hass.config_entries.async_update_subentry(book.entry, row, data={**row.data, "enabled": enabled})
        await book.publish()
        assert called(book.route("Dan Example")) == phone
        # The type alone cannot tell which of the two phones rings.
        select = book.hass.states.get(book.entity("Dan desk", "contact_default").entity_id)
        assert select.attributes["number"] == extension
        assert (await book.find("Dan Example"))["contacts"][0]["default_number"] == extension
        assert book.shown("Dan desk")[1] == {"contact_mobile": MOBILE, "contact_default": "extension"}
        assert book.shown("Dan softphone")[1] == {}
        assert book.entity("Dan desk", "contact_mobile").id == before.id


async def test_edits_reach_the_same_entity(book):
    await book.publish(person("a", "Alex", number(MOBILE, "cell")))
    await book.add()
    before = book.entity("Alex", "contact_mobile").entity_id
    await book.update("Alex", mobile="+9613777777", email="alex@example.com")
    await book.publish()
    assert book.entity("Alex", "contact_mobile").entity_id == before
    assert book.shown("Alex")[1] == {
        "contact_mobile": "+9613777777", "contact_email": "alex@example.com", "contact_default": "mobile"}
    # The same number with another type is shown as that type.
    stored = book.store.manual_contact("a")
    await book.publish(replace(stored, numbers=(replace(stored.numbers[0], label="home"),)))
    assert book.shown("Alex")[1] == {
        "contact_home": "+9613777777", "contact_email": "alex@example.com", "contact_default": "home"}
    await book.publish(replace(book.store.manual_contact("a"), email=""))
    assert "contact_email" not in book.shown("Alex")[1]


async def test_the_default_select_changes_what_the_name_calls(book, hass_admin_user):
    hass, desk = book.hass, account(book, "dan", "418", "Dan desk")
    await book.publish(person("d", "Dan Example", number(MOBILE, "cell"), number(HOME, "home"), links=[desk]),
                       person("a", "Alex", number(OTHER, "cell"), number(OFFICE, "home", preferred=True)))
    await book.add()
    select = book.entity("Dan desk", "contact_default").entity_id

    async def choose(entity_id, option, user=None):
        await hass.services.async_call("select", "select_option", {"entity_id": entity_id, "option": option},
                                       blocking=True, context=Context(user_id=user.id) if user else None)
        await book.publish()

    assert hass.states.get(select).attributes["options"] == ["extension", "mobile", "home"]
    await choose(select, "mobile", hass_admin_user)
    assert (hass.states.get(select).state, called(book.route("Dan Example"))) == ("mobile", MOBILE)
    await choose(select, "extension")
    assert (hass.states.get(select).state, called(book.route("Dan Example"))) == ("extension", "dan")
    alex = book.entity("Alex", "contact_default").entity_id
    assert hass.states.get(alex).attributes["options"] == ["mobile", "home"]
    await choose(alex, "mobile")
    assert called(book.route("Alex")) == OTHER
    user = await hass.auth.async_create_user("Reader", group_ids=[GROUP_ID_USER])
    with pytest.raises(Unauthorized):
        await choose(alex, "home", user)
    assert called(book.route("Alex")) == OTHER


async def test_the_photo_is_served_and_follows_a_new_picture(book, hass_client):
    from custom_components.voip_stack.ha.contacts.photos import PhotoStore

    def picture(color):
        data = io.BytesIO()
        Image.new("RGB", (300, 300), color).save(data, "PNG")
        return data.getvalue()

    photos = book.runtime.contact_photos = PhotoStore(book.hass, book.entry.entry_id)
    red, blue = [await photos.async_store(picture(color)) for color in ("red", "blue")]
    await book.publish(replace(person("a", "Alex", number(MOBILE, "cell")), photo=red))
    await book.add()
    entity_id, client = book.entity("Alex", "contact_photo").entity_id, await hass_client()

    async def served():
        state = book.hass.states.get(entity_id)
        response = await client.get(state.attributes["entity_picture"])
        assert (response.status, response.content_type) == (200, "image/jpeg")
        return state.state, await response.read()

    before = await served()
    assert before[1] == await photos.async_read(red)
    await book.publish()
    assert await served() == before
    await book.publish(replace(book.store.manual_contact("a"), photo=blue))
    after = await served()
    assert after[1] == await photos.async_read(blue) and after[0] != before[0]
    await photos.async_remove_all()


async def test_a_photo_removed_while_its_file_is_read_leaves_nothing(book):
    reading, answer = asyncio.Event(), asyncio.Event()

    async def stored_at(pids):
        reading.set()
        await answer.wait()
        return dict.fromkeys(pids, datetime(2026, 1, 1, tzinfo=UTC))

    book.runtime.contact_photos = SimpleNamespace(async_stored_at=stored_at)
    await book.publish(person("b", "Bob", number(HOME, "home")))
    entry = await book.add()
    adding = asyncio.create_task(book.publish(*(
        replace(person(name.lower(), name, number(raw, "cell")), photo=digit * 40)
        for name, raw, digit in (("Alex", MOBILE, "a"), ("Dan", OTHER, "b")))))
    await reading.wait()
    book.store.remove_manual(["alex"])
    removing = asyncio.create_task(book.publish())
    for _ in range(20):
        await asyncio.sleep(0)
    answer.set()
    await asyncio.gather(adding, removing)
    await book.hass.async_block_till_done()
    assert book.shown("Alex") is None
    assert book.shown("Dan")[1]["contact_photo"] == "2026-01-01T00:00:00+00:00"
    rows = er.async_entries_for_config_entry(er.async_get(book.hass), entry.entry_id)
    assert len(rows) == 5 and all(book.hass.states.get(row.entity_id) for row in rows)
    book.runtime.contact_photos = None


async def test_deleting_the_main_account_moves_the_person_to_the_next_one(book):
    main, second = account(book, "dan", "405", "Dan desk"), account(book, "dan-mobile", "401", "Dan softphone")
    await book.publish(person("d", "Dan Example", number(MOBILE, "cell"), links=[main, second]))
    entity_id = book.entity("Dan desk", "contact_mobile").entity_id
    book.hass.config_entries.async_remove_subentry(book.entry, main["subentry_id"])
    await book.hass.async_block_till_done()
    await book.publish()
    assert book.shown("Dan softphone")[1] == {"contact_mobile": MOBILE, "contact_default": "extension"}
    assert book.entity("Dan softphone", "contact_mobile").entity_id == entity_id


async def test_a_large_phonebook_is_added_and_removed_in_steps(book, monkeypatch):
    """Other work runs between the steps, and an open card is told once per step and not once per entity."""
    from custom_components.voip_stack.ha.entities import contact_entities
    from custom_components.voip_stack.ha.web.phone_views import phone_views

    monkeypatch.setattr(contact_entities, "CHANGED_TOGETHER", 10)
    people = [person(f"p{i}", f"Person {i}", number(f"+961 3 {700000 + i}", "cell")) for i in range(60)]
    await book.publish(*people)
    already = len(book.hass.states.async_all(("sensor", "select")))
    told, sizes = [], []
    release = phone_views(book.hass).observe().subscribe(told.append, kind="projection")

    async def watch():
        while True:
            sizes.append(len(book.hass.states.async_all(("sensor", "select"))))
            await asyncio.sleep(0)

    async def steps(change):
        told.clear(), sizes.clear()
        watcher = asyncio.create_task(watch())
        await change
        watcher.cancel()
        return max(abs(after - before) for before, after in zip(sizes, sizes[1:]))

    try:
        assert await steps(book.add()) <= 10
        assert len(book.hass.states.async_all(("sensor", "select"))) == already + 120 and 0 < len(told) <= 30
        assert await steps(book.publish(*(replace(row, share_override="hide") for row in people))) <= 20
        assert len(book.hass.states.async_all(("sensor", "select"))) == already and 0 < len(told) <= 30
        assert not [d for d in dr.async_get(book.hass).devices if d.model == "Phonebook contact"]
    finally:
        release()


async def test_a_change_while_the_entry_unloads_is_shown_when_it_loads_again(book, monkeypatch):
    await book.publish(person("a", "Alex", number(MOBILE, "cell")))
    entry = await book.add()
    unload = book.hass.config_entries.async_unload_platforms

    async def unload_and_change(owner, platforms):
        done = await unload(owner, platforms)
        await book.publish(person("b", "Bob", number(HOME, "home")))
        return done

    with monkeypatch.context() as patch:
        patch.setattr(book.hass.config_entries, "async_unload_platforms", unload_and_change)
        assert await book.hass.config_entries.async_unload(entry.entry_id)
    assert book.shown("Bob") is None
    assert await book.hass.config_entries.async_setup(entry.entry_id)
    await book.hass.async_block_till_done()
    assert [book.shown(name)[1]["contact_default"] for name in ("Alex", "Bob")] == ["mobile", "home"]


async def test_contact_devices_do_not_disturb_esphome_enrollment(book, monkeypatch):
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner

    provisioner = EspHomeProvisioner(book.hass, book.entry)
    scheduled = []
    monkeypatch.setattr(provisioner, "schedule", lambda *args, **kwargs: scheduled.append(args))
    release = book.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, provisioner._device_changed)
    try:
        await book.publish(person("a", "Alex", number(MOBILE, "cell")))
        entry = await book.add()
        assert book.shown("Alex")
        await book.hass.config_entries.async_remove(entry.entry_id)
        await book.hass.async_block_till_done()
        assert not scheduled and not provisioner._removed_devices
    finally:
        release()


async def test_one_number_saved_under_two_types_is_one_choice(book, hass_admin_user):
    await book.publish(person("b", "Bob", number(OFFICE, "work"), number(OFFICE, "home")))
    await book.add()
    entity_id = book.entity("Bob", "contact_default").entity_id
    option, = book.hass.states.get(entity_id).attributes["options"]
    await book.hass.services.async_call("select", "select_option", {"entity_id": entity_id, "option": option},
                                        blocking=True, context=Context(user_id=hass_admin_user.id))
    assert [n.preferred for n in book.store.manual_contact("b").numbers] == [True, False]


async def test_two_numbers_of_one_type_can_each_be_the_default(book):
    await book.publish(person("a", "Alex", number(OFFICE, "work", preferred=True), number("+9611555509", "work")))
    await book.add()
    select = book.entity("Alex", "contact_default").entity_id
    assert book.hass.states.get(select).attributes["options"] == ["work", "work_2"]
    await book.hass.services.async_call("select", "select_option", {"entity_id": select, "option": "work_2"}, blocking=True)
    await book.publish()
    assert (book.hass.states.get(select).state, called(book.route("Alex"))) == ("work_2", "+9611555509")


async def test_a_synced_contact_is_shown_but_belongs_to_its_address_book(book):
    book.store.replace_partition(book.source_id, [replace(
        remote(book.source_id, "s", "Synced Person", MOBILE), share_override="share")])
    await book.publish()
    await book.add()
    assert book.shown("Synced Person")[0] == "Phonebook contact"
    device = next(d for d in dr.async_get(book.hass).devices if d.name == "Synced Person")
    entry = next(e for e in book.hass.config_entries.async_entries(DOMAIN) if e.data.get("kind") == "contacts")
    from custom_components.voip_stack.ha.composition.host import HOST

    with pytest.raises(HomeAssistantError, match="synced"):
        await HOST.remove_device(book.hass, entry, device)
    with pytest.raises(ServiceValidationError):
        await book.hass.services.async_call("select", "select_option", {
            "entity_id": book.entity("Synced Person", "contact_default").entity_id,
            "option": book.shown("Synced Person")[1]["contact_default"]}, blocking=True)


async def test_deleting_or_renaming_a_device_edits_the_contact(book, hass_ws_client, monkeypatch):
    hass = book.hass
    await book.publish(person("a", "Alex", number(MOBILE, "cell")), person("b", "Blair", number(HOME, "home")))
    entry = await book.add()
    registry = dr.async_get(hass)
    alex, blair = (next(d for d in registry.devices if d.name == name) for name in ("Alex", "Blair"))
    registry.async_update_device(alex.id, name_by_user="Alexis")
    await book.publish()
    assert (registry.async_get(alex.id).name, registry.async_get(alex.id).name_by_user) == ("Alexis", None)
    assert called(book.route("Alexis")) == MOBILE
    # A name another contact already uses is refused and the shown name stays callable.
    registry.async_update_device(alex.id, name_by_user="Blair")
    await book.publish()
    assert registry.async_get(alex.id).name_by_user is None
    device_registry.async_setup(hass)
    client = await hass_ws_client(hass)

    async def delete():
        await client.send_json_auto_id({"type": "config/device_registry/remove_config_entry",
                                        "config_entry_id": entry.entry_id, "device_id": blair.id})
        return await client.receive_json()

    # Without the PBX the contact cannot be deleted, so the device must stay too.
    with monkeypatch.context() as patch:
        patch.setattr(book.runtime.directory, "closed", True)
        assert not (await delete())["success"] and registry.async_get(blair.id)
    answer = await delete()
    assert answer["success"], answer
    await book.publish()
    assert [c.id for c in book.store.contacts()] == ["a"]
    assert book.shown("Blair") is None


async def test_removing_the_entry_keeps_the_contacts_and_the_pbx(book):
    await book.publish(person("a", "Alex", number(MOBILE, "cell")))
    entry = await book.add()
    from custom_components.voip_stack.ha.configuration.entry import config_entry
    from custom_components.voip_stack.ha.runtime.entry import runtime_data

    assert config_entry(book.hass) is book.entry
    await book.hass.config_entries.async_remove(entry.entry_id)
    await book.hass.async_block_till_done()
    assert book.shown("Alex") is None
    assert runtime_data(book.hass) is book.runtime and not book.runtime.directory.closed
    assert called(book.route("Alex")) == MOBILE
    await book.add()
    assert book.shown("Alex")[1]["contact_mobile"] == MOBILE


async def test_the_second_entry_exists_once_and_is_offered_once(book):
    hass = book.hass
    await book.publish(person("a", "Alex", number(MOBILE, "cell")))
    offers = [f for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN) if f["step_id"] == "contacts"]
    assert len(offers) == 1
    await hass.config_entries.flow.async_init(DOMAIN, context={
        "source": SOURCE_IGNORE, "unique_id": "contacts"}, data={"unique_id": "contacts", "title": "Phonebook"})
    await book.publish(person("b", "Blair", number(HOME, "home")))
    assert not [f for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN) if f["step_id"] == "contacts"]
    # An ignored offer can still be added by hand, and only once.
    entry = await book.add()
    assert entry.state is ConfigEntryState.LOADED
    again = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert (again["type"], again["reason"]) == (FlowResultType.ABORT, "single_instance_allowed")
    settings = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id})
    assert (settings["type"], settings["reason"]) == (FlowResultType.ABORT, "contacts_no_settings")


async def test_seeing_a_person_does_not_grant_control_of_the_phone(book):
    from custom_components.voip_stack.ha.web.authorization import _endpoint_permission_entity_ids

    desk = account(book, "dan", "418", "Dan desk")
    await book.publish(person("d", "Dan Example", number(MOBILE, "cell"), links=[desk]))
    endpoint = book.runtime.endpoints.by_username("dan")
    contact = book.entity("Dan desk", "contact_mobile").entity_id
    assert contact not in _endpoint_permission_entity_ids(book.hass, endpoint)


async def test_a_contact_device_selects_the_contact_in_the_action(book):
    await book.publish(person("a", "Alex", number(MOBILE, "cell")))
    await book.add()
    device = next(d for d in dr.async_get(book.hass).devices if d.name == "Alex")
    await book.update(device.id, work=OFFICE)
    assert [n.raw for n in book.store.manual_contact("a").numbers] == [MOBILE, OFFICE]


async def test_an_unreadable_phonebook_never_empties_the_devices(book, monkeypatch):
    from custom_components.voip_stack.ha.contacts.store import ContactStore

    await book.publish(person("a", "Alex", number(MOBILE, "cell")))
    await book.add()
    monkeypatch.setattr(ContactStore, "manual_readable", property(lambda _self: False))
    book.runtime.directory.set_contact_book(type(book.runtime.directory.contact_book)((), {}, ""))
    from homeassistant.helpers.dispatcher import async_dispatcher_send

    async_dispatcher_send(book.hass, "voip_stack_contacts_updated")
    await book.hass.async_block_till_done()
    assert book.shown("Alex")[1]["contact_mobile"] == MOBILE


async def test_rows_use_the_icon_chosen_in_home_assistant(book):
    """A stove for the kitchen, a gate for the gate: picked once, on the native Call entity."""
    from custom_components.voip_stack.event import AutomationContactCallEvent, PhoneEndpointCallEvent
    from custom_components.voip_stack.ha.configuration.contact_devices import automation_contact_records

    hass, entry, runtime = book.hass, book.entry, book.runtime
    account(book, "kitchen", "104", "Kitchen")
    hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="contact", title="Open Gate", unique_id="contact:gate",
        data={"id": "gate", "name": "Open Gate", "extension": "201", "enabled": True,
              "metadata": {"virtual_endpoint": "automation", "automation_timeout": 30}}))
    await book.publish()
    await runtime.phonebook.async_start()
    calls = (PhoneEndpointCallEvent(hass, runtime.endpoints.require("kitchen"), runtime.endpoints),
             AutomationContactCallEvent(hass, entry, automation_contact_records(entry)["gate"]))
    entities = er.async_get(hass)
    kitchen, gate = (entities.async_get_or_create("event", DOMAIN, call.unique_id, config_entry=entry,
                                                  original_icon="mdi:robot-outline").entity_id for call in calls)

    async def icons():
        await hass.async_block_till_done()
        rows = json.loads(runtime.phonebook.roster_json)["contacts"]
        return {row["id"]: row["metadata"].get("icon") for row in rows if row["id"] in {"kitchen", "gate"}}

    assert await icons() == {"kitchen": None, "gate": None}
    entities.async_update_entity(kitchen, icon="mdi:stove")
    entities.async_update_entity(gate, icon="mdi:gate")
    assert await icons() == {"kitchen": "mdi:stove", "gate": "mdi:gate"}
    entities.async_update_entity(kitchen, icon=None)
    assert await icons() == {"kitchen": None, "gate": "mdi:gate"}
