"""Device-page text joins existing groups without creating routing destinations."""

from copy import deepcopy

import pytest
from homeassistant.config_entries import ConfigSubentry

from custom_components.voip_stack.text import PhoneEndpointSettingText, _SETTINGS
from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
from custom_components.voip_stack.ha.configuration.group_records import group_records
from .test_account_settings_transactions_ha import account
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha


def setting(lab, identity, field):
    entity = PhoneEndpointSettingText(lab.hass, lab.runtime.endpoints.require(identity), lab.runtime.endpoints,
        setting=next(description for description in _SETTINGS if description.key == field))
    entity.hass = lab.hass
    return entity


@pytest.mark.parametrize("field", ["queues", "ring_group", "conference_group"])
async def test_unknown_text_membership_is_rejected_before_any_saved_or_runtime_change(phone_lab, field):
    lab = phone_lab
    row = await account(lab, "desk", "desk", "201")
    entity = setting(lab, "desk", field)
    before = deepcopy(dict(row.data))
    endpoint = lab.runtime.endpoints.require("desk")
    projection = deepcopy(lab.runtime.softphones["desk"])
    with pytest.raises(ValueError):
        await entity.async_set_value("Mistyped group")
    assert dict(row.data) == before
    assert lab.runtime.endpoints.require("desk") == endpoint
    assert lab.runtime.softphones["desk"] == projection
    assert not group_records(lab.entry)


@pytest.mark.parametrize("field,kind", [("queues", "queue"), ("ring_group", "ring")])
async def test_text_can_join_and_leave_an_existing_disabled_group(phone_lab, field, kind):
    lab = phone_lab
    await account(lab, "desk", "desk", "201")
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, "group_membership_version": 1})
    data = normalize_group_data({"kind": kind, "name": "Saved group", "enabled": False, "members": []})
    group = ConfigSubentry(subentry_type="group", title=data["name"], unique_id="group:" + data["group_id"], data=data)
    lab.hass.config_entries.async_add_subentry(lab.entry, group)
    entity = setting(lab, "desk", field)
    await entity.async_set_value("Saved group")
    assert group.data["members"] == ["desk"] and group.data["enabled"] is False
    assert set(group_records(lab.entry)) == {data["group_id"]}
    await entity.async_set_value("")
    assert group.data["members"] == [] and group.data["enabled"] is False
    assert set(group_records(lab.entry)) == {data["group_id"]}


async def test_text_can_join_existing_conference_of_a_disabled_account(phone_lab):
    lab = phone_lab
    await account(lab, "desk", "desk", "201")
    await account(lab, "other", "other", "202", conference_group="Saved room", enabled=False)
    entity = setting(lab, "desk", "conference_group")
    await entity.async_set_value("Saved room")
    desk = next(row for row in lab.entry.subentries.values() if row.unique_id == "phone:desk")
    assert desk.data["conference_group"] == "Saved room"
    assert not group_records(lab.entry)


async def test_unchanged_saved_conference_is_preserved_without_reconciliation(phone_lab):
    lab = phone_lab
    row = await account(lab, "desk", "desk", "201", conference_group="Saved room")
    before = deepcopy(dict(row.data))
    await setting(lab, "desk", "conference_group").async_set_value("Saved room")
    assert dict(row.data) == before and not group_records(lab.entry)


async def test_extension_text_keeps_existing_namespace_validation_and_creates_no_group(phone_lab):
    lab = phone_lab
    row = await account(lab, "desk", "desk", "201")
    await account(lab, "other", "other", "202")
    entity = setting(lab, "desk", "extension")
    with pytest.raises(ValueError):
        await entity.async_set_value("202")
    assert row.data["extension"] == "201" and not group_records(lab.entry)
    await entity.async_set_value("055111")
    assert row.data["extension"] == "055111" and not group_records(lab.entry)


async def test_native_group_editor_can_still_create_a_group(phone_lab):
    from .test_group_configuration_native_ha import prepare_flows

    lab = phone_lab
    await account(lab, "desk", "desk", "201")
    prepare_flows(lab)
    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "group"), context={"source": "user"})
    form = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {"kind": "ring"})
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {
        "name": "Explicit group", "members": [{"destination": "desk"}],
    })
    assert result["type"] == "create_entry"
    groups = list(group_records(lab.entry).values())
    assert len(groups) == 1 and groups[0]["name"] == "Explicit group"
    assert groups[0]["members"] == ["desk"]
