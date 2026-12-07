"""Administrative account values survive removal of their duplicate entities."""

from copy import deepcopy
from datetime import timedelta
import logging

import pytest
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.text import TextEntity
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import EntityPlatform
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.entities.phone_entity import (
    PhoneEndpointEntity,
    async_remove_retired_account_entities as retire_account_entities,
)
from .test_account_settings_transactions_ha import account
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha
RETIRED = [("text", key) for key in ("extension", "ring_group", "queues", "conference_group")]
RETIRED.extend(("switch", key) for key in ("conference_ring", "send_video"))


@pytest.mark.parametrize("domain,key", RETIRED)
async def test_retirement_only_removes_owned_rows_and_runtime_links(phone_lab, domain, key):
    lab = phone_lab
    row = await account(lab, "desk", "desk", "201", conference_group="Saved room", conference_ring=True)
    entities = er.async_get(lab.hass)
    unique = "phone_endpoint_desk_" + key
    obsolete = entities.async_get_or_create(domain, "voip_stack", unique,
        config_entry=lab.entry, config_subentry_id=row.subentry_id)
    obsolete = entities.async_update_entity(obsolete.entity_id,
        new_entity_id=domain + ".user_named_setting", disabled_by=er.RegistryEntryDisabler.USER)
    kept = [entities.async_get_or_create("switch", "voip_stack", "phone_endpoint_desk_" + setting,
        config_entry=lab.entry, config_subentry_id=row.subentry_id) for setting in ("dnd", "auto_answer")]
    sensor = entities.async_get_or_create("sensor", "voip_stack", unique, config_entry=lab.entry)
    wrong_unique = entities.async_get_or_create(domain, "voip_stack", "unrelated_" + key, config_entry=lab.entry)
    other = MockConfigEntry(domain="voip_stack", data={})
    other.add_to_hass(lab.hass)
    foreign = entities.async_get_or_create(domain, "voip_stack", "phone_endpoint_foreign_" + key, config_entry=other)
    esphome = entities.async_get_or_create(domain, "esphome", unique, config_entry=lab.native)
    endpoint = lab.runtime.endpoints.require("desk")
    lab.runtime.endpoints.update("desk", entity_ids=endpoint.entity_ids | {obsolete.entity_id, *(r.entity_id for r in kept)})
    before = deepcopy(row.as_dict())
    retire_account_entities(lab.hass, lab.entry)
    await lab.hass.async_block_till_done()
    assert entities.async_get(obsolete.entity_id) is None
    assert all(entities.async_get(item.entity_id) is item for item in [*kept, sensor, wrong_unique, foreign, esphome])
    assert obsolete.entity_id not in lab.runtime.endpoints.require("desk").entity_ids
    assert {item.entity_id for item in kept} <= lab.runtime.endpoints.require("desk").entity_ids
    assert row.as_dict() == before
    retire_account_entities(lab.hass, lab.entry)
    assert row.as_dict() == before


@pytest.mark.parametrize("domain,key", RETIRED)
async def test_retirement_removes_loaded_state_without_deleting_values(phone_lab, domain, key):
    lab = phone_lab
    row = await account(lab, "desk", "desk", "201", conference_group="Saved room", conference_ring=True)

    class PreviousText(PhoneEndpointEntity, TextEntity):
        _attr_native_value = "saved"

        def __init__(self):
            super().__init__(lab.runtime.endpoints.require("desk"), lab.runtime.endpoints, key=key)

    class PreviousSwitch(PhoneEndpointEntity, SwitchEntity):
        _attr_is_on = True

        def __init__(self):
            super().__init__(lab.runtime.endpoints.require("desk"), lab.runtime.endpoints, key=key)

    platform = EntityPlatform(hass=lab.hass, logger=logging.getLogger(__name__), domain=domain,
        platform_name="voip_stack", platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None)
    platform.config_entry = lab.entry
    entity = PreviousText() if domain == "text" else PreviousSwitch()
    await platform.async_add_entities([entity], config_subentry_id=row.subentry_id)
    identity = entity.entity_id
    before = deepcopy(row.as_dict())
    try:
        assert lab.hass.states.get(identity) is not None
        retire_account_entities(lab.hass, lab.entry)
        await lab.hass.async_block_till_done()
        assert er.async_get(lab.hass).async_get(identity) is None
        assert lab.hass.states.get(identity) is None
        assert identity not in lab.runtime.endpoints.require("desk").entity_ids
        assert row.as_dict() == before
    finally:
        await platform.async_reset()


async def test_remaining_switch_ids_and_account_editor_services_need_no_retired_entities(phone_lab):
    from homeassistant.config_entries import SOURCE_RECONFIGURE
    from custom_components.voip_stack import switch
    from custom_components.voip_stack.ha.composition.native_services import register_native_services
    from custom_components.voip_stack.ha.configuration.group_config import reconcile_group_records
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from .support.ha_frontend import prepare_frontend_dependency

    lab = phone_lab
    row = await account(lab, "desk", "desk", "201", ring_group="Saved ring", queues=["Saved queue"],
        conference_group="Saved room", conference_ring=True, auto_answer=True, send_video=True, dnd=True)
    # Use the normal migration owner before retiring its duplicate controls.
    reconcile_group_records(lab.hass, lab.entry)
    sync_registry_from_entry(lab.hass, lab.entry)
    imported_groups = {s.subentry_id: deepcopy(s.as_dict()) for s in lab.entry.subentries.values()
        if s.subentry_type == "group"}
    assert len(imported_groups) == 3
    device = async_ensure_endpoint_device(lab.hass, lab.entry,
        lab.runtime.endpoints.require("desk"), lab.runtime.endpoints)
    entities = er.async_get(lab.hass)
    for domain, key in RETIRED:
        entities.async_get_or_create(domain, "voip_stack", "phone_endpoint_desk_" + key,
            config_entry=lab.entry, config_subentry_id=row.subentry_id, device_id=device.id)
    platform = EntityPlatform(hass=lab.hass, logger=logging.getLogger(__name__), domain="switch",
        platform_name="voip_stack", platform=None, scan_interval=timedelta(seconds=30), entity_namespace=None)
    platform.config_entry = lab.entry

    def add(items, *, config_subentry_id=None):
        lab.entry.async_create_task(lab.hass,
            platform.async_add_entities(items, config_subentry_id=config_subentry_id), "test account switch setup")

    await switch.async_setup_entry(lab.hass, lab.entry, add)
    await lab.hass.async_block_till_done()
    kept = {key: entities.async_get_entity_id("switch", "voip_stack", "phone_endpoint_desk_" + key)
        for key in ("dnd", "auto_answer")}
    assert all(kept.values())
    before = deepcopy(row.as_dict())
    try:
        retire_account_entities(lab.hass, lab.entry)
        await lab.hass.async_block_till_done()
        assert row.as_dict() == before
        assert imported_groups == {s.subentry_id: s.as_dict() for s in lab.entry.subentries.values()
            if s.subentry_type == "group"}
        assert all(entities.async_get_entity_id(domain, "voip_stack", "phone_endpoint_desk_" + key) is None
            for domain, key in RETIRED)
        assert kept == {key: entities.async_get_entity_id("switch", "voip_stack", "phone_endpoint_desk_" + key)
            for key in kept}
        assert all(lab.hass.states.get(identity).state == "on" for identity in kept.values())
        await register_native_services(lab.hass)
        state = await lab.hass.services.async_call("voip_stack", "get_phone_state", {"device_id": device.id},
            blocking=True, return_response=True)
        assert state["extension"] == "201" and state["conference_ring"] is True
        await lab.hass.services.async_call("voip_stack", "set_account_settings",
            {"device_id": device.id, "extension": "0202", "conference_ring": False}, blocking=True)
        # The account editor reopens and saves through the same retained values.
        lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
        prepare_frontend_dependency(lab.hass)
        form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "phone"),
            context={"source": SOURCE_RECONFIGURE, "subentry_id": row.subentry_id})
        values = form["data_schema"]({"password": ""})
        saved = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
        assert saved["type"] == "abort" and saved["reason"] == "reconfigure_successful"
        current = lab.entry.subentries[row.subentry_id]
        assert current.data["extension"] == "0202" and current.data["conference_ring"] is False
        assert current.data["password"] == before["data"]["password"]
        assert all(current.data[key] is True for key in ("dnd", "auto_answer", "send_video"))
        assert kept == {key: entities.async_get_entity_id("switch", "voip_stack", "phone_endpoint_desk_" + key)
            for key in kept}
        assert imported_groups == {s.subentry_id: s.as_dict() for s in lab.entry.subentries.values()
            if s.subentry_type == "group"}
        await lab.hass.services.async_call("voip_stack", "set_phone_memberships",
            {"phone": "desk", "field": "ring_group", "value": ""}, blocking=True)
        assert {s.subentry_id for s in lab.entry.subentries.values() if s.subentry_type == "group"} == set(imported_groups)
    finally:
        await platform.async_reset()


async def test_legacy_account_store_is_imported_before_account_entities_retire(hass):
    from homeassistant.helpers.storage import Store
    from custom_components.voip_stack import async_migrate_entry
    from custom_components.voip_stack.ha.configuration.phone_config import (
        LEGACY_INITIAL_ACCOUNT_STORE_KEY, LEGACY_INITIAL_ACCOUNT_STORE_VERSION,
    )

    entry = MockConfigEntry(domain="voip_stack", version=2, data={})
    entry.add_to_hass(hass)
    await Store(hass, LEGACY_INITIAL_ACCOUNT_STORE_VERSION, LEGACY_INITIAL_ACCOUNT_STORE_KEY).async_save({
        "extension": "0201", "groups": {"ring_group": "Saved ring", "conference_group": "Saved room",
                                         "conference_ring": True}})
    entities = er.async_get(hass)
    old = entities.async_get_or_create("text", "voip_stack", "phone_endpoint_default_extension", config_entry=entry)
    esp = entities.async_get_or_create("text", "esphome", "legacy-firmware-extension")
    assert await async_migrate_entry(hass, entry)
    account_row = next(row for row in entry.subentries.values() if row.subentry_type == "phone")
    assert account_row.data["extension"] == "0201" and account_row.data["conference_group"] == "Saved room"
    assert account_row.data["conference_ring"] is True
    retire_account_entities(hass, entry)
    assert entities.async_get(old.entity_id) is None
    assert entities.async_get(esp.entity_id) is esp
    assert account_row.data["extension"] == "0201" and account_row.data["conference_ring"] is True
