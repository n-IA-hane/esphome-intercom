"""One central permission survives account editing and dev-switch retirement."""

from copy import deepcopy
from datetime import timedelta
import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigSubentry, SOURCE_RECONFIGURE, SOURCE_USER
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from pytest_homeassistant.common import MockConfigEntry
import pytest

from .test_trunk_access_ha import _custom_integrations as _custom_integrations, phones as phones

pytestmark = pytest.mark.ha
BLOCKED = "external_call_blocked_endpoints"


def account(hass, entry, identity):
    row = ConfigSubentry(subentry_type="phone", title=identity, unique_id="phone:" + identity,
        data={"kind": "sip_account", "name": identity, "username": identity,
              "password": "isolated-permission-password", "username_source": "user"})
    hass.config_entries.async_add_subentry(entry, row)
    return row


async def test_editor_writer_works_before_runtime_and_does_not_rewrite_unchanged_saved_policy(hass):
    from custom_components.voip_stack.ha.configuration.account_policy import async_update_external_call_access

    entry = MockConfigEntry(domain="voip_stack", data={BLOCKED: ["other", "Desk"], "preserved": {"value": 4}})
    entry.add_to_hass(hass)
    row = account(hass, entry, "Desk")
    before = deepcopy(dict(entry.data))
    async_update_external_call_access(hass, entry, "Desk", False)
    assert entry.data == before
    async_update_external_call_access(hass, entry, "Desk", True)
    assert entry.data == {BLOCKED: ["other"], "preserved": {"value": 4}}
    assert entry.subentries[row.subentry_id] is row
    assert "allow_external_calls" not in row.data


async def test_retirement_only_removes_owned_dev_switch_registry_rows(hass, phones):
    from custom_components.voip_stack.ha.entities.phone_entity import async_remove_retired_account_entities

    entry, endpoints = phones
    hass.config_entries.async_update_entry(entry, data={**entry.data, BLOCKED: ["phone-sip_account"]})
    before = deepcopy(dict(entry.data))
    entities = er.async_get(hass)
    unique = "phone_endpoint_phone-sip_account_external_call_access"
    retired = entities.async_get_or_create("switch", "voip_stack", unique, config_entry=entry)
    retired = entities.async_update_entity(retired.entity_id, new_entity_id="switch.renamed_permission",
        disabled_by=er.RegistryEntryDisabler.USER)
    # DND/Auto answer remain account entities; camera belongs to the client.
    kept = entities.async_get_or_create("switch", "voip_stack", "phone_endpoint_phone-sip_account_auto_answer", config_entry=entry)
    retired_camera = entities.async_get_or_create("switch", "voip_stack",
        "phone_endpoint_phone-sip_account_send_video", config_entry=entry)
    native = MockConfigEntry(domain="esphome", data={})
    native.add_to_hass(hass)
    physical_camera = entities.async_get_or_create("switch", "esphome",
        "phone_endpoint_phone-sip_account_send_video", config_entry=native)
    sensor = entities.async_get_or_create("sensor", "voip_stack", unique, config_entry=entry)
    foreign = MockConfigEntry(domain="other", data={})
    foreign.add_to_hass(hass)
    other = entities.async_get_or_create("switch", "other", unique, config_entry=foreign)
    endpoint = endpoints.require("phone-sip_account")
    endpoints.update(endpoint.endpoint_id, entity_ids=endpoint.entity_ids | {retired.entity_id, retired_camera.entity_id, kept.entity_id})
    async_remove_retired_account_entities(hass, entry)
    assert entities.async_get(retired.entity_id) is None
    assert entities.async_get(retired_camera.entity_id) is None
    assert all(entities.async_get(row.entity_id) is row for row in (kept, physical_camera, sensor, other))
    assert retired.entity_id not in endpoints.require(endpoint.endpoint_id).entity_ids
    assert retired_camera.entity_id not in endpoints.require(endpoint.endpoint_id).entity_ids
    assert kept.entity_id in endpoints.require(endpoint.endpoint_id).entity_ids
    assert entry.data == before
    async_remove_retired_account_entities(hass, entry)
    assert entry.data == before


async def test_retirement_removes_loaded_dev_entity_state_without_changing_permission(hass, phones):
    from custom_components.voip_stack.ha.entities.phone_entity import (
        PhoneEndpointEntity, async_remove_retired_account_entities,
    )

    class PreviousDevSwitch(PhoneEndpointEntity, SwitchEntity):
        _attr_is_on = True

        def __init__(self, endpoint, registry):
            super().__init__(endpoint, registry, key="external_call_access")

    entry, endpoints = phones
    entity = PreviousDevSwitch(endpoints.require("phone-sip_account"), endpoints)
    platform = EntityPlatform(hass=hass, logger=logging.getLogger(__name__), domain="switch",
        platform_name="voip_stack", platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None)
    platform.config_entry = entry
    await platform.async_add_entities([entity])
    identity = entity.entity_id
    before = deepcopy(dict(entry.data))
    try:
        assert hass.states.get(identity).state == "on"
        async_remove_retired_account_entities(hass, entry)
        await hass.async_block_till_done()
        assert er.async_get(hass).async_get(identity) is None
        assert hass.states.get(identity) is None
        assert identity not in endpoints.require("phone-sip_account").entity_ids
        assert entry.data == before
    finally:
        await platform.async_reset()


async def test_native_new_account_permission_is_applied_after_admission_without_saved_duplicate_flag(hass, phones):
    entry, _ = phones
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"), context={"source": SOURCE_USER})
    assert not entry.data.get(BLOCKED)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {
        "name": "Account editor", "username": "editor-account", "password": "isolated-editor-password",
        "identity": {"allow_external_calls": False},
    })
    assert result["type"] == "create_entry"
    row = next(row for row in entry.subentries.values() if row.unique_id == "phone:editor-account")
    assert entry.data[BLOCKED] == ["editor-account"]
    assert "allow_external_calls" not in row.data and "allow_external_calls" not in result["data"]
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id})
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {
        "name": "Account editor", "username": "editor-account", "password": "",
        "identity": {"allow_external_calls": True},
    })
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    assert "editor-account" not in entry.data.get(BLOCKED, ())
    assert entry.subentries[row.subentry_id].data["password"] == "isolated-editor-password"


async def test_invalid_or_cancelled_account_does_not_create_a_permission_or_orphan(hass, phones):
    entry, _ = phones
    before = deepcopy(dict(entry.data))
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"), context={"source": SOURCE_USER})
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {
        "name": "", "username": "not-admitted", "password": "isolated-editor-password",
        "identity": {"allow_external_calls": False},
    })
    assert result["type"] == "form" and result["errors"]
    assert entry.data == before and not entry.subentries
    hass.config_entries.subentries.async_abort(result["flow_id"])
    assert entry.data == before and not entry.subentries


async def test_account_reopen_reads_saved_blocked_value_without_rewriting_it(hass, phones):
    entry, _ = phones
    row = account(hass, entry, "blocked-account")
    hass.config_entries.async_update_entry(entry, data={**entry.data, BLOCKED: ["other-account", "blocked-account"]})
    before = deepcopy(dict(entry.data))
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id})
    assert result["data_schema"]({"identity": {}})["allow_external_calls"] is False
    hass.config_entries.subentries.async_abort(result["flow_id"])
    assert entry.data == before


async def test_unchanged_prefill_does_not_override_concurrent_native_permission_action(hass, phones):
    entry, endpoints = phones
    identity = "phone-sip_account"
    row = account(hass, entry, identity)
    endpoints.update(identity, username=identity)
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id})
    values = result["data_schema"]({"identity": {}})
    assert values["allow_external_calls"] is True
    await hass.services.async_call("voip_stack", "set_external_call_access", {
        "device_id": "device-sip_account", "allowed": False,
    }, blocking=True)
    values.update(name="Only the name changed", password="")
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], values)
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    assert identity in entry.data[BLOCKED]
    assert identity in entry.runtime_data.transport_config[BLOCKED]
    assert entry.subentries[row.subentry_id].title == "Only the name changed"


async def test_account_rename_keeps_permission_on_the_admitted_native_identity(hass, phones, monkeypatch):
    from unittest.mock import AsyncMock

    entry, _ = phones
    row = account(hass, entry, "old-account")
    hass.config_entries.async_update_subentry(entry, row, data={**row.data, "external_call_allowed_numbers": ["0123"]})
    hass.config_entries.async_update_entry(entry, data={**entry.data, BLOCKED: ["old-account", "other-account"]})
    monkeypatch.setattr(hass.config_entries, "async_reload", AsyncMock(return_value=True))
    result = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id})
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], {
        "name": "Renamed account", "username": "renamed-account", "password": "",
        "identity": {"allow_external_calls": False},
    })
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    assert set(entry.data[BLOCKED]) == {"renamed-account", "other-account"}
    assert entry.subentries[row.subentry_id].unique_id == "phone:renamed-account"
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    assert entry_transport_config(entry)["external_call_allowed_numbers"] == {"renamed-account": ("0123",)}
    assert "allow_external_calls" not in entry.subentries[row.subentry_id].data


async def test_external_number_exceptions_native_editor_and_admin_list(hass, phones):
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config

    entry, _ = phones
    key = "external_call_allowed_numbers"
    flow = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"), context={"source": SOURCE_USER})
    inputs = {"name": "Public desk", "username": "desk", "password": "isolated-editor-password",
              "identity": {"allow_external_calls": False, key: ["+39*", "123"]}}
    error = await hass.config_entries.subentries.async_configure(flow["flow_id"], inputs)
    assert error["type"] == "form" and error["errors"][key] == "invalid_external_number"
    assert not entry.subentries
    numbers = ["0039061234", "+39061234"]
    inputs["identity"][key] = [*numbers, numbers[0]]
    saved = await hass.config_entries.subentries.async_configure(flow["flow_id"], inputs)
    assert saved["type"] == "create_entry"
    (row,) = entry.subentries.values()
    assert row.data[key] == numbers and entry.data[BLOCKED] == ["desk"]
    assert entry_transport_config(entry)[key] == {"desk": tuple(numbers)}
    result = await hass.services.async_call("voip_stack", "list_accounts", {}, blocking=True, return_response=True)
    (listed,) = result["accounts"]
    assert listed["allow_external_calls"] is False
    assert listed[key] == numbers
    again = await hass.config_entries.subentries.async_init((entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id})
    assert again["data_schema"]({"identity": {}})[key] == numbers
    await hass.config_entries.subentries.async_configure(again["flow_id"], {
        "name": "Public desk", "username": "desk", "password": "", "identity": {key: []}})
    assert key not in entry.subentries[row.subentry_id].data and entry.data[BLOCKED] == ["desk"]


async def test_external_permission_state_updates_without_exposing_private_numbers(hass, phones):
    from custom_components.voip_stack.sensor import PhoneEndpointCallStateSensor
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime

    entry, registry = phones
    compose_call_runtime(hass, entry.runtime_data).activate()
    identity = "phone-sip_account"
    row = account(hass, entry, identity)
    hass.config_entries.async_update_subentry(entry, row,
        data={**row.data, "external_call_allowed_numbers": ["0001", "002"]})
    entity = PhoneEndpointCallStateSensor(hass, registry.require(identity), registry)
    platform = EntityPlatform(hass=hass, logger=logging.getLogger(__name__), domain="sensor",
        platform_name="voip_stack", platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None)
    platform.config_entry = entry
    await platform.async_add_entities([entity])
    try:
        for allowed in (True, False, True):
            await hass.services.async_call("voip_stack", "set_external_call_access",
                {"device_id": "device-sip_account", "allowed": allowed}, blocking=True)
            await hass.async_block_till_done()
            attributes = hass.states.get(entity.entity_id).attributes
            assert attributes["allow_external_calls"] is allowed
            assert attributes["external_call_exception_count"] == 2
            assert "external_call_allowed_numbers" not in attributes
    finally:
        await platform.async_reset()
        await entry.runtime_data.services.shutdown(entry.runtime_data.sip)
