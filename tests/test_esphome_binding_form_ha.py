"""Use the native SIP account editor to assign released ESPHome hardware."""

import json
from types import SimpleNamespace

from aioesphomeapi import UserService, UserServiceArg, UserServiceArgType
from homeassistant.config_entries import ConfigSubentry, SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.helpers.selector import ObjectSelector
import pytest

from custom_components.voip_stack.ha.configuration.managed_phones import CONF_ESPHOME_ENROLLMENTS
from custom_components.voip_stack.ha.configuration.physical_phone import (
    account_physical_bindings,
    normalize_physical_phone,
)
from .support.ha_frontend import prepare_frontend_dependency
from .test_account_settings_transactions_ha import account
from .test_managed_phones_ha import (
    account_service_device,
    custom_integration_path as custom_integration_path,
    managed as managed,
    phone_lab as phone_lab,
    phone_subentry,
)
from .test_physical_phone_flow_ha import AssetCatalog, PIN

pytestmark = pytest.mark.ha


async def editor(lab, row=None):
    context = ({"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id}
               if row else {"source": SOURCE_USER})
    form = await lab.hass.config_entries.subentries.async_init(
        (lab.entry.entry_id, "phone"), context=context)
    assert form["type"] == "form" and form["step_id"] == "sip_account"
    return form


def picker(form):
    config = form["data_schema"].schema["physical_bindings"].serialize()["selector"]["object"]
    ObjectSelector(config)  # Check the schema actually sent to the HA frontend.
    return config["fields"]


def options(form):
    return picker(form)["binding"]["selector"]["select"]["options"]


async def submit(lab, form, **changes):
    values = form["data_schema"]({})
    result = await lab.hass.config_entries.subentries.async_configure(
        form["flow_id"], {**values, **changes})
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    return result


@pytest.fixture
async def enrolled(managed):
    lab = managed
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)
    services = lab.native.runtime_data.services
    for action, field in (("reset_account", "account_id"), ("select_line", "line")):
        key = max(services) + 1
        services[key] = UserService(name=action, key=key,
            args=[UserServiceArg(name=field, type=UserServiceArgType.STRING)])
    lab.target = await account(lab, "Test", "Test", "201", username_source="user")
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    lab.automatic = phone_subentry(lab)
    lab.esp = {"binding": json.dumps([lab.device.id, "ha"], separators=(",", ":"))}
    return lab


async def release(lab):
    lab.hass.config_entries.async_remove_subentry(lab.entry, lab.automatic.subentry_id)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert "endpoint_id" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]


async def test_native_account_help_and_binding_errors_are_translated(hass):
    from homeassistant.helpers.translation import async_get_translations

    prefix = "component.voip_stack.config_subentries.phone."
    for language in ("ar", "cs", "de", "en", "fr", "it", "pt-BR"):
        text = await async_get_translations(hass, language, "config_subentries", ["voip_stack"])
        if language == "it":
            assert text[prefix + "step.sip_account.data.physical_bindings"] == "Telefoni fisici"
        assert "ESPHome" in text[prefix + "step.sip_account.data_description.physical_bindings"]
        messages = {text[prefix + "error.esphome_binding_" + key] for key in ("invalid", "multiple", "rename")}
        assert len(messages) == 3 and all("ESPHome" in message for message in messages)


async def test_native_account_editor_reuses_one_released_ha_line(enrolled):
    from homeassistant.helpers import device_registry as dr
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device

    lab = enrolled
    registry = lab.runtime.endpoints
    service = async_ensure_endpoint_device(lab.hass, lab.entry, registry.require("Test"), registry)
    original_url = service.configuration_url
    automatic = await editor(lab, lab.automatic)
    assert automatic["data_schema"]({})["physical_bindings"] == [{**lab.esp, "_label": "Ingresso (ESPHome)"}]
    assert not options(await editor(lab, lab.target))
    assert not options(await editor(lab))
    await release(lab)
    form = await editor(lab, lab.target)
    assert options(form) == ["Ingresso (ESPHome)"]
    assert "transport" not in picker(form)
    assert form["data_schema"]({})["physical_bindings"] == []
    credentials = (lab.target.data["username"], lab.target.data["password"])
    result = await submit(lab, form, physical_bindings=[{"binding": options(form)[0], "_label": "Untrusted"}])
    assert result["reason"] == "reconfigure_successful"
    saved = phone_subentry(lab)
    assert saved.subentry_id == lab.target.subentry_id
    assert account_service_device(lab).id == service.id
    assert (saved.data["username"], saved.data["password"]) == credentials
    assert saved.data["extension"] == "201" and saved.data["managed_exclusive"] is False
    assert "physical_bindings" not in saved.data and "_label" not in saved.data
    assert account_physical_bindings(lab.entry, "Test") == []
    assert any(name == "set_account" and data["account_id"] == "ha" and data["username"] == "Test"
               for name, data in lab.sent)
    linked = await editor(lab, saved)
    assert linked["data_schema"]({})["physical_bindings"] == [{**lab.esp, "_label": "Ingresso (ESPHome)"}]
    result = await submit(lab, linked, physical_bindings=[])
    assert result["reason"] == "reconfigure_successful"
    await lab.controller.async_sync()
    assert "endpoint_id" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]
    assert set(lab.entry.subentries) == {lab.target.subentry_id}
    assert not lab.target.data.get("managed_esphome")
    assert registry.require("Test").device_id == service.id
    detached = dr.async_get(lab.hass).async_get(service.id)
    assert detached.configuration_url == original_url and detached.model_id == "sip_account"
    assert (lab.target.data["username"], lab.target.data["password"]) == credentials
    assert options(await editor(lab, lab.target)) == options(form)


async def test_detach_automatic_phone_then_assign_it_when_creating_a_new_account(enrolled):
    lab = enrolled
    before = lab.automatic.data
    assert before["managed_exclusive"] is True
    automatic = await editor(lab, lab.automatic)
    assert "transport" not in picker(automatic)
    assert automatic["data_schema"]({})["physical_bindings"][0]["binding"] == lab.esp["binding"]
    lab.sent.clear()
    result = await submit(lab, automatic, physical_bindings=[])
    assert result["reason"] == "reconfigure_successful"
    assert lab.sent == [("reset_account", {"account_id": "ha"})]
    original = lab.entry.subentries[lab.automatic.subentry_id]
    assert not original.data.get("managed_esphome")
    assert original.data["username_source"] == "user"
    assert all(original.data[key] == before[key] for key in ("username", "password", "name"))
    assert "endpoint_id" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]

    create = await editor(lab)
    assert options(create) == ["Ingresso (ESPHome)"]
    assert create["data_schema"]({})["physical_bindings"] == []
    assert "transport" not in picker(create)
    created = await submit(lab, create, name="Meeting room", username="meeting", extension="203",
                           physical_bindings=[lab.esp], allow_external_calls=False)
    assert created["type"] == "create_entry"
    saved = phone_subentry(lab)
    assert saved.unique_id == "phone:meeting" and saved.data["username_source"] == "user"
    assert saved.data["extension"] == "203" and saved.data["managed_exclusive"] is False
    assert set(lab.entry.subentries) == {original.subentry_id, lab.target.subentry_id, saved.subentry_id}
    assert lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]["endpoint_id"] == "meeting"
    assert any(name == "set_account" and data["account_id"] == "ha" and data["username"] == "meeting"
               for name, data in lab.sent)
    assert not options(await editor(lab, original)) and not options(await editor(lab))
    linked = await editor(lab, saved)
    assert linked["data_schema"]({})["physical_bindings"][0]["binding"] == lab.esp["binding"]
    assert linked["data_schema"]({})["allow_external_calls"] is False


async def test_saving_other_settings_keeps_an_automatic_phones_login_source(enrolled):
    lab = enrolled
    assert lab.automatic.data["username_source"] == "esphome"
    form = await editor(lab, lab.automatic)
    result = await submit(lab, form, extension="205")
    assert result["reason"] == "reconfigure_successful"
    saved = phone_subentry(lab)
    assert saved.data["username_source"] == "esphome" and saved.data["managed_exclusive"] is True
    assert saved.data["extension"] == "205"


async def test_nested_catalog_account_draft_does_not_offer_unhandled_esp_bindings(enrolled):
    from custom_components.voip_stack.ha.configuration.physical_phone_flow import PhysicalPhoneSubentryFlowHandler

    lab = enrolled
    await release(lab)
    lab.hass.config_entries.async_update_entry(lab.entry, data={
        **lab.entry.data, "phone_provisioning": {"enabled": True}})
    nested = PhysicalPhoneSubentryFlowHandler()
    nested.hass = lab.hass
    nested._get_entry = lambda: lab.entry
    assert not options(await nested.async_step_account())
    assert options(await editor(lab))


@pytest.mark.parametrize("missing", ["reset_account", "select_line"])
async def test_new_binding_requires_firmware_that_can_release_and_reselect_ha(enrolled, missing):
    lab = enrolled
    await release(lab)
    form = await editor(lab, lab.target)
    assert options(form)
    native = lab.native.runtime_data
    native.services = {key: action for key, action in native.services.items() if action.name != missing}
    assert not options(await editor(lab, lab.target))
    stale = await submit(lab, form, physical_bindings=[lab.esp])
    assert stale["errors"] == {"base": "esphome_binding_invalid"}
    assert "device_id" not in lab.target.data
    assert "endpoint_id" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]


async def test_open_picker_cannot_send_an_account_to_replacement_hardware(enrolled):
    from dataclasses import replace
    from homeassistant.helpers import device_registry as dr

    lab = enrolled
    await release(lab)
    form = await editor(lab, lab.target)
    new_mac = "84:c7:bb:00:00:09"
    native = lab.native.runtime_data
    native.device_info = replace(native.device_info, mac_address=new_mac)
    dr.async_get(lab.hass).async_update_device(lab.device.id, new_connections={(dr.CONNECTION_NETWORK_MAC, new_mac)})
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    lab.sent.clear()
    result = await submit(lab, form, physical_bindings=[{"binding": options(form)[0]}])
    assert result["errors"] == {"base": "esphome_binding_invalid"}
    assert not options(result) and "device_id" not in lab.target.data
    assert not any(name == "set_account" for name, _ in lab.sent)


async def test_retry_cannot_redirect_a_duplicate_name_to_the_remaining_phone(enrolled):
    from homeassistant.data_entry_flow import InvalidData
    from homeassistant.helpers import device_registry as dr
    from custom_components.voip_stack.ha.configuration.managed_phones import managed_account_subentries
    from .test_identity_admin_audit_ha import second_native_phone

    lab = enrolled
    await release(lab)
    native, second = second_native_phone(lab)
    native.runtime_data.services = lab.native.runtime_data.services.copy()
    await lab.controller.async_sync()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    second_row = managed_account_subentries(lab.entry)[second.id]
    lab.hass.config_entries.async_remove_subentry(lab.entry, second_row.subentry_id)
    dr.async_get(lab.hass).async_update_device(second.id, name_by_user="Ingresso")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    form = await editor(lab, lab.target)
    first, duplicate = options(form)
    other = await account(lab, "other", "other", "209", username_source="user")
    selected = [{"binding": first}]
    await submit(lab, await editor(lab, other), physical_bindings=selected)
    retry = await submit(lab, form, physical_bindings=selected)
    assert retry["errors"] == {"base": "esphome_binding_invalid"}
    assert options(retry) == [duplicate]
    with pytest.raises(InvalidData):
        await submit(lab, retry, physical_bindings=selected)
    assert "device_id" not in lab.target.data
    saved = await submit(lab, retry, physical_bindings=[{"binding": duplicate}])
    assert saved["reason"] == "reconfigure_successful"
    assert lab.target.data["device_id"] == second.id and other.data["device_id"] == lab.device.id


def add_desk(lab, lines, *, provisioning=True):
    lab.hass.config_entries.async_update_entry(lab.entry, data={
        **lab.entry.data, "phone_provisioning": {"enabled": provisioning}})
    lab.runtime.physical_phones = SimpleNamespace(catalog=AssetCatalog(), states={})
    desk = normalize_physical_phone({"name": "Reception", "mac": "001122334455",
        "profile_id": "fanvil/x3u-pro", "catalog_commit": PIN, "keys": [], "lines": lines})
    lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
        subentry_type="physical_phone", title="Reception", unique_id="physical_phone:" + desk["phone_id"], data=desk))


@pytest.mark.parametrize("provisioning", [False, True])
async def test_mixed_picker_preserves_numbered_desk_lines_and_their_transport(enrolled, provisioning):
    lab = enrolled
    await release(lab)
    add_desk(lab, [{"slot": "1", "endpoint_id": "Test", "transport": "tcp"}], provisioning=provisioning)
    before = account_physical_bindings(lab.entry, "Test")
    form = await editor(lab, lab.target)
    assert "transport" in picker(form)
    assert {"Reception (1)", "Ingresso (ESPHome)"} <= set(options(form))
    original = form["data_schema"]({})["physical_bindings"]
    assert len(original) == 1 and original[0]["transport"] == "tcp"
    result = await submit(lab, form, physical_bindings=[*original, {**lab.esp, "transport": "tcp"}])
    assert result["reason"] == "reconfigure_successful"
    assert account_physical_bindings(lab.entry, "Test") == before
    reopened = await editor(lab, lab.target)
    assert reopened["data_schema"]({})["physical_bindings"] == [
        *original, {**lab.esp, "_label": "Ingresso (ESPHome)"}]
    assert "transport" not in phone_subentry(lab).data


@pytest.mark.parametrize(("initial", "latest"), [(None, "tcp"), ("udp", "tcp"), ("tcp", None)])
async def test_esp_selection_preserves_a_newer_desk_line_edit(enrolled, initial, latest):
    lab = enrolled
    await release(lab)
    add_desk(lab, [{"slot": "1", "endpoint_id": "Test", "transport": initial}] if initial else [])
    lab.runtime.physical_phones.catalog.profiles["fanvil/x3u-pro"][0]["capabilities"]["disable_lines"] = True
    old = await editor(lab, lab.target)
    old_rows = old["data_schema"]({})["physical_bindings"]
    new_rows = [{"binding": "Reception (1)", "transport": latest}] if latest else []
    saved = await submit(lab, await editor(lab, lab.target), physical_bindings=new_rows)
    assert saved["reason"] == "reconfigure_successful"
    expected = account_physical_bindings(lab.entry, "Test")
    linked = await submit(lab, old, physical_bindings=[*old_rows, {"binding": "Ingresso (ESPHome)"}])
    assert linked["reason"] == "reconfigure_successful" and lab.target.data["device_id"] == lab.device.id
    assert account_physical_bindings(lab.entry, "Test") == expected


async def test_catalog_wait_cannot_drop_another_accounts_new_desk_line(enrolled, monkeypatch):
    from custom_components.voip_stack.ha.configuration import physical_phone_validation

    lab = enrolled
    await release(lab)
    add_desk(lab, [])
    other = await account(lab, "other", "other", "209", username_source="user")
    form, newer = await editor(lab, lab.target), await editor(lab, other)
    original = physical_phone_validation.async_prepare_account_bindings

    async def concurrent_save(*args, **kwargs):
        prepared = await original(*args, **kwargs)
        monkeypatch.setattr(physical_phone_validation, "async_prepare_account_bindings", original)
        saved = await lab.hass.config_entries.subentries.async_configure(newer["flow_id"], {
            **newer["data_schema"]({}), "physical_bindings": [{"binding": "Reception (2)", "transport": "tcp"}]})
        assert saved["reason"] == "reconfigure_successful"
        return prepared

    monkeypatch.setattr(physical_phone_validation, "async_prepare_account_bindings", concurrent_save)
    result = await submit(lab, form, physical_bindings=[{"binding": "Reception (1)"}, lab.esp])
    assert result["errors"] == {"base": "invalid_phone_configuration"}
    assert "device_id" not in lab.target.data and not account_physical_bindings(lab.entry, "Test")
    assert account_physical_bindings(lab.entry, "other")[0]["slot"] == "2"


@pytest.mark.parametrize("error", ["esphome_binding_multiple", "esphome_binding_rename"])
async def test_reject_ambiguous_edits_before_changing_either_account_or_phone(enrolled, error):
    lab = enrolled
    await release(lab)
    form = await editor(lab, lab.target)
    changes = ({"physical_bindings": [lab.esp] * 2} if error == "esphome_binding_multiple"
               else {"physical_bindings": [lab.esp], "username": "new-login"})
    result = await submit(lab, form, **changes)
    assert result["type"] == "form" and result["errors"] == {"base": error}
    assert lab.target.data["username"] == "Test" and not lab.target.data.get("device_id")
    assert "endpoint_id" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]


async def test_two_account_editors_cannot_take_the_same_device(enrolled):
    lab = enrolled
    await release(lab)
    kitchen = await account(lab, "kitchen", "kitchen", "202", username_source="user")
    other = await editor(lab, kitchen)
    create = await editor(lab)
    assert options(other)
    result = await submit(lab, await editor(lab, lab.target), physical_bindings=[lab.esp])
    assert result["reason"] == "reconfigure_successful"
    stale = await submit(lab, other, physical_bindings=[lab.esp])
    assert stale["errors"] == {"base": "esphome_binding_invalid"}
    assert not options(stale) and not kitchen.data.get("device_id")
    stale_create = await submit(lab, create, name="Lobby", username="lobby", physical_bindings=[lab.esp])
    assert stale_create["errors"] == {"base": "esphome_binding_invalid"}
    assert set(lab.entry.subentries) == {lab.target.subentry_id, kitchen.subentry_id}
    assert phone_subentry(lab).subentry_id == lab.target.subentry_id


async def test_unrelated_edit_in_older_form_never_detaches_or_reattaches_an_esp(enrolled):
    lab = enrolled
    await release(lab)
    older = await editor(lab, lab.target)
    assert older["data_schema"]({})["physical_bindings"] == []
    await submit(lab, await editor(lab, lab.target), physical_bindings=[lab.esp])
    result = await submit(lab, older, name="Test upstairs")
    assert result["reason"] == "reconfigure_successful"
    assert phone_subentry(lab).data["name"] == "Test upstairs"
    linked = await editor(lab, lab.target)
    assert linked["data_schema"]({})["physical_bindings"]
    await submit(lab, await editor(lab, lab.target), physical_bindings=[])
    result = await submit(lab, linked, name="Test")
    assert result["reason"] == "reconfigure_successful"
    assert not lab.target.data.get("device_id")
    assert "endpoint_id" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]


async def test_catalog_wait_cannot_undo_a_concurrent_assignment(enrolled, monkeypatch):
    from custom_components.voip_stack.ha.configuration import physical_phone_validation

    lab = enrolled
    await release(lab)
    older = await editor(lab, lab.target)
    other = await editor(lab, lab.target)
    original = physical_phone_validation.async_prepare_account_bindings

    async def concurrent_save(*args, **kwargs):
        prepared = await original(*args, **kwargs)
        monkeypatch.setattr(physical_phone_validation, "async_prepare_account_bindings", original)
        saved = await lab.hass.config_entries.subentries.async_configure(
            other["flow_id"], {**other["data_schema"]({}), "physical_bindings": [lab.esp]})
        assert saved["reason"] == "reconfigure_successful"
        return prepared

    monkeypatch.setattr(physical_phone_validation, "async_prepare_account_bindings", concurrent_save)
    stale = await submit(lab, older, name="Stale title")
    assert stale["errors"] == {"base": "esphome_binding_invalid"}
    assert phone_subentry(lab).data["name"] == "Test"
    assert lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]["endpoint_id"] == "Test"


async def test_offline_unlink_keeps_the_account_and_clears_only_the_ha_line_on_reconnect(enrolled):
    lab = enrolled
    await release(lab)
    await submit(lab, await editor(lab, lab.target), physical_bindings=[lab.esp])
    lab.native.runtime_data.available = False
    lab.sent.clear()
    form = await editor(lab, lab.target)
    assert form["data_schema"]({})["physical_bindings"][0]["binding"] == lab.esp["binding"]
    result = await submit(lab, form, physical_bindings=[])
    assert result["reason"] == "reconfigure_successful"
    assert not lab.sent and "release_mac" in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]
    lab.native.runtime_data.available = True
    await lab.controller.async_sync()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    await lab.controller.async_sync()
    assert lab.sent == [("reset_account", {"account_id": "ha"})]
    assert lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id] == {"origin_entry_id": lab.native.entry_id}
    assert set(lab.entry.subentries) == {lab.target.subentry_id}


async def test_ha_update_failure_cannot_publish_the_prepared_binding(enrolled, monkeypatch):
    from custom_components.voip_stack.ha.configuration.phone_flow import PhoneSubentryFlowHandler

    lab = enrolled
    await release(lab)
    form = await editor(lab, lab.target)
    lab.sent.clear()

    def reject_update(self, entry, subentry, *, data, title, reason):
        assert data["device_id"] == lab.device.id
        assert "endpoint_id" not in entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]
        raise RuntimeError("Account update failed")

    monkeypatch.setattr(PhoneSubentryFlowHandler, "async_update_and_abort", reject_update)
    with pytest.raises(RuntimeError, match="Account update failed"):
        await submit(lab, form, physical_bindings=[lab.esp])
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert not lab.sent and "device_id" not in lab.target.data
    assert "endpoint_id" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]


@pytest.mark.parametrize("with_esp", [False, True])
async def test_release_never_disconnects_a_desk_client_on_the_same_address(enrolled, with_esp):
    from unittest.mock import AsyncMock

    from custom_components.voip_stack.core import sip
    from custom_components.voip_stack.core.sip_auth import build_digest_authorization
    from custom_components.voip_stack.drivers.sip.sip_capabilities import probe_contact
    from .test_managed_phones_ha import phone_record
    from .test_sip_account_username_identity_ha import register_client
    from .test_sip_capabilities_ha import CAPS

    lab = enrolled
    await release(lab)
    assert ("reset_account", {"account_id": "ha"}) in lab.sent
    await submit(lab, await editor(lab, lab.target), physical_bindings=[lab.esp])
    phone = phone_record(lab)
    lab.sent.clear()
    await register_client(lab, phone, host=phone.api_host)
    desk, = lab.registrar.registered_contacts("Test")
    reply = sip.parse_message(sip.build_response(200, "OK", [("Content-Type", "application/sdp")], CAPS))
    manager = SimpleNamespace(async_options=AsyncMock(return_value=reply))
    assert await probe_contact(lab.registrar, manager, "Test", desk.capability_generation, current_owners=lambda: True)
    await lab.controller.async_sync()
    assert not lab.sent
    if with_esp:
        uri = "sip:127.0.0.1:5060"
        auth = build_digest_authorization(challenge_header=lab.registrar._challenge()[1],
            username=phone.username, password=phone.password, method="REGISTER", uri=uri)
        request = sip.parse_message(sip.build_request("REGISTER", uri, [
            ("Via", "SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bK-esp;rport"),
            ("From", "<sip:Test@127.0.0.1>;tag=esp"), ("To", "<sip:Test@127.0.0.1>"),
            ("Call-ID", "esp-register"), ("CSeq", "1 REGISTER"),
            ("Contact", "<sip:esphome-ha@127.0.0.2:5060;transport=udp>"),
            ("User-Agent", "ESPHome-VoIP-Stack"), ("Expires", "120"), ("Authorization", auth)]))
        assert (await lab.registrar.handle_register(request, (phone.api_host, 5060), "UDP")).status == 200
        esp, = [c for c in lab.registrar.registered_contacts("Test") if c.source_port == 5060]
        assert await probe_contact(lab.registrar, manager, "Test", esp.capability_generation, current_owners=lambda: True)
        await lab.controller.async_sync()
        await lab.controller.async_sync()
        assert lab.sent == [("select_line", {"line": "ha"})]
    await submit(lab, await editor(lab, lab.target), physical_bindings=[])
    assert lab.registrar.registered_contacts("Test") == (desk,)
    assert lab.sent[-1] == ("reset_account", {"account_id": "ha"})


async def test_removing_an_assigned_esp_does_not_remove_the_existing_account(enrolled):
    from homeassistant.helpers import device_registry as dr

    lab = enrolled
    await release(lab)
    lab.hass.states.async_set("person.alex", "home")
    await submit(lab, await editor(lab, lab.target), person="person.alex", physical_bindings=[lab.esp])
    password = lab.target.data["password"]
    dr.async_get(lab.hass).async_remove_device(lab.device.id)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert lab.target.subentry_id in lab.entry.subentries
    assert "managed_esphome" not in lab.target.data
    assert lab.target.data["person"] == "person.alex"
    assert lab.registrar.accounts["test"].password == password
    assert not options(await editor(lab, lab.target))
