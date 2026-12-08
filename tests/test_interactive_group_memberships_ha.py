"""Interactive assignments select existing groups without creating destinations."""

from copy import deepcopy

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.exceptions import ServiceValidationError

from .test_phone_settings_ha import phones as phones
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab
from .test_group_configuration_native_ha import add_account, prepare_flows

pytestmark = pytest.mark.ha


def configured_group(hass, entry, kind, name, members=()):
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data

    data = normalize_group_data({"kind": kind, "name": name, "members": list(members), "enabled": False})
    row = ConfigSubentry(subentry_type="group", title=name, unique_id="group:" + data["group_id"], data=data)
    hass.config_entries.async_add_subentry(entry, row)
    return row


@pytest.mark.parametrize("field,kind", [("queues", "queue"), ("ring_group", "ring")])
@pytest.mark.parametrize("csv", [False, True])
async def test_card_membership_service_rejects_unknown_group_before_any_write(hass, phones, field, kind, csv):
    configured_group(hass, phones.entry, kind, "Existing", ["bedroom"])
    before = {key: deepcopy(dict(row.data)) for key, row in phones.entry.subentries.items()}
    value = "Existing, Missing group" if csv else ["Existing", "Missing group"]
    with pytest.raises(ServiceValidationError, match="existing"):
        await hass.services.async_call("voip_stack", "set_phone_memberships", {
            "phone": "device-kitchen", "field": field, "value": value,
        }, blocking=True)
    assert {key: dict(row.data) for key, row in phones.entry.subentries.items()} == before


@pytest.mark.parametrize("field,kind", [("queues", "queue"), ("ring_group", "ring")])
async def test_account_settings_reject_unknown_group_without_partial_assignment(hass, phones, field, kind):
    from custom_components.voip_stack.ha.services.account_policy import async_set_account_settings

    configured_group(hass, phones.entry, kind, "Existing", ["bedroom"])
    before = {key: deepcopy(dict(row.data)) for key, row in phones.entry.subentries.items()}
    with pytest.raises(ValueError, match="existing"):
        await async_set_account_settings(hass, endpoint_id="kitchen", **{field: "Existing, Missing group"})
    assert {key: dict(row.data) for key, row in phones.entry.subentries.items()} == before


@pytest.mark.parametrize("field,kind", [("queues", "queue"), ("ring_group", "ring")])
async def test_membership_service_keeps_existing_group_identity_order_and_csv(hass, phones, field, kind):
    from custom_components.voip_stack.ha.configuration.group_records import group_records

    first = configured_group(hass, phones.entry, kind, "First group", ["bedroom"])
    second = configured_group(hass, phones.entry, kind, "Second group", ["esp", "bedroom"])
    ids = set(group_records(phones.entry))
    await hass.services.async_call("voip_stack", "set_phone_memberships", {
        "phone": "device-kitchen", "field": field, "value": "Second group, First group",
    }, blocking=True)
    assert set(group_records(phones.entry)) == ids
    assert first.data["members"] == ["bedroom", "kitchen"]
    assert second.data["members"] == ["esp", "bedroom", "kitchen"]
    assert first.data["enabled"] is False and second.data["enabled"] is False


@pytest.mark.parametrize("field", ["queues", "ring_group"])
async def test_native_account_form_rejects_unknown_group_without_creating_a_subentry(phone_lab, field):
    from homeassistant.data_entry_flow import InvalidData

    lab = phone_lab
    prepare_flows(lab)
    row, _device = add_account(lab, "Desk")
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, "group_membership_version": 1})
    before = {key: deepcopy(dict(item.data)) for key, item in lab.entry.subentries.items()}
    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "phone"),
        context={"source": "reconfigure", "subentry_id": row.subentry_id})
    values = form["data_schema"]({})
    values[field] = ["Mistyped group"]
    with pytest.raises(InvalidData, match="Schema validation failed"):
        await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert {key: dict(item.data) for key, item in lab.entry.subentries.items()} == before
