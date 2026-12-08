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
