"""One physical ESP can register multiple independent SIP accounts."""

from types import SimpleNamespace
import json

import pytest
from aioesphomeapi import UserService
from aioesphomeapi.model import SupportsResponseType

from .test_esphome_binding_form_ha import (
    custom_integration_path as custom_integration_path,
    editor, enrolled as enrolled, managed as managed, options, phone_lab as phone_lab, submit,
)
from .test_account_settings_transactions_ha import account

pytestmark = pytest.mark.ha
FULL = "Ingresso, lines in use: 2 of 2 (ESPHome)"


@pytest.fixture
async def two_lines(enrolled):
    lab = enrolled
    native = lab.native.runtime_data
    actions = native.services
    for name in ("get_sip_accounts", "unregister_account"):
        key = max(actions) + 1
        actions[key] = UserService(name=name, key=key, args=[],
            supports_response=SupportsResponseType.ONLY if name == "get_sip_accounts" else None)
    lab.slots = {"capacity": 2, "lines": [line("ha", "Ingresso")]}
    original = native.client.execute_service

    async def execute(service, data, **kwargs):
        if service.name == "get_sip_accounts":
            assert kwargs["return_response"]
            return SimpleNamespace(success=True, response_data=json.dumps(lab.slots).encode())
        await original(service, data)
        if service.name in ("set_account", "reset_account"):
            lab.slots["lines"] = [s for s in lab.slots["lines"] if s["id"] != data["account_id"]]
            if service.name == "set_account":
                lab.slots["lines"].append(line(data["account_id"], data["username"]))

    native.client.execute_service = execute
    await lab.controller.async_sync()
    lab.sent.clear()
    return lab


def line(identity, username):
    return {"id": identity, "username": username, "registrar": "127.0.0.1",
            "state": "connected", "selected": identity == "ha"}


async def assign(lab, row):
    form = await editor(lab, row)
    assert options(form) == ["Ingresso (ESPHome)"]
    result = await submit(lab, form, physical_bindings=[lab.esp])
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    return lab.entry.subentries[row.subentry_id]


async def test_second_managed_line_does_not_move_the_first(two_lines):
    lab = two_lines
    second = await assign(lab, lab.target)
    assert lab.entry.subentries[lab.automatic.subentry_id].data["device_id"] == lab.device.id
    assert {s["id"]: s["username"] for s in lab.slots["lines"]} == {"ha": "Ingresso", "ha:2": "Test"}
    assert [(item["account_id"], item["transport"], item["persist"]) for action, item in lab.sent
            if action == "set_account"] == [("ha:2", "auto", True)]
    assert not {action for action, _ in lab.sent} & {"reset_account", "select_line", "register_ha_account"}
    assert options(await editor(lab)) == [FULL]
    for row in (lab.automatic, second):
        assert (await editor(lab, row))["data_schema"]({})["physical_bindings"][0]["binding"] == lab.esp["binding"]
    lab.sent.clear()
    await lab.controller.async_sync()
    assert lab.sent == []
    await submit(lab, await editor(lab, second), physical_bindings=[])
    assert [(s["id"], s["username"]) for s in lab.slots["lines"]] == [("ha", "Ingresso")]
    assert ("reset_account", {"account_id": "ha:2"}) in lab.sent


async def test_no_assignment_over_a_manual_line_or_stale_form(two_lines):
    lab = two_lines
    stale = await editor(lab, lab.target)
    assert options(stale)
    lab.slots["lines"].append(line("work", "Remote"))
    result = await submit(lab, stale, physical_bindings=[lab.esp])
    assert result["errors"]["base"] == "esphome_binding_full"
    full = await editor(lab, lab.target)
    assert options(full) == [FULL]
    result = await submit(lab, full, physical_bindings=[lab.esp])
    assert result["errors"] == {"base": "esphome_binding_full"}
    assert not lab.sent


async def test_keeps_other_line_when_removed_while_offline(two_lines):
    lab = two_lines
    second = await assign(lab, lab.target)
    lab.native.runtime_data.available = False
    lab.sent.clear()
    lab.hass.config_entries.async_remove_subentry(lab.entry, second.subentry_id)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert not lab.sent
    lab.native.runtime_data.available = True
    await lab.controller.async_sync()
    assert [data["account_id"] for action, data in lab.sent if action == "reset_account"] == ["ha:2"]
    assert lab.slots["lines"] == [line("ha", "Ingresso")]


async def test_keep_second_when_primary_detached_and_restore_primary(two_lines):
    lab = two_lines
    second = await assign(lab, lab.target)
    await submit(lab, await editor(lab, lab.automatic), physical_bindings=[])
    assert lab.slots["lines"] == [line("ha:2", "Test")]
    assert (await editor(lab, second))["data_schema"]({})["physical_bindings"]
    lab.sent.clear()
    await assign(lab, lab.entry.subentries[lab.automatic.subentry_id])
    assert {row["id"] for row in lab.slots["lines"]} == {"ha", "ha:2"}
    assert not any(d.get("account_id") == "ha:2" for _, d in lab.sent)


async def test_configured_capacity_and_independent_removal(two_lines):
    lab = two_lines
    lab.slots["capacity"] = 4
    lab.slots["lines"].append(line("office", "External"))
    second = await assign(lab, lab.target)
    third = await account(lab, "Third", "Third", "203", username_source="user")
    await assign(lab, third)
    assert options(await editor(lab)) == ["Ingresso, lines in use: 4 of 4 (ESPHome)"]
    await submit(lab, await editor(lab, second), physical_bindings=[])
    assert {s["id"]: s["username"] for s in lab.slots["lines"]} == {
        "ha": "Ingresso", "ha:3": "Third", "office": "External"}
    assert not any(d.get("account_id") == "office" for _, d in lab.sent)


async def test_new_account_and_disabling_it_preserve_the_other_line(two_lines):
    lab = two_lines
    form = await editor(lab)
    assert options(form) == ["Ingresso (ESPHome)"]
    result = await submit(lab, form, name="Kitchen", username="kitchen", extension="204",
                          physical_bindings=[lab.esp], allow_external_calls=False)
    assert result["type"] == "create_entry"
    assert {row["username"] for row in lab.slots["lines"]} == {"Ingresso", "kitchen"}
    second, = [r for r in lab.entry.subentries.values() if r.unique_id == "phone:kitchen"]
    lab.sent.clear()
    await submit(lab, await editor(lab, second), enabled=False)
    assert lab.sent == [("unregister_account", {"account_id": "ha:2"})]
    assert options(await editor(lab)) == [FULL]
    lab.sent.clear()
    await submit(lab, await editor(lab, lab.entry.subentries[second.subentry_id]), enabled=True)
    assert ("register_account", {"account_id": "ha:2"}) in lab.sent
    assert all(data.get("account_id") == "ha:2" for _, data in lab.sent)


async def test_concurrent_forms_cannot_take_the_last_line_twice(two_lines):
    lab = two_lines
    stale = await editor(lab)
    await assign(lab, lab.target)
    lab.sent.clear()
    result = await submit(lab, stale, name="Kitchen", username="kitchen", extension="204",
                          physical_bindings=[lab.esp], allow_external_calls=False)
    assert result.get("errors") == {"base": "esphome_binding_full"}
    assert not any(row.unique_id == "phone:kitchen" for row in lab.entry.subentries.values())
    assert not lab.sent


async def test_handset_with_one_line_in_use_is_shown_as_full(two_lines):
    lab = two_lines
    lab.slots = {"capacity": 1, "lines": [line("ha", "Ingresso")]}
    lab.hass.config.language = "it"
    assert options(await editor(lab, lab.target)) == ["Ingresso, linee occupate: 1 su 1 (ESPHome)"]
    assert options(await editor(lab, lab.automatic)) == ["Ingresso (ESPHome)"]
    assert lab.sent == []


@pytest.mark.parametrize("broken", [
    {"capacity": 5, "lines": []},
    {"capacity": 3, "lines": [line("ha", "Ingresso")] * 2},
    {"capacity": 2, "lines": [{"id": "ha"}]},
])
async def test_unknown_capacity_does_not_offer_extra_phones(two_lines, broken):
    lab = two_lines
    lab.slots = broken
    assert not options(await editor(lab, lab.target))
    assert options(await editor(lab, lab.automatic))
    assert lab.sent == []


async def test_disconnect_during_submit_cannot_spend_stale_capacity(two_lines):
    lab = two_lines
    form = await editor(lab, lab.target)
    assert options(form)
    native = lab.native.runtime_data
    original = native.client.execute_service

    async def interrupted(service, data, **kwargs):
        response = await original(service, data, **kwargs)
        native.available = False
        return response

    native.client.execute_service = interrupted
    result = await submit(lab, form, physical_bindings=[lab.esp])
    assert result["errors"] == {"base": "esphome_binding_invalid"}
    assert lab.device.id not in lab.controller.line_capacity
    assert not lab.sent


async def test_handset_with_only_manual_accounts_reports_state_without_enrollment(managed):
    lab = managed
    native = lab.native.runtime_data
    native.services = {key: action for key, action in native.services.items()
                       if action.name != "register_ha_account"}
    native.services[42] = UserService(name="get_sip_accounts", key=42, args=[], supports_response=SupportsResponseType.ONLY)
    manual = line("work", "Office")

    async def execute(service, data, **kwargs):
        assert service.name == "get_sip_accounts" and not data and kwargs["return_response"]
        return SimpleNamespace(success=True, response_data=json.dumps({"capacity": 1, "lines": [manual]}).encode())

    native.client.execute_service = execute
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert lab.controller.line_inventory[lab.device.id] == (manual,)
    assert not lab.entry.subentries and not lab.sent
    native.available = False
    await lab.controller.async_read_lines()
    assert lab.controller.line_inventory[lab.device.id] is None


@pytest.mark.parametrize("during_lookup", [False, True])
async def test_removed_account_aborts_before_or_during_phone_options(two_lines, monkeypatch, during_lookup):
    from custom_components.voip_stack.ha.configuration import physical_phone

    lab = two_lines
    form = await editor(lab, lab.target)
    original = physical_phone.async_account_physical_binding_options

    def remove_account():
        lab.hass.config_entries.async_remove_subentry(lab.entry, lab.target.subentry_id)

    async def lookup(*args):
        assert during_lookup
        result = await original(*args)
        remove_account()
        return result

    monkeypatch.setattr(physical_phone, "async_account_physical_binding_options", lookup)
    if not during_lookup:
        remove_account()
    result = await submit(lab, form, physical_bindings=[lab.esp])
    assert result["type"] == "abort" and result["reason"] == "account_changed"
    assert lab.target.subentry_id not in lab.entry.subentries and not lab.sent


@pytest.mark.parametrize("remove", [False, True])
async def test_edit_cannot_replay_an_account_changed_during_inventory_io(two_lines, remove):
    lab = two_lines
    form = await editor(lab, lab.target)
    native = lab.native.runtime_data
    original = native.client.execute_service

    async def concurrent(service, data, **kwargs):
        native.client.execute_service = original
        if remove:
            lab.hass.config_entries.async_remove_subentry(lab.entry, lab.target.subentry_id)
        else:
            lab.hass.config_entries.async_update_subentry(lab.entry, lab.target, data={
                **lab.target.data, "enabled": False, "password": "replacement"})
        return await original(service, data, **kwargs)

    native.client.execute_service = concurrent
    result = await submit(lab, form, physical_bindings=[lab.esp])
    assert result["type"] == "abort" and result["reason"] == "account_changed"
    if not remove:
        assert lab.target.data["enabled"] is False
        assert lab.target.data["password"] == "replacement"
    assert not lab.sent


async def test_reconciles_a_stale_identity_without_rewriting_a_healthy_line(two_lines):
    lab = two_lines
    await assign(lab, lab.target)
    lab.sent.clear()
    lab.slots["lines"][1]["username"] = "Outdated"
    await lab.controller.async_sync()
    assert [payload["username"] for action, payload in lab.sent if action == "set_account"] == ["Test"]
    assert lab.slots["lines"][1]["username"] == "Test"
    lab.sent.clear()
    await lab.controller.async_sync()
    assert not lab.sent


async def test_first_slot_does_not_displace_a_manual_registration(two_lines):
    lab = two_lines
    await assign(lab, lab.target)
    await submit(lab, await editor(lab, lab.automatic), physical_bindings=[])
    lab.slots["lines"].append(line("work", "Remote"))
    lab.sent.clear()
    full = await editor(lab, lab.automatic)
    assert options(full) == [FULL]
    result = await submit(lab, full, physical_bindings=[lab.esp])
    assert result["errors"] == {"base": "esphome_binding_full"} and not lab.sent


async def test_disabled_line_reserves_a_slot_without_repeated_commands(two_lines):
    lab = two_lines
    result = await submit(lab, await editor(lab, lab.target), enabled=False, physical_bindings=[lab.esp])
    assert result["reason"] == "reconfigure_successful"
    lab.sent.clear()
    await lab.controller.async_sync()
    await lab.controller.async_sync()
    assert not lab.sent
    assert options(await editor(lab)) == [FULL]


@pytest.mark.parametrize("missing", ["register_account", "unregister_account"])
async def test_second_line_requires_independent_registration_controls(two_lines, missing):
    lab = two_lines
    form = await editor(lab, lab.target)
    assert options(form)
    native = lab.native.runtime_data
    native.services = {key: action for key, action in native.services.items() if action.name != missing}
    result = await submit(lab, form, physical_bindings=[lab.esp])
    assert result["errors"] == {"base": "esphome_binding_invalid"}
    assert not options(result) and not lab.sent


async def test_swapping_to_manual_only_firmware_still_reports_registrations(two_lines):
    lab = two_lines
    native = lab.native.runtime_data
    native.services = {key: action for key, action in native.services.items()
                       if action.name not in ("register_ha_account", "set_ha_display_name")}
    manual = line("manual", "Other")
    lab.slots["lines"] = [manual]
    lab.controller.schedule()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert lab.controller.line_inventory[lab.device.id] == (manual,)
    assert not options(await editor(lab, lab.target))
    assert not any(action in ("set_account", "reset_account", "register_account") for action, _ in lab.sent)


async def test_an_unknown_extra_slot_never_authorizes_reset(two_lines):
    lab = two_lines
    lab.slots["lines"].append(line("ha:2", "Another"))
    await lab.controller.async_sync()
    assert not lab.sent
    assert options(await editor(lab, lab.target)) == [FULL]


async def test_replacement_hardware_does_not_inherit_pending_line_reset(two_lines):
    from dataclasses import replace
    from homeassistant.helpers import device_registry as dr

    lab = two_lines
    extra = await assign(lab, lab.target)
    lab.native.runtime_data.available = False
    await submit(lab, await editor(lab, extra), physical_bindings=[])
    lab.sent.clear()
    mac = "84:cc:bb:00:00:02"
    native = lab.native.runtime_data
    native.device_info = replace(native.device_info, mac_address=mac)
    dr.async_get(lab.hass).async_update_device(lab.device.id, new_connections={(dr.CONNECTION_NETWORK_MAC, mac)})
    native.available = True
    lab.controller.schedule()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert not any(action in ("set_account", "reset_account", "unregister_account") for action, _ in lab.sent)
    assert "ha:2" in {row["id"] for row in lab.slots["lines"]}


async def test_restoring_a_smaller_pool_does_not_spend_a_free_slot_twice(two_lines):
    lab = two_lines
    lab.slots["capacity"] = 4
    await assign(lab, lab.target)
    await assign(lab, await account(lab, "Third", "Third", "203", username_source="user"))
    lab.sent.clear()
    lab.slots = {"capacity": 3, "lines": [line("ha", "Ingresso"), line("work", "Remote")]}
    await lab.controller.async_sync()
    assert [payload["account_id"] for action, payload in lab.sent if action == "set_account"] == ["ha:2"]
    assert {row["id"] for row in lab.slots["lines"]} == {"ha", "ha:2", "work"}


async def test_disabled_line_does_not_reconnect_on_a_reused_session(two_lines):
    lab = two_lines
    second = await assign(lab, lab.target)
    await submit(lab, await editor(lab, second), enabled=False)
    lab.slots["lines"][1]["state"] = "disconnected"
    await lab.controller.async_read_lines()
    lab.sent.clear()
    lab.slots["lines"][1]["state"] = "connected"
    await lab.controller.async_read_lines()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    await lab.controller.async_sync()
    assert lab.sent == [("unregister_account", {"account_id": "ha:2"})]


async def test_reserving_a_disabled_line_never_confers_authority_over_another_client(two_lines):
    lab = two_lines
    await submit(lab, await editor(lab, lab.target), enabled=False, physical_bindings=[lab.esp])
    assert not lab.sent
    lab.slots["lines"].append(line("ha:2", "Other"))
    await lab.controller.async_sync()
    await submit(lab, await editor(lab, lab.target), physical_bindings=[])
    assert not lab.sent
    assert {row["username"] for row in lab.slots["lines"]} == {"Ingresso", "Other"}


async def test_immediate_readback_can_precede_the_sip_worker(two_lines):
    lab = two_lines
    native = lab.native.runtime_data
    original = native.client.execute_service

    async def queued(service, data, **kwargs):
        if service.name == "set_account":
            lab.sent.append((service.name, dict(data)))
            return
        return await original(service, data, **kwargs)

    native.client.execute_service = queued
    await assign(lab, lab.target)
    await lab.controller.async_sync()
    lab.slots["lines"].append(line("ha:2", "Test"))
    await lab.controller.async_sync()
    assert [action for action, _ in lab.sent] == ["set_account", "register_account"]


async def test_immediate_detach_supersedes_an_unapplied_set(two_lines):
    lab = two_lines
    native = lab.native.runtime_data
    original = native.client.execute_service

    async def queued(service, data, **kwargs):
        if service.name == "set_account":
            lab.sent.append((service.name, dict(data)))
            return
        return await original(service, data, **kwargs)

    native.client.execute_service = queued
    second = await assign(lab, lab.target)
    await submit(lab, await editor(lab, second), physical_bindings=[])
    await lab.controller.async_sync()
    assert [action for action, _ in lab.sent] == ["set_account", "register_account", "reset_account"]
