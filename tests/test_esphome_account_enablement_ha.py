"""Disable and restore one managed ESP line through the native SIP editor."""

from types import SimpleNamespace

from aioesphomeapi import UserService, UserServiceArg, UserServiceArgType
import pytest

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
