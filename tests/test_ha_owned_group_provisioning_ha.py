"""Configured HA groups never read or write retired ESP membership controls."""

import pytest
from homeassistant.helpers import entity_registry as er

from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab, managed as managed, phone_record

pytestmark = pytest.mark.ha


async def test_new_managed_account_does_not_create_firmware_membership_tracking(managed):
    lab = managed
    await lab.controller.async_sync()
    row = next(item for item in lab.entry.subentries.values()
               if item.subentry_type == "phone" and item.data.get("device_id") == lab.device.id)
    assert "membership_pending" not in row.data and "membership_observed" not in row.data
    assert "membership_pending" not in phone_record(lab).record()


@pytest.mark.parametrize("field,role,kind", [("queues", "voip_queues", "queue"), ("ring_group", "voip_ring_groups", "ring")])
async def test_ha_membership_does_not_watch_or_write_old_firmware_text(managed, field, role, kind):
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data, group_records
    from custom_components.voip_stack.ha.configuration.group_updates import set_phone_memberships
    from homeassistant.config_entries import ConfigSubentry

    lab = managed
    await lab.controller.async_sync()
    phone = phone_record(lab)
    record = normalize_group_data({"kind": kind, "name": "HA group"})
    lab.hass.config_entries.async_add_subentry(lab.entry, ConfigSubentry(
        subentry_type="group", title=record["name"], unique_id="group:" + record["group_id"], data=record))
    set_phone_memberships(lab.hass, lab.entry, phone.endpoint_id, field, ["HA group"], allow_create=False)
    entity = er.async_get(lab.hass).async_get_or_create("text", "esphome", "84c7bb000001-" + role,
        config_entry=lab.native, device_id=lab.device.id, suggested_object_id=role)
    lab.hass.states.async_set(entity.entity_id, "Firmware only")
    delivered = []

    async def set_value(call):
        delivered.append(dict(call.data))

    lab.hass.services.async_register("text", "set_value", set_value)
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert not delivered
    assert entity.entity_id not in lab.controller._state_entities
    revision = lab.controller._revision
    lab.hass.states.async_set(entity.entity_id, "Another firmware group")
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert lab.controller._revision == revision and not delivered
    assert set(group_records(lab.entry)) == {record["group_id"]}
    value = getattr(phone_record(lab), field)
    assert value == (("HA group",) if field == "queues" else "HA group")
