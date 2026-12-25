"""The native person assignment belongs to the SIP account and stays private."""

import json

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers.service import async_get_all_descriptions
from homeassistant.helpers.translation import async_get_translations
import pytest
import voluptuous as vol

from custom_components.voip_stack.drivers.sip.sip_registrar import dump_account
from custom_components.voip_stack.ha.composition.native_services import register_native_services
from custom_components.voip_stack.ha.configuration.account_records import sip_account_subentries
from custom_components.voip_stack.ha.configuration.store import sip_accounts
from custom_components.voip_stack.ha.directory.directory_runtime import async_refresh_directory
from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
from .support.ha_frontend import prepare_frontend_dependency
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    phone_lab as phone_lab,
)

pytestmark = pytest.mark.ha


@pytest.fixture
async def people(phone_lab, hass_admin_user):
    lab = phone_lab
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    await register_native_services(lab.hass)
    lab.admin = Context(user_id=hass_admin_user.id)
    lab.hass.states.async_set("person.raven", "home")
    lab.hass.states.async_set("person.ember", "not_home", {"user_id": "private-user", "friendly_name": "Private Name"})
    return lab


async def action(lab, service, *, context=None, **data):
    return await lab.hass.services.async_call("voip_stack", service, data, blocking=True,
        context=context or lab.admin, return_response=service in {"create_account", "list_accounts"})


async def create(lab, **settings):
    return await action(lab, "create_account", username="desk", display_name="Desk",
        extension="208", password="fixture-only-password", **settings)


def account_device(lab):
    registry = lab.runtime.endpoints
    return async_ensure_endpoint_device(lab.hass, lab.entry, registry.require("desk"), registry).id


async def editor(lab, row=None):
    context = ({"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id}
               if row else {"source": SOURCE_USER})
    return await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "phone"), context=context)


async def test_admin_create_replace_list_set_and_clear_one_native_assignment(people):
    lab = people
    created = await create(lab, person="person.raven")
    assert created == {"username": "desk", "display_name": "Desk", "password_generated": False,
                       "person": "person.raven"}
    row, = sip_account_subentries(lab.entry)
    assert row.data["person"] == "person.raven"
    assert (await create(lab, replace=True)) == created
    device_id = account_device(lab)
    await action(lab, "set_account_settings", device_id=device_id, auto_answer=True)
    assert row.data["person"] == "person.raven" and row.data["auto_answer"] is True
    await action(lab, "set_account_settings", device_id=device_id, person="person.ember")
    listed = await action(lab, "list_accounts")
    assert listed["accounts"][0]["person"] == row.data["person"] == "person.ember"
    assert "password" not in listed["accounts"][0]
    assert (await create(lab, replace=True))["person"] == "person.ember"
    assert row.data["auto_answer"] is True
    for private in ("user_id", "private-user", "Private Name"):
        assert private not in json.dumps(listed)
    assert not row.data.get("companion_receivers") and not row.data.get("ha_bindings")
    await action(lab, "set_account_settings", device_id=device_id, person="")
    assert "person" not in row.data
    assert "person" not in (await action(lab, "list_accounts"))["accounts"][0]
    assert (await create(lab, replace=True, person="person.ember"))["person"] == "person.ember"
    assert "person" not in await create(lab, replace=True, person="")
    assert "person" not in row.data
    assert sip_account_subentries(lab.entry) == [row]


async def test_assignment_does_not_change_routing_or_publish_person_ids(people):
    lab = people
    assert "person" not in await create(lab)
    row, = sip_account_subentries(lab.entry)
    device_id = account_device(lab)
    before = dict(row.data)
    accounts = sip_accounts(lab.hass)
    directory = await async_refresh_directory(lab.hass, peers=[])
    assert any(item.reference.endpoint_id == "desk" for item in directory)
    await action(lab, "set_account_settings", device_id=device_id, person="person.ember")
    assert dict(row.data) == {**before, "person": "person.ember"}
    assert sip_accounts(lab.hass) == accounts
    assert "person" not in dump_account(lab.registrar.accounts["desk"])
    after = await async_refresh_directory(lab.hass, peers=[])
    assert after == directory
    public = repr((after, _account_state(lab.hass, "desk")))
    for private in ("person.ember", "private-user", "Private Name"):
        assert private not in public
    await action(lab, "set_account_settings", device_id=device_id, person=None)
    assert dict(row.data) == before


async def test_other_account_actions_keep_each_person_on_the_original_account(people):
    lab = people
    await create(lab, person="person.raven")
    await action(lab, "create_account", username="hall", person="person.ember")
    await action(lab, "disable_account", username="hall")
    await action(lab, "enable_account", username="hall")
    await action(lab, "remove_account", username="desk")
    listed, = (await action(lab, "list_accounts"))["accounts"]
    assert listed["username"] == "hall" and listed["person"] == "person.ember"
    assert "person" not in await create(lab)


@pytest.mark.parametrize("bad", ["person.missing", "sensor.kitchen", "private-user", ["person.raven"]])
async def test_invalid_assignment_cannot_modify_the_account(people, bad):
    lab = people
    await create(lab, person="person.raven")
    row, = sip_account_subentries(lab.entry)
    before = row.as_dict()
    with pytest.raises((ServiceValidationError, vol.Invalid)) as error:
        await action(lab, "set_account_settings", device_id=account_device(lab), person=bad, extension="209")
    if bad == "person.missing":
        assert error.value.translation_key == "invalid_account_person"
    with pytest.raises((ServiceValidationError, vol.Invalid)):
        await create(lab, replace=True, person=bad)
    assert row.as_dict() == before


async def test_stale_native_editor_cannot_restore_an_old_assignment(people):
    lab = people
    await create(lab, person="person.raven")
    row, = sip_account_subentries(lab.entry)
    form = await editor(lab, row)
    values = form["data_schema"]({"person": "person.raven"})
    await action(lab, "set_account_settings", device_id=account_device(lab), person="person.ember")
    result = await lab.hass.config_entries.subentries.async_configure(
        form["flow_id"], {**values, "extension": "209"})
    assert result["reason"] == "reconfigure_successful"
    assert row.data["person"] == "person.ember" and row.data["extension"] == "209"


async def test_person_updated_during_desk_phone_catalog_lookup_is_preserved(people, monkeypatch):
    from custom_components.voip_stack.ha.configuration import physical_phone_validation

    lab = people
    await create(lab, person="person.raven")
    row, = sip_account_subentries(lab.entry)
    form = await editor(lab, row)
    original = physical_phone_validation.async_prepare_account_bindings

    async def concurrent_edit(*args, **kwargs):
        prepared = await original(*args, **kwargs)
        await action(lab, "set_account_settings", device_id=account_device(lab), person="person.ember")
        return prepared

    monkeypatch.setattr(physical_phone_validation, "async_prepare_account_bindings", concurrent_edit)
    result = await lab.hass.config_entries.subentries.async_configure(
        form["flow_id"], form["data_schema"]({"person": "person.raven", "extension": "209"}))
    assert result["reason"] == "reconfigure_successful"
    assert row.data["person"] == "person.ember" and row.data["extension"] == "209"


async def test_native_editor_rejects_missing_people_and_preserves_a_known_offline_person(people):
    lab = people
    form = await editor(lab)
    manager = lab.hass.config_entries.subentries
    data = {"name": "Desk", "username": "desk", "password": "fixture-only-password"}
    failed = await manager.async_configure(form["flow_id"], {**data, "person": "person.missing"})
    assert failed["errors"]["person"] == "invalid_account_person"
    assert not sip_account_subentries(lab.entry)
    created = await manager.async_configure(form["flow_id"], {**data, "person": "person.raven"})
    assert created["type"] == "create_entry"
    row, = sip_account_subentries(lab.entry)
    lab.hass.states.async_remove("person.raven")
    form = await editor(lab, row)
    result = await manager.async_configure(form["flow_id"], {**data, "person": "person.raven", "extension": "208"})
    assert result["reason"] == "reconfigure_successful"
    assert row.data["person"] == "person.raven"
    assert (await create(lab, replace=True))["person"] == "person.raven"
    form = await editor(lab, row)
    result = await manager.async_configure(form["flow_id"], data)
    assert result["reason"] == "reconfigure_successful" and "person" not in row.data


@pytest.mark.parametrize("replacement", [False, True])
async def test_new_assignment_rechecks_the_same_registry_person_after_catalog_io(people, monkeypatch, replacement):
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration import physical_phone_validation

    lab = people
    await create(lab)
    row, = sip_account_subentries(lab.entry)
    registry = er.async_get(lab.hass)
    person = registry.async_get_or_create("person", "person", "member", suggested_object_id="member")
    form = await editor(lab, row)
    original = physical_phone_validation.async_prepare_account_bindings

    async def remove_during_save(*args, **kwargs):
        prepared = await original(*args, **kwargs)
        registry.async_remove(person.entity_id)
        if replacement:
            new = registry.async_get_or_create("person", "person", "replacement", suggested_object_id="member")
            assert new.entity_id == person.entity_id and new.id != person.id
        return prepared

    monkeypatch.setattr(physical_phone_validation, "async_prepare_account_bindings", remove_during_save)
    result = await lab.hass.config_entries.subentries.async_configure(
        form["flow_id"], form["data_schema"]({"person": person.entity_id, "extension": "209"}))
    assert result["errors"] == {"person": "invalid_account_person"}
    assert "person" not in row.data and row.data["extension"] == "208"


@pytest.mark.parametrize("after_draft", [False, True])
async def test_nested_account_rechecks_the_person_before_accepting_any_draft(people, after_draft):
    from types import SimpleNamespace
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import CREATE_ACCOUNT
    from .test_esphome_binding_form_ha import add_desk
    from .test_physical_phone_flow_ha import reconfigure, submit as desk_submit

    lab = people
    add_desk(lab, [])
    state = SimpleNamespace(lab=lab)
    registry = er.async_get(lab.hass)
    original = registry.async_get_or_create("person", "person", "first", suggested_object_id="member")
    form = await reconfigure(state, "bindings")
    lines = [{"slot": str(slot), "endpoint_id": CREATE_ACCOUNT} for slot in (1, 2)]
    form = await desk_submit(state, form, {"lines": lines, "keys": []})
    form = await desk_submit(state, form, {"name": "Reception"})
    values = {"name": "Room", "person": original.entity_id}
    if after_draft:
        form = await desk_submit(state, form, values)
        assert form["step_id"] == "bindings"
        values = form["data_schema"]({})
    registry.async_remove(original.entity_id)
    new = registry.async_get_or_create("person", "person", "second", suggested_object_id="member")
    assert new.entity_id == original.entity_id and new.id != original.id
    retry = await desk_submit(state, form, values)
    assert retry["step_id"] == "account" and retry["errors"] == {"person": "invalid_account_person"}
    assert not sip_account_subentries(lab.entry)
    if after_draft:
        assert retry["data_schema"]({})["name"] == "Room"
    form = await desk_submit(state, retry, {"name": "Room", "person": "person.raven"})
    saved = await desk_submit(state, form, form["data_schema"]({}))
    assert saved["reason"] == "reconfigure_successful"
    assert {row.data["name"]: row.data.get("person") for row in sip_account_subentries(lab.entry)} == {
        "Room": "person.raven", "Reception": None}


async def test_only_administrators_can_read_or_change_a_person_assignment(people):
    lab = people
    await create(lab, person="person.raven")
    user = await lab.hass.auth.async_create_user("Caller")
    for name, data in (("list_accounts", {}), ("create_account", {"username": "other", "person": "person.ember"}),
                       ("set_account_settings", {"device_id": account_device(lab), "person": "person.ember"})):
        with pytest.raises(Unauthorized):
            await action(lab, name, context=Context(user_id=user.id), **data)
    row, = sip_account_subentries(lab.entry)
    assert row.data["person"] == "person.raven"


async def test_native_action_and_form_labels_match_in_every_supported_language(people):
    lab = people
    actions = (await async_get_all_descriptions(lab.hass))["voip_stack"]
    for service in ("create_account", "set_account_settings"):
        field = actions[service]["fields"]["person"]
        assert not field["required"] and "person" in field["selector"]["entity"]["domain"]
    assert not actions["list_accounts"]["fields"]
    for language in ("ar", "cs", "de", "en", "fr", "it", "pt-BR"):
        forms = await async_get_translations(lab.hass, language, "config_subentries", ["voip_stack"])
        services = await async_get_translations(lab.hass, language, "services", ["voip_stack"])
        prefix = "component.voip_stack.config_subentries.phone.step.sip_account."
        label = forms[prefix + "data.person"]
        assert "Companion" in forms[prefix + "data_description.person"]
        for service in ("create_account", "set_account_settings"):
            assert services[f"component.voip_stack.services.{service}.fields.person.name"] == label
        if language == "it":
            assert label == "Persona Home Assistant"


async def test_person_assignment_follows_registry_rename_and_clears_on_permanent_removal(people):
    from homeassistant.helpers import entity_registry as er

    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook

    lab = people
    registry = er.async_get(lab.hass)
    person = registry.async_get_or_create("person", "person", "member", suggested_object_id="member")
    await create(lab, person=person.entity_id)
    row, = sip_account_subentries(lab.entry)
    saved = {k: v for k, v in row.data.items() if k != "person"}
    book = entry_phonebook(lab.hass, lab.runtime)
    await book.async_start()
    try:
        renamed = registry.async_update_entity(person.entity_id, new_entity_id="person.home_member")
        await lab.hass.async_block_till_done()
        assert row.data["person"] == renamed.entity_id
        lab.hass.states.async_set(renamed.entity_id, "unavailable")
        await lab.hass.async_block_till_done()
        assert row.data["person"] == renamed.entity_id
        registry.async_remove(renamed.entity_id)
        await lab.hass.async_block_till_done()
        assert row.data == saved
    finally:
        await book.async_close()


async def test_shared_identity_through_native_form_and_services(people):
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.pbx.contacts.model import AccountLink, Contact, MANUAL_SOURCE

    lab = people
    await create(lab, person="person.raven")
    await action(lab, "create_account", username="hall", display_name="Hall")
    desk, hall = sip_account_subentries(lab.entry)
    store = lab.runtime.contacts = ContactStore(lab.hass, lab.entry.entry_id)
    await store.async_load()
    contact = Contact(id="member", source_id=MANUAL_SOURCE, name="Member", account_links=tuple(
        AccountLink(lab.entry.entry_id, row.subentry_id) for row in (desk,hall)))
    store.upsert_manual([contact])
    assert store.person_for("member") == "person.raven"
    assert all("person" not in row.data for row in (desk,hall))
    form = await editor(lab, desk)
    assert "Hall" in form["description_placeholders"]["shared_identity"]
    marker = next(key for key in form["data_schema"].schema if key.schema == "person")
    assert marker.description["suggested_value"] == "person.raven"
    fields = form["data_schema"]({"person": "person.ember"})
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], fields)
    assert result["reason"] == "reconfigure_successful"
    assert store.person_for("member") == "person.ember"
    assert all("person" not in row.data for row in (desk,hall))
    assert {a["person"] for a in (await action(lab,"list_accounts"))["accounts"]} == {"person.ember"}
    await action(lab, "set_account_settings", device_id=account_device(lab), person="")
    assert store.person_for("member") == ""
    await create(lab, replace=True, person="person.ember")
    assert store.person_for("member") == "person.ember"
    await create(lab, replace=True, person="")
    assert store.person_for("member") == ""
    await store.async_flush()


async def test_follow_presence_is_per_line_and_reacts_to_linked_contact_changes(people):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.contacts.store import ContactStore
    from custom_components.voip_stack.ha.directory.account_runtime import watch_account_presence
    from custom_components.voip_stack.pbx.contacts.model import AccountLink, Contact, MANUAL_SOURCE
    from custom_components.voip_stack.pbx.account.phone_endpoint import EndpointAvailability

    lab = people
    lab.runtime.ha_bindings = SimpleNamespace(has_popup_binding=lambda key: True)
    await create(lab, person="person.raven")
    await action(lab, "create_account", username="mobile", display_name="Mobile")
    desk, mobile = sip_account_subentries(lab.entry)
    store = lab.runtime.contacts = ContactStore(lab.hass, lab.entry.entry_id)
    await store.async_load()
    contact = Contact(id="member", source_id=MANUAL_SOURCE, name="Member", account_links=tuple(
        AccountLink(lab.entry.entry_id, row.subentry_id) for row in (desk, mobile)))
    store.upsert_manual([contact])
    watch_account_presence(lab.hass, lab.entry)
    form = await editor(lab, desk)
    fields = form["data_schema"]({"person": "person.raven"})
    assert not fields["follow_presence"]
    fields["follow_presence"] = True
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], fields)
    assert result["reason"] == "reconfigure_successful"
    await lab.hass.async_block_till_done()
    assert desk.data["follow_presence"] and not mobile.data.get("follow_presence")
    endpoint = lab.runtime.endpoints.require
    for state, away in (("not_home", True), ("Office", True), ("home", False),
                        ("unavailable", False), ("unknown", False), ("not_home", True)):
        lab.hass.states.async_set("person.raven", state)
        await lab.hass.async_block_till_done()
        assert endpoint("desk").presence_away is away
        assert endpoint("desk").availability == (EndpointAvailability.OFFLINE if away else EndpointAvailability.AVAILABLE)
        assert endpoint("mobile").availability == EndpointAvailability.AVAILABLE
    store.upsert_manual([contact], person="")
    assert not endpoint("desk").presence_away
    store.upsert_manual([contact], person="person.ember")
    assert endpoint("desk").presence_away
    lab.hass.states.async_set("person.ember", "home")
    await lab.hass.async_block_till_done()
    assert endpoint("desk").availability == EndpointAvailability.AVAILABLE
    await store.async_flush()
