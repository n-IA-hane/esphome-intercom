"""Disable and restore one managed ESP line through the native SIP editor."""

from types import SimpleNamespace

from aioesphomeapi import UserService, UserServiceArg, UserServiceArgType
import pytest

from custom_components.voip_stack.ha.configuration.managed_phones import CONF_ESPHOME_ENROLLMENTS
from .test_esphome_binding_form_ha import editor, enrolled as enrolled, release, submit
from .test_managed_phones_ha import (
    bind_account,
    custom_integration_path as custom_integration_path,
    managed as managed,
    phone_lab as phone_lab,
    phone_record,
)

pytestmark = pytest.mark.ha


def add_unregister(lab):
    services = lab.native.runtime_data.services
    key = max(services) + 1
    services[key] = UserService(name="unregister_account", key=key,
        args=[UserServiceArg(name="account_id", type=UserServiceArgType.STRING)])


async def test_assignment_to_disabled_account_delays_credentials_until_enabled(enrolled):
    lab = enrolled
    await release(lab)
    lab.sent.clear()
    result = await submit(lab, await editor(lab, lab.target), enabled=False, physical_bindings=[lab.esp])
    assert result.get("reason") == "reconfigure_successful"
    assert not phone_record(lab).active and not lab.registrar.accounts["test"].enabled
    assert not lab.sent
    result = await submit(lab, await editor(lab, lab.target), enabled=True)
    assert result.get("reason") == "reconfigure_successful"
    await lab.controller.async_sync()
    assert [action for action, _ in lab.sent] == ["set_ha_display_name", "set_account", "register_ha_account"]
    assert lab.sent[1][1]["username"] == "Test"
    assert phone_record(lab).active and lab.registrar.accounts["test"].enabled


async def assign_offline(lab, *, enabled, create=False):
    """Keep the original SIP account while moving its offline ESP to a different one."""
    previous = phone_record(lab)
    lab.sent.clear()
    lab.native.runtime_data.available = False
    result = await submit(lab, await editor(lab, lab.automatic), physical_bindings=[])
    assert result["reason"] == "reconfigure_successful"
    assert lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]["release_mac"] == previous.mac
    if create:
        result = await submit(lab, await editor(lab), name="Meeting", username="meeting", extension="203",
                              enabled=enabled, physical_bindings=[lab.esp])
        assert result["type"] == "create_entry"
    else:
        result = await submit(lab, await editor(lab, lab.target), enabled=enabled, physical_bindings=[lab.esp])
        assert result["reason"] == "reconfigure_successful"
    assert not lab.sent and lab.registrar.accounts[previous.username.casefold()].enabled
    return phone_record(lab)


@pytest.mark.parametrize("create", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
async def test_offline_assignment_clears_previous_line_before_any_delivery(enrolled, enabled, create):
    from custom_components.voip_stack.ha.device.esphome_provisioning import EspHomeProvisioner
    from .test_managed_phones_ha import phone_subentry

    lab = enrolled
    phone = await assign_offline(lab, enabled=enabled, create=create)
    assert phone.active is enabled and phone.username == ("meeting" if create else "Test")
    # A restart must not lose the old line while the new owner is offline.
    await lab.controller.async_close()
    lab.controller = lab.runtime.phone_provisioning = EspHomeProvisioner(lab.hass, lab.entry)
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert not lab.sent
    lab.native.runtime_data.available = True
    await lab.controller.async_sync()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    await lab.controller.async_sync()
    assert lab.sent and lab.sent[0] == ("reset_account", {"account_id": "ha"})
    receipt = lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]
    assert "release_mac" not in receipt and receipt["endpoint_id"] == phone.endpoint_id
    if not enabled:
        assert len(lab.sent) == 1
        await submit(lab, await editor(lab, phone_subentry(lab)), enabled=True)
        await lab.controller.async_sync()
    assert [action for action, _ in lab.sent] == [
        "reset_account", "set_ha_display_name", "set_account", "register_ha_account"]
    assert lab.sent[2][1]["username"] == phone.username and lab.sent[2][1]["account_id"] == "ha"


async def test_explicit_reenrollment_after_offline_deletion_waits_for_reset(enrolled, monkeypatch):
    from unittest.mock import AsyncMock

    lab = enrolled
    old = phone_record(lab)
    manager = lab.hass.config_entries
    monkeypatch.setattr(manager, "async_reload", AsyncMock(return_value=True))
    lab.native.runtime_data.available = False
    lab.sent.clear()
    await release(lab)
    assert lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]["release_mac"] == old.mac
    menu = await manager.flow.async_init("voip_stack", context={
        "source": "reconfigure", "entry_id": lab.entry.entry_id})
    form = await manager.flow.async_configure(menu["flow_id"], {"next_step_id": "esphome_enrollment"})
    result = await manager.flow.async_configure(form["flow_id"], {"device_id": lab.device.id})
    assert result["reason"] == "reconfigure_successful"
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert not lab.sent
    lab.native.runtime_data.available = True
    await lab.controller.async_sync()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    await lab.controller.async_sync()
    assert [action for action, _ in lab.sent] == [
        "reset_account", "set_ha_display_name", "set_account", "register_ha_account"]
    assert lab.sent[0][1] == {"account_id": "ha"}
    assert phone_record(lab).password != old.password
    assert "release_mac" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]


@pytest.mark.parametrize("failure", ["error", "missing_reset", "changed_mac", "changed_client", "unlink"])
async def test_reset_must_complete_on_the_same_phone_before_reassignment(enrolled, failure):
    from dataclasses import replace

    lab = enrolled
    phone = await assign_offline(lab, enabled=True)
    native = lab.native.runtime_data
    execute, services, info = native.client.execute_service, native.services, native.device_info
    if failure == "unlink":
        form = await editor(lab, lab.target)

    async def interrupted(service, data):
        await execute(service, data)
        if service.name != "reset_account":
            return
        if failure == "changed_client":
            native.client = SimpleNamespace(is_connected=True, execute_service=execute)
        elif failure == "unlink":
            native.available = False
            result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {
                **form["data_schema"]({}), "physical_bindings": []})
            assert result["reason"] == "reconfigure_successful"
            raise RuntimeError("The old API connection was closed")
        elif failure == "error":
            raise RuntimeError("Could not clear the managed line")

    native.client.execute_service = interrupted
    if failure == "missing_reset":
        native.services = {key: action for key, action in services.items() if action.name != "reset_account"}
    elif failure == "changed_mac":
        native.device_info = replace(info, mac_address="84:C7:BB:00:00:02")
    native.available = True
    await lab.controller.async_sync()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    expected = [] if failure in ("missing_reset", "changed_mac") else ["reset_account"]
    assert [action for action, _ in lab.sent] == expected
    receipt = lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]
    assert receipt["release_mac"] == phone.mac
    assert ("endpoint_id" in receipt) is (failure != "unlink")
    lab.sent.clear()
    native.client.execute_service = execute
    native.services, native.device_info, native.available = services, info, True
    await lab.controller.async_sync()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    await lab.controller.async_sync()
    expected = [] if failure == "unlink" else ["set_ha_display_name", "set_account", "register_ha_account"]
    assert [action for action, _ in lab.sent] == ["reset_account", *expected]
    assert lab.sent[0][1] == {"account_id": "ha"}
    assert "release_mac" not in lab.entry.data[CONF_ESPHOME_ENROLLMENTS][lab.device.id]


@pytest.mark.parametrize("supports_unregister", [False, True])
async def test_disable_keeps_saved_line_and_reenables_exactly_once(enrolled, supports_unregister):
    lab = enrolled
    if supports_unregister:
        add_unregister(lab)
    record = phone_record(lab)
    await bind_account(lab, record)
    assert lab.registrar.registered_contacts(record.username)
    lab.sent.clear()
    await submit(lab, await editor(lab, lab.automatic), enabled=False)
    await lab.controller.async_sync()
    assert not lab.registrar.registered_contacts(record.username)
    assert not phone_record(lab).active and phone_record(lab).password == record.password
    expected = [("unregister_account", {"account_id": "ha"})] if supports_unregister else []
    assert lab.sent == expected
    await submit(lab, await editor(lab, lab.automatic), enabled=True)
    await lab.controller.async_sync()
    assert lab.sent == [*expected, ("register_ha_account", {})]
    assert phone_record(lab).active


async def test_disabled_reconnect_never_provisions_until_enabled(enrolled):
    lab = enrolled
    add_unregister(lab)
    native = lab.native.runtime_data
    native.available = False
    lab.sent.clear()
    await submit(lab, await editor(lab, lab.automatic), enabled=False)
    assert not lab.sent
    native.client = SimpleNamespace(is_connected=True, execute_service=native.client.execute_service)
    native.available = True
    await lab.controller.async_sync()
    await lab.controller.async_sync()
    assert lab.sent == [("unregister_account", {"account_id": "ha"})]
    lab.sent.clear()
    await submit(lab, await editor(lab, lab.automatic), enabled=True)
    assert [action for action, _ in lab.sent] == ["set_ha_display_name", "set_account", "register_ha_account"]


async def test_rotation_while_disabled_updates_the_managed_line_only_on_enable(enrolled, hass_admin_user):
    from homeassistant.core import Context
    from custom_components.voip_stack.ha.composition.native_services import register_native_services

    lab = enrolled
    add_unregister(lab)
    await register_native_services(lab.hass)
    phone = phone_record(lab)

    async def invoke(action):
        await lab.hass.services.async_call("voip_stack", action, {"username": phone.username},
            context=Context(user_id=hass_admin_user.id), blocking=True,
            return_response=action == "rotate_account_password")
        await lab.hass.async_block_till_done(wait_background_tasks=True)

    lab.sent.clear()
    await invoke("disable_account")
    await invoke("rotate_account_password")
    assert lab.sent == [("unregister_account", {"account_id": "ha"})]
    assert phone_record(lab).password != phone.password
    lab.sent.clear()
    await invoke("enable_account")
    await lab.controller.async_sync()
    assert [action for action, _ in lab.sent] == ["set_account", "register_ha_account"]
    assert lab.sent[0][1]["account_id"] == "ha"
    assert lab.sent[0][1]["password"] == phone_record(lab).password
