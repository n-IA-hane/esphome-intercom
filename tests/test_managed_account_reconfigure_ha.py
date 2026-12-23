"""The native editor excludes its managed account, preserving real collisions."""

from copy import deepcopy
from dataclasses import replace

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigSubentry

from .test_group_configuration_native_ha import prepare_flows
from .test_managed_phones_ha import (
    custom_integration_path as custom_integration_path,
    managed as managed,
    phone_lab as phone_lab,
    phone_subentry,
)

pytestmark = pytest.mark.ha


async def managed_editor(lab):
    lab.native.runtime_data.device_info = replace(lab.native.runtime_data.device_info,
        friendly_name="Freenove S3 Camera", name="freenove_s3_camera")
    await lab.controller.async_sync()
    row = phone_subentry(lab)
    assert row.data["managed_esphome"] and row.data["device_id"] == lab.device.id
    assert row.unique_id == "phone:Freenove S3 Camera" and "endpoint_id" not in row.data
    assert row.data["kind"] == "sip_account" and row.data["managed_exclusive"]
    assert row.data["username"] == row.data["name"] == "Freenove S3 Camera"
    assert row.data["username_source"] == "esphome" and row.data["route_id"] == "freenove_s3_camera"
    prepare_flows(lab)
    form = await lab.hass.config_entries.subentries.async_init(
        (lab.entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id},
    )
    assert form["type"] == "form" and form["step_id"] == "sip_account"
    return row, form


@pytest.mark.parametrize("legacy_send_video", [False, True])
async def test_reconfigure_has_no_account_camera_and_keeps_identity_credentials_and_legacy_data(managed, legacy_send_video):
    lab = managed
    row, form = await managed_editor(lab)
    lab.hass.config_entries.async_update_subentry(lab.entry, row,
        data={**row.data, "send_video": legacy_send_video})
    row = lab.entry.subentries[row.subentry_id]
    form = await lab.hass.config_entries.subentries.async_init(
        (lab.entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id},
    )
    before = deepcopy(row.as_dict())
    identities = set(lab.entry.subentries)
    lab.sent.clear()
    values = form["data_schema"]({"password": ""})
    assert "send_video" not in values
    assert all(values[key] == row.data.get(key, "") for key in ("name", "extension", "username"))
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful", result
    saved = lab.entry.subentries[row.subentry_id]
    assert saved.unique_id == before["unique_id"] and set(lab.entry.subentries) == identities
    for key in ("name", "extension", "username", "password", "device_id", "origin_entry_id", "mac", "managed_esphome"):
        assert saved.data.get(key) == before["data"].get(key)
    assert saved.data["send_video"] is legacy_send_video
    assert lab.sent == []


@pytest.mark.parametrize("field", ["username", "extension"])
async def test_managed_reconfigure_still_rejects_another_accounts_identity(managed, field):
    lab = managed
    row, form = await managed_editor(lab)
    other = ConfigSubentry(subentry_type="phone", title="Other phone", unique_id="phone:other",
        data={"kind": "sip_account", "name": "Other phone", "username": "other",
              "extension": "302", "password": "fixture-other-password"})
    lab.hass.config_entries.async_add_subentry(lab.entry, other)
    before = {key: deepcopy(value.as_dict()) for key, value in lab.entry.subentries.items()}
    values = form["data_schema"]({"password": "", field: other.data[field]})
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert result["type"] == "form" and result["errors"]["base"] == "phone_alias_conflict"
    assert {key: value.as_dict() for key, value in lab.entry.subentries.items()} == before
    assert lab.entry.subentries[row.subentry_id].data.get("send_video", False) is False


async def test_managed_reconfigure_still_rejects_a_ring_group_route(managed):
    lab = managed
    _row, form = await managed_editor(lab)
    group = ConfigSubentry(subentry_type="group", title="Reception", unique_id="group:reception",
        data={"kind": "ring", "name": "Reception", "members": [], "policy": {}, "keep_empty": True})
    lab.hass.config_entries.async_add_subentry(lab.entry, group)
    before = {key: deepcopy(value.as_dict()) for key, value in lab.entry.subentries.items()}
    values = form["data_schema"]({"password": "", "extension": "Reception"})
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert result["type"] == "form" and result["errors"]["base"] == "phone_alias_conflict"
    assert {key: value.as_dict() for key, value in lab.entry.subentries.items()} == before


async def test_existing_sip_account_offers_its_own_password_in_the_masked_native_field(managed):
    import probatio
    from homeassistant.helpers import config_validation as cv

    row, form = await managed_editor(managed)
    before = deepcopy(row.as_dict())
    fields = probatio.to_field_list(form["data_schema"], custom_serializer=cv.custom_serializer)
    password = next(field for field in fields if field["name"] == "password")
    assert password["selector"]["text"]["type"] == "password"
    assert password["default"] == "" and not password.get("required", False)
    assert row.data["password"] and password["description"]["suggested_value"] == row.data["password"]
    assert row.data["password"] not in str(form.get("description_placeholders", {}))
    managed.hass.config_entries.subentries.async_abort(form["flow_id"])
    assert managed.entry.subentries[row.subentry_id].as_dict() == before


@pytest.mark.parametrize("stage", ["open", "catalog", "bindings"])
async def test_saved_account_password_cannot_be_restored_by_a_stale_editor(managed, monkeypatch, stage):
    from custom_components.voip_stack.ha.configuration import physical_phone, physical_phone_validation

    row, form = await managed_editor(managed)
    values = form["data_schema"]({"password": row.data["password"]})
    replacement = "updated-by-another-editor"

    def rotate():
        managed.hass.config_entries.async_update_subentry(
            managed.entry, row, data={**row.data, "password": replacement})

    if stage == "open":
        rotate()
    else:
        module, name = ((physical_phone, "async_account_physical_binding_options") if stage == "catalog"
                        else (physical_phone_validation, "async_prepare_account_bindings"))
        original = getattr(module, name)

        async def change_during_validation(*args, **kwargs):
            result = await original(*args, **kwargs)
            rotate()
            return result

        monkeypatch.setattr(module, name, change_during_validation)

    result = await managed.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert result["type"] == "abort" and result["reason"] == "account_changed"
    assert managed.entry.subentries[row.subentry_id].data["password"] == replacement


async def test_account_editor_rejects_an_unrelated_subentry_before_building_the_form(managed):
    _row, form = await managed_editor(managed)
    flows = managed.hass.config_entries.subentries
    flows.async_abort(form["flow_id"])
    other = ConfigSubentry(subentry_type="group", title="Group", unique_id="group:other",
        data={"kind": "ring", "name": "Group", "members": [], "policy": {}, "keep_empty": True})
    managed.hass.config_entries.async_add_subentry(managed.entry, other)
    result = await flows.async_init((managed.entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": other.subentry_id})
    assert result["type"] == "abort" and result["reason"] == "account_changed"


@pytest.mark.parametrize("new_value", [None, "", " changed through the SIP editor "])
async def test_native_account_editor_only_replaces_the_password_when_provided(managed, new_value):
    row, form = await managed_editor(managed)
    saved = row.data["password"]
    values = form["data_schema"]({} if new_value is None else {"password": new_value})
    result = await managed.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    updated = managed.entry.subentries[row.subentry_id]
    assert updated.data["password"] == (new_value or saved)
    assert updated.data["username"] == "Freenove S3 Camera"
    assert updated.data["device_id"] == managed.device.id
