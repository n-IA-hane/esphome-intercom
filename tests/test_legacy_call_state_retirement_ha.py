"""Retire the historical singleton only after an explicit native Repair."""

from tests.legacy_identifier_test_inputs import (
    LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID,
)

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryState, ConfigSubentry
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from .test_managed_phones_ha import custom_integration_path as custom_integration_path

pytestmark = pytest.mark.ha

LEGACY_STATE_ID = LEGACY_INITIAL_ACCOUNT_STATE_UNIQUE_ID


def historical_pair(hass, *, version=7, minor_version=3, username="Home"):
    entry = MockConfigEntry(domain="voip_stack", version=version, minor_version=minor_version,
        data={"initial_phone_created": True})
    entry.add_to_hass(hass)
    data = {"kind": "browser" if version == 6 else "sip_account", "name": "Home",
        "username": username, "username_source": "user", "password": "fixture-only-password",
        "ha_bindings": [{"source": "migration", "reference": "legacy_ha_phone:default"}]}
    row = ConfigSubentry(subentry_type="phone", title="Home", unique_id="phone:default", data=data)
    hass.config_entries.async_add_subentry(entry, row)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id,
        config_subentry_id=row.subentry_id, identifiers={("voip_stack", "phone_endpoint:default")},
        name="Home")
    device = dr.async_get(hass).async_update_device(device.id, name_by_user="My existing phone")
    entities = er.async_get(hass)
    sensors = []
    for unique_id, object_id, name in (
        (LEGACY_STATE_ID, "kept_home_softphone_state", "My legacy call state"),
        ("phone_endpoint_default_call_state", "kept_home_endpoint_state", "My endpoint call state"),
    ):
        entity = entities.async_get_or_create("sensor", "voip_stack", unique_id,
            config_entry=entry, config_subentry_id=row.subentry_id, device_id=device.id,
            suggested_object_id=object_id)
        sensors.append(entities.async_update_entity(entity.entity_id, name=name))
    return SimpleNamespace(hass=hass, entry=entry, row=row, device=device,
        legacy=sensors[0], canonical=sensors[1], username=username)


def identity(entity):
    return entity.id, entity.entity_id, entity.name, entity.device_id, entity.config_subentry_id


def native_snapshot(hass, entry):
    return (deepcopy(entry.as_dict()),
        tuple((row.id, row.identifiers, row.config_entry_id, row.config_subentry_id)
            for row in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)),
        tuple((identity(row), row.unique_id, row.config_entry_id)
            for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)))


async def blocked_repair(hass, monkeypatch, lab):
    from custom_components import voip_stack
    from homeassistant.components.repairs import repairs_flow_manager
    from homeassistant.components.repairs.issue_handler import async_setup

    lab.setup = AsyncMock(return_value=True)
    monkeypatch.setattr(voip_stack, "async_setup_entry", lab.setup)
    hass.config.components.add("voip_stack")
    assert await hass.config_entries.async_setup(lab.entry.entry_id) is False
    assert lab.entry.state is ConfigEntryState.MIGRATION_ERROR
    lab.setup.assert_not_awaited()
    issue_id = "phone_identity_conflict_" + lab.entry.entry_id
    assert ir.async_get(hass).async_get_issue("voip_stack", issue_id) is not None
    hass.data.setdefault("repairs", {})
    async_setup(hass)
    manager = repairs_flow_manager(hass)
    initial = await manager.async_init("voip_stack", context={"issue_id": issue_id})
    return manager, initial


@pytest.mark.parametrize(("version", "minor_version"), [(6, 4), (7, 3)])
@pytest.mark.parametrize("username", ["Home", "homesoftphone"])
async def test_exact_pair_requires_explicit_retirement_then_native_retry(
        hass, monkeypatch, version, minor_version, username):
    from custom_components.voip_stack import async_migrate_entry

    lab = historical_pair(hass, version=version, minor_version=minor_version, username=username)
    legacy_before, retained_before = identity(lab.legacy), identity(lab.canonical)
    manager, initial = await blocked_repair(hass, monkeypatch, lab)
    assert initial["step_id"] == "retire_legacy_sensor"
    assert initial["description_placeholders"]["legacy_entity"] == lab.legacy.entity_id
    assert initial["description_placeholders"]["current_entity"] == lab.canonical.entity_id
    assert initial["data_schema"]({}) == {"confirm_retirement": False}
    entities = er.async_get(hass)
    assert identity(entities.async_get(lab.legacy.entity_id)) == legacy_before
    assert identity(entities.async_get(lab.canonical.entity_id)) == retained_before
    result = await manager.async_configure(initial["flow_id"], {"confirm_retirement": True})
    assert result["type"] == "create_entry"
    assert lab.entry.state is ConfigEntryState.LOADED
    lab.setup.assert_awaited_once()
    assert entities.async_get(lab.legacy.entity_id) is None
    retained = entities.async_get(lab.canonical.entity_id)
    assert identity(retained) == retained_before
    assert retained.unique_id == f"phone_endpoint_{username}_call_state"
    assert lab.row.data["username"] == username
    assert lab.row.data["password"] == "fixture-only-password"
    assert dr.async_get(hass).async_get(lab.device.id).name_by_user == "My existing phone"
    assert ir.async_get(hass).async_get_issue("voip_stack", "phone_identity_conflict_" + lab.entry.entry_id) is None
    after = deepcopy(lab.entry.as_dict()), identity(retained)
    assert await async_migrate_entry(hass, lab.entry)
    assert (lab.entry.as_dict(), identity(entities.async_get(retained.entity_id))) == after


@pytest.mark.parametrize("decision", ["cancel", "false", "missing"])
async def test_unconfirmed_retirement_changes_no_native_owner(hass, monkeypatch, decision):
    lab = historical_pair(hass)
    manager, initial = await blocked_repair(hass, monkeypatch, lab)
    assert initial["step_id"] == "retire_legacy_sensor"
    before = native_snapshot(hass, lab.entry)
    retry = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_retry_migration", retry)
    if decision == "cancel":
        manager.async_abort(initial["flow_id"])
    else:
        result = await manager.async_configure(initial["flow_id"],
            {"confirm_retirement": False} if decision == "false" else {})
        assert result["type"] == "form" and result["step_id"] == "retire_legacy_sensor"
    assert native_snapshot(hass, lab.entry) == before
    assert lab.entry.state is ConfigEntryState.MIGRATION_ERROR
    retry.assert_not_awaited()
    lab.setup.assert_not_awaited()


@pytest.mark.parametrize("change", ["legacy_entity_id", "retained_entity_id", "legacy_unique_id", "registry_replacement",
    "device", "subentry", "username", "device_identity", "kind_list", "kind_dict"])
async def test_confirmation_revalidates_displayed_native_identity(hass, monkeypatch, change):
    lab = historical_pair(hass)
    manager, initial = await blocked_repair(hass, monkeypatch, lab)
    assert initial["step_id"] == "retire_legacy_sensor"
    entities, devices = er.async_get(hass), dr.async_get(hass)
    if change == "legacy_entity_id":
        entities.async_update_entity(lab.legacy.entity_id, new_entity_id="sensor.renamed_legacy")
    elif change == "retained_entity_id":
        entities.async_update_entity(lab.canonical.entity_id, new_entity_id="sensor.renamed_retained")
    elif change == "legacy_unique_id":
        entities.async_update_entity(lab.legacy.entity_id, new_unique_id="changed_legacy_identity")
    elif change == "registry_replacement":
        entities.async_update_entity(lab.legacy.entity_id,
            new_entity_id="sensor.previous_legacy_record", new_unique_id="previous_legacy_record")
        replacement = entities.async_get_or_create("sensor", "voip_stack", LEGACY_STATE_ID,
            config_entry=lab.entry, config_subentry_id=lab.row.subentry_id, device_id=lab.device.id,
            suggested_object_id=lab.legacy.entity_id.removeprefix("sensor."))
        assert replacement.entity_id == lab.legacy.entity_id and replacement.id != lab.legacy.id
    elif change == "device":
        other = devices.async_get_or_create(config_entry_id=lab.entry.entry_id,
            config_subentry_id=lab.row.subentry_id, identifiers={("voip_stack", "unrelated_device")})
        entities.async_update_entity(lab.legacy.entity_id, device_id=other.id)
    elif change == "subentry":
        other = ConfigSubentry(subentry_type="phone", title="Other", unique_id="phone:Other",
            data={"kind": "sip_account", "name": "Other", "username": "Other", "password": "other-fixture"})
        hass.config_entries.async_add_subentry(lab.entry, other)
        entities.async_update_entity(lab.legacy.entity_id, config_subentry_id=other.subentry_id)
    elif change == "username":
        hass.config_entries.async_update_subentry(lab.entry, lab.row,
            data={**lab.row.data, "username": "Changed"})
    elif change in {"kind_list", "kind_dict"}:
        hass.config_entries.async_update_subentry(lab.entry, lab.row,
            data={**lab.row.data, "kind": [] if change == "kind_list" else {}})
    else:
        devices.async_update_device(lab.device.id,
            new_identifiers={("voip_stack", "phone_endpoint:changed")})
    before = native_snapshot(hass, lab.entry)
    retry = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_retry_migration", retry)
    result = await manager.async_configure(initial["flow_id"], {"confirm_retirement": True})
    assert result["type"] != "create_entry"
    assert native_snapshot(hass, lab.entry) == before
    assert lab.entry.state is ConfigEntryState.MIGRATION_ERROR
    retry.assert_not_awaited()


@pytest.mark.parametrize("ownership", ["different_device", "different_subentry", "missing_device", "missing_subentry",
    "multiple_endpoint_candidates"])
async def test_ambiguous_pair_keeps_normal_account_repair(hass, monkeypatch, ownership):
    lab = historical_pair(hass)
    entities = er.async_get(hass)
    if ownership == "different_device":
        other = dr.async_get(hass).async_get_or_create(config_entry_id=lab.entry.entry_id,
            config_subentry_id=lab.row.subentry_id, identifiers={("voip_stack", "other_device")})
        entities.async_update_entity(lab.legacy.entity_id, device_id=other.id)
    elif ownership == "different_subentry":
        other = ConfigSubentry(subentry_type="phone", title="Other", unique_id="phone:Other",
            data={"kind": "sip_account", "name": "Other", "username": "Other", "password": "other-fixture"})
        hass.config_entries.async_add_subentry(lab.entry, other)
        entities.async_update_entity(lab.legacy.entity_id, config_subentry_id=other.subentry_id)
    elif ownership == "missing_device":
        entities.async_update_entity(lab.legacy.entity_id, device_id=None)
    elif ownership == "missing_subentry":
        entities.async_update_entity(lab.legacy.entity_id, config_subentry_id=None)
    else:
        entities.async_get_or_create("sensor", "voip_stack", "phone_endpoint_Home_call_state",
            config_entry=lab.entry, config_subentry_id=lab.row.subentry_id, device_id=lab.device.id,
            suggested_object_id="second_current_state")
    before = native_snapshot(hass, lab.entry)
    _, initial = await blocked_repair(hass, monkeypatch, lab)
    assert initial["step_id"] == "init"
    assert native_snapshot(hass, lab.entry) == before


async def test_retirement_does_not_claim_success_when_an_unrelated_conflict_blocks_retry(hass, monkeypatch):
    lab = historical_pair(hass)
    manager, initial = await blocked_repair(hass, monkeypatch, lab)
    assert initial["step_id"] == "retire_legacy_sensor"
    for identity_suffix in ("one", "two"):
        row = ConfigSubentry(subentry_type="phone", title=identity_suffix,
            unique_id="phone:other-" + identity_suffix,
            data={"kind": "sip_account", "name": identity_suffix, "username": "Duplicate",
                  "password": "other-fixture"})
        hass.config_entries.async_add_subentry(lab.entry, row)
    conflicting_row = row
    entities = er.async_get(hass)
    retained_before = identity(entities.async_get(lab.canonical.entity_id))
    result = await manager.async_configure(initial["flow_id"], {"confirm_retirement": True})
    assert result["type"] == "form" and result["step_id"] == "confirm"
    assert result["errors"] == {"base": "sensor_retired_migration_failed"}
    assert entities.async_get(lab.legacy.entity_id) is None
    assert identity(entities.async_get(lab.canonical.entity_id)) == retained_before
    assert lab.row.data["password"] == "fixture-only-password"
    assert lab.entry.state is ConfigEntryState.MIGRATION_ERROR
    lab.setup.assert_not_awaited()
    # Retrying the remaining migration failure must never retire another entity.
    hass.config_entries.async_remove_subentry(lab.entry, conflicting_row.subentry_id)
    result = await manager.async_configure(initial["flow_id"], {})
    assert result["type"] == "create_entry"
    assert lab.entry.state is ConfigEntryState.LOADED
    assert identity(entities.async_get(lab.canonical.entity_id)) == retained_before
    lab.setup.assert_awaited_once()


@pytest.mark.parametrize("error_type", [OSError, RuntimeError])
async def test_native_retry_exception_keeps_retirement_repair_open(hass, monkeypatch, error_type):
    lab = historical_pair(hass)
    manager, initial = await blocked_repair(hass, monkeypatch, lab)
    assert initial["step_id"] == "retire_legacy_sensor"
    monkeypatch.setattr(hass.config_entries, "async_retry_migration", AsyncMock(side_effect=error_type("storage unavailable")))
    result = await manager.async_configure(initial["flow_id"], {"confirm_retirement": True})
    assert result["type"] == "form" and result["step_id"] == "confirm"
    assert result["errors"] == {"base": "sensor_retired_migration_failed"}
    assert er.async_get(hass).async_get(lab.legacy.entity_id) is None
    assert er.async_get(hass).async_get(lab.canonical.entity_id) is not None
    assert lab.entry.state is ConfigEntryState.MIGRATION_ERROR
    lab.setup.assert_not_awaited()
