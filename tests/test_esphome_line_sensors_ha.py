"""Native SIP line projections on existing ESPHome devices."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .support.ha_frontend import prepare_frontend_dependency
from .test_esphome_binding_form_ha import editor, enrolled as enrolled, submit
from .test_esphome_multiline_ha import assign, two_lines as two_lines
from .test_esphome_provisioning_batch_ha import add_phone
from .test_managed_phones_ha import (
    account_service_device,
    custom_integration_path as custom_integration_path,
    managed as managed,
    phone_lab as phone_lab,
)

pytestmark = pytest.mark.ha


def line(identity="ha", username="Test", state="connected", selected=True):
    return {"id": identity, "username": username, "registrar": "pbx.example.org",
            "state": state, "selected": selected}


def publish(lab, lines, *, device_id=None, entry_id=None):
    from custom_components.voip_stack.ha.configuration.const import ESP_LINES_UPDATED

    async_dispatcher_send(lab.hass, ESP_LINES_UPDATED, entry_id or lab.entry.entry_id,
                          device_id or lab.device.id, lines)


def rows(lab):
    return {row.entity_id: row for row in er.async_entries_for_config_entry(
        er.async_get(lab.hass), lab.entry.entry_id) if row.translation_key == "esphome_line"}


@asynccontextmanager
async def sensor_platform(lab):
    from custom_components.voip_stack.ha.composition.phonebook import entry_phonebook

    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source",
                                       "network", "stream", "web_rtc", "stt", "tts", "voip_stack"})
    prepare_frontend_dependency(lab.hass)
    entry_phonebook(lab.hass, lab.runtime)
    lab.entry.mock_state(lab.hass, ConfigEntryState.LOADED)
    await lab.hass.config_entries.async_forward_entry_setups(lab.entry, ["sensor"])
    try:
        await lab.hass.async_block_till_done()
        yield lab
    finally:
        assert await lab.hass.config_entries.async_unload_platforms(lab.entry, ["sensor"])


@pytest.fixture
async def line_sensors(managed, request):
    managed.controller.line_inventory[managed.device.id] = getattr(request, "param", (line(),))
    async with sensor_platform(managed) as lab:
        yield lab


async def test_verified_handset_inventory_reaches_the_device_page(two_lines):
    from homeassistant.helpers.translation import async_get_translations

    two_lines.hass.config.language = "it"
    async with sensor_platform(two_lines) as lab:
        original, = rows(lab).values()
        assert original.device_id == lab.device.id
        assert original.original_name == "Linea SIP Ingresso (HA)"
        messages = await async_get_translations(lab.hass, "it", "entity", {"voip_stack"})
        prefix = "component.voip_stack.entity.sensor.esphome_line."
        assert messages[prefix + "state.connected"] == "Registrata"
        assert messages[prefix + "state_attributes.selected.name"] == "Linea predefinita"
        lab.slots["lines"].append(line("work", "Remote", selected=False))
        await lab.controller.async_read_lines(lab.device.id)
        await lab.hass.async_block_till_done()
        second, = rows(lab).keys() - {original.entity_id}
        assert lab.hass.states.get(second).attributes["registrar"] == "pbx.example.org"
        lab.native.runtime_data.available = False
        await lab.controller.async_read_lines(lab.device.id)
        assert lab.hass.states.get(second).state == "unavailable"
        lab.native.runtime_data.available = True
        lab.slots["lines"].clear()
        await lab.controller.async_read_lines(lab.device.id)
        await lab.hass.async_block_till_done()
        assert not rows(lab) and lab.hass.states.get(second) is None
        assert lab.controller.line_inventory[lab.device.id] == ()


async def test_native_account_editor_adds_and_removes_only_the_extra_handset_sensor(two_lines):
    async with sensor_platform(two_lines) as lab:
        original, = rows(lab)
        extra = await assign(lab, lab.target)
        assert {item["id"] for item in lab.slots["lines"]} == {"ha", "ha:2"}
        added, = rows(lab).keys() - {original}
        assert lab.hass.states.get(added).attributes["username"] == "Test"
        await submit(lab, await editor(lab, extra), physical_bindings=[])
        assert list(rows(lab)) == [original]
        assert lab.hass.states.get(added) is None


async def test_cached_and_dynamic_lines_keep_native_device_ownership(line_sensors):
    from custom_components.voip_stack.ha.device.esphome_actions import (
        async_resolve_source_device, async_resolve_target_device,
    )
    from custom_components.voip_stack.ha.runtime.esphome_inventory import verified_action_names

    lab = line_sensors
    original, = rows(lab).values()
    assert original.device_id == lab.device.id
    assert original.platform == "voip_stack" and original.config_subentry_id is None
    assert original.original_name == "SIP line Test (HA)"
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    devices = dr.async_get(lab.hass)
    hardware = devices.async_update_device(lab.device.id, name_by_user="Door panel")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    service = account_service_device(lab)
    actions = verified_action_names(lab.native, "84:c7:bb:00:00:01")
    assert "set_account" in actions
    sent = len(lab.sent)
    publish(lab, (line(), {**line("ha:2", "Office", "connecting", False),
                           "password": "forbidden", "auth_username": "private"},
                  line("provider", "Office", "disconnected", False),
                  line("ha:3", "", "disconnected", False)))
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert devices.async_get(hardware.id) == hardware
    assert account_service_device(lab) == service
    assert verified_action_names(lab.native, "84:c7:bb:00:00:01") == actions
    assert len(lab.sent) == sent
    assert len(rows(lab)) == 3
    assert all(row.device_id == hardware.id for row in rows(lab).values())
    states = {state.attributes["line_id"]: state for entity_id in rows(lab)
              if (state := lab.hass.states.get(entity_id))}
    assert {key: state.state for key, state in states.items()} == {
        "ha": "connected", "ha:2": "connecting", "provider": "disconnected"}
    attrs = states["ha:2"].attributes
    assert attrs["friendly_name"] == "Door panel SIP line Office (HA 2)"
    assert attrs["username"] == "Office" and attrs["registrar"] == "pbx.example.org"
    assert attrs["selected"] is False
    assert "password" not in attrs and "auth_username" not in attrs
    assert "forbidden" not in str(attrs) and "private" not in str(attrs)
    for selected in (service.id, hardware.id):
        source = await async_resolve_source_device(lab.hass, SimpleNamespace(data={"device_id": selected}))
        assert source["device_id"] == hardware.id and source["route_id"] == "phone_node"
    target = await async_resolve_target_device(lab.hass, SimpleNamespace(data={"entity_id": original.entity_id}))
    assert target["origin_entry_id"] == lab.native.entry_id
    assert target["entities"]["start_call_service"] == "esphome.phone_node_start_call"


async def test_offline_keeps_line_and_account_removal_only_removes_that_sensor(line_sensors):
    lab = line_sensors
    registry = er.async_get(lab.hass)
    original, = rows(lab).values()
    registry.async_update_entity(original.entity_id, new_entity_id="sensor.door_sip", name="Reception")
    await lab.hass.async_block_till_done()
    publish(lab, (line("ha:2", "Office", selected=False), line(username="New", state="disconnecting")))
    await lab.hass.async_block_till_done()
    renamed = registry.async_get("sensor.door_sip")
    assert renamed.unique_id == original.unique_id
    assert renamed.original_name == "SIP line New (HA)"
    assert renamed.name == "Reception"
    assert lab.hass.states.get(renamed.entity_id).state == "disconnecting"
    secondary, = rows(lab).keys() - {renamed.entity_id}
    publish(lab, None)
    await lab.hass.async_block_till_done()
    assert len(rows(lab)) == 2
    assert all(lab.hass.states.get(entity_id).state == "unavailable" for entity_id in rows(lab))
    publish(lab, (line("ha:2", "Office", selected=True),))
    await lab.hass.async_block_till_done()
    assert registry.async_get(renamed.entity_id) is lab.hass.states.get(renamed.entity_id) is None
    assert lab.hass.states.get(secondary).attributes["selected"] is True
    assert lab.hass.states.get(secondary).state == "connected"
    publish(lab, ())
    await lab.hass.async_block_till_done()
    assert not rows(lab) and lab.hass.states.get(secondary) is None
    assert lab.hass.states.get("sensor.phone_node_voip_state").state == "idle"
    assert dr.async_get(lab.hass).async_get(lab.device.id) == lab.device


@pytest.mark.parametrize("line_sensors", [()], indirect=True)
async def test_no_placeholder_or_foreign_device_and_manual_inventory_is_supported(line_sensors):
    lab = line_sensors
    assert not rows(lab)
    publish(lab, (line(),), entry_id=lab.native.entry_id)
    pbx, = dr.async_entries_for_config_entry(dr.async_get(lab.hass), lab.entry.entry_id)
    publish(lab, (line(),), device_id=pbx.id)
    publish(lab, (line(),), device_id="absent")
    await lab.hass.async_block_till_done()
    assert not rows(lab)
    publish(lab, (line("office", "Agent"),))
    await lab.hass.async_block_till_done()
    sensor, = rows(lab).values()
    assert sensor.original_name == "SIP line Agent (office)"
    dr.async_get(lab.hass).async_remove_device(lab.device.id)
    await lab.hass.async_block_till_done()
    publish(lab, ())
    await lab.hass.async_block_till_done()
    assert not rows(lab) and lab.hass.states.get(sensor.entity_id) is None


@pytest.mark.parametrize("startup", ["unknown", "empty", "deleted", "removed_offline"])
async def test_reload_preserves_unknown_inventory_and_cleans_disabled_or_stale_lines(
    line_sensors, monkeypatch, startup
):
    from custom_components import voip_stack

    lab = line_sensors
    registry = er.async_get(lab.hass)
    existing, = rows(lab)
    publish(lab, (line(), line("ha:2", "Work"), line("manual", "Other")))
    await lab.hass.async_block_till_done()
    disabled, stale = sorted(rows(lab).keys() - {existing})
    registry.async_update_entity(disabled, disabled_by=er.RegistryEntryDisabler.USER)
    await lab.hass.async_block_till_done()

    async def unload_sensors(hass, entry):
        return await hass.config_entries.async_unload_platforms(entry, ["sensor"])

    monkeypatch.setattr(voip_stack, "async_unload_entry", unload_sensors)
    try:
        assert await lab.hass.config_entries.async_unload(lab.entry.entry_id)
    finally:
        lab.entry.runtime_data = lab.runtime
    publish(lab, ())
    await lab.hass.async_block_till_done()
    assert len(rows(lab)) == 3
    lab.controller.line_inventory.clear()
    if startup == "empty":
        lab.controller.line_inventory[lab.device.id] = ()
    elif startup == "deleted":
        dr.async_get(lab.hass).async_remove_device(lab.device.id)
        await lab.hass.async_block_till_done()
    lab.entry.mock_state(lab.hass, ConfigEntryState.LOADED)
    await lab.hass.config_entries.async_forward_entry_setups(lab.entry, ["sensor"])
    if startup == "removed_offline":
        lab.native.runtime_data.available = False
        lab.controller.start()
        await lab.hass.async_block_till_done(wait_background_tasks=True)
        assert len(rows(lab)) == 3 and not lab.controller.line_inventory
        dr.async_get(lab.hass).async_remove_device(lab.device.id)
        await lab.hass.async_block_till_done(wait_background_tasks=True)
    if startup != "unknown":
        await lab.hass.async_block_till_done()
        assert not rows(lab)
        assert all(lab.hass.states.get(item) is None for item in (existing, disabled, stale))
        return
    publish(lab, None)
    await lab.hass.async_block_till_done()
    assert len(rows(lab)) == 3
    assert lab.hass.states.get(existing).state == "unavailable"
    publish(lab, (line(),))
    await lab.hass.async_block_till_done()
    assert list(rows(lab)) == [existing]
    assert lab.hass.states.get(existing).state == "connected"
    assert lab.hass.states.get(disabled) is lab.hass.states.get(stale) is None


async def test_repeated_same_slot_removal_and_readd_in_one_loop_turn(line_sensors, caplog):
    lab = line_sensors
    previous, = rows(lab)
    publish(lab, ())
    publish(lab, (line(username="Different"),))
    await lab.hass.async_block_till_done()
    assert list(rows(lab)) == [previous]
    assert lab.hass.states.get(previous).attributes["username"] == "Different"
    assert not any(record.levelname == "ERROR" for record in caplog.records)


async def test_identical_line_ids_are_independent_across_handsets(line_sensors):
    lab = line_sensors
    _, second = add_phone(lab, 2)
    original, = rows(lab)
    publish(lab, (line(),), device_id=second.id)
    await lab.hass.async_block_till_done()
    extra, = rows(lab).keys() - {original}
    assert rows(lab)[extra].device_id == second.id
    publish(lab, ())
    await lab.hass.async_block_till_done()
    assert list(rows(lab)) == [extra]
    assert lab.hass.states.get(extra).state == "connected"
