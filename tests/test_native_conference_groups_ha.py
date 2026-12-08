"""Native conference groups retain the established room and CSV contracts."""

from copy import deepcopy

import pytest

from .group_flow_test_inputs import open_group_form, submit_group_form, account_devices, member_rows
from .test_group_configuration_native_ha import add_account
from .test_managed_phones_ha import custom_integration_path as custom_integration_path, phone_lab as phone_lab

pytestmark = pytest.mark.ha


async def test_existing_conference_csv_migrates_once_to_ordered_native_groups(phone_lab):
    from custom_components.voip_stack.ha.configuration.group_config import group_records, reconcile_group_records, group_roster_entries
    from custom_components.voip_stack.pbx.plan.router import resolve_ha_router
    from custom_components.voip_stack.pbx.plan.routing import RouteAction
    from custom_components.voip_stack.pbx.plan.directory import GroupKind
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory

    lab = phone_lab
    first, _ = add_account(lab, "first", conference_group="CG Casa, CG Monitor", conference_ring=True)
    second, _ = add_account(lab, "second", conference_group="CG Casa", enabled=False)
    before = {row.subentry_id: deepcopy(dict(row.data)) for row in (first, second)}
    legacy = PhoneDirectory(compose_directory_entries(lab.hass, [], []))
    original_reference = next(row.reference.endpoint_id for row in legacy.snapshot() if row.name == "CG Casa")
    reconcile_group_records(lab.hass, lab.entry)
    groups = group_records(lab.entry, "conference")
    assert {row["name"] for row in groups.values()} == {"CG Casa", "CG Monitor"}
    assert next(row for row in groups.values() if row["name"] == "CG Casa")["members"] == ["first", "second"]
    assert first.data["conference_group"] == "CG Casa, CG Monitor"
    assert second.data["conference_group"] == "CG Casa"
    assert {row.subentry_id: dict(row.data) for row in (first, second)} == before
    reconcile_group_records(lab.hass, lab.entry)
    assert group_records(lab.entry, "conference") == groups
    rows = list(group_roster_entries(lab.hass, lab.entry))
    route = resolve_ha_router("CG Casa", rows)
    assert route.action is RouteAction.GROUP and route.entry.group.kind is GroupKind.CONFERENCE
    assert route.entry.group.members == ("first", "second")
    assert route.entry.group.ring_members == ("first",)
    refreshed = PhoneDirectory(compose_directory_entries(lab.hass, [], []))
    assert refreshed.resolve_reference(original_reference).name == "CG Casa"
    assert refreshed.resolve_reference(original_reference).group.members == legacy.resolve_reference(original_reference).group.members


async def test_native_conference_create_edit_empty_and_delete_keep_one_owner(phone_lab):
    from custom_components.voip_stack.ha.configuration.group_config import async_apply_group_updates, group_records, group_roster_entries
    from custom_components.voip_stack.ha.configuration.phone_config import endpoint_from_subentry

    lab = phone_lab
    first, _ = add_account(lab, "first")
    second, _ = add_account(lab, "second")
    devices = account_devices(lab, "first", "second")
    form = await open_group_form(lab, kind="conference")
    result = await submit_group_form(lab, form, {"name": "Board room", "members": member_rows(devices, "second", "first")})
    assert result["type"] == "create_entry"
    await async_apply_group_updates(lab.hass, lab.entry)
    group = next(row for row in lab.entry.subentries.values() if row.subentry_type == "group")
    identity = group.data["group_id"]
    assert group.data["kind"] == "conference" and group.data["members"] == ["second", "first"]
    assert first.data["conference_group"] == second.data["conference_group"] == "Board room"
    previous = group_records(lab.entry)
    form = await open_group_form(lab, subentry=group)
    result = await submit_group_form(lab, form, {"name": "New room", "extension": "055111", "members": member_rows(devices, "first", "second")})
    assert result["type"] == "abort"
    await async_apply_group_updates(lab.hass, lab.entry, previous)
    assert group.data["group_id"] == identity and group.data["members"] == ["first", "second"]
    assert first.data["conference_group"] == second.data["conference_group"] == "New room"
    assert endpoint_from_subentry(lab.entry, first).conference_group == "New room"
    rows = list(group_roster_entries(lab.hass, lab.entry))
    assert len(rows) == 1 and rows[0].extension == "055111" and rows[0].group.identity == identity
    form = await open_group_form(lab, subentry=group)
    result = await submit_group_form(lab, form, {"name": "New room", "members": []})
    assert result["type"] == "abort"
    await async_apply_group_updates(lab.hass, lab.entry, group_records(lab.entry))
    assert identity in group_records(lab.entry) and group.data["members"] == []
    assert first.data["conference_group"] == second.data["conference_group"] == ""
    previous = group_records(lab.entry)
    lab.hass.config_entries.async_remove_subentry(lab.entry, group.subentry_id)
    await async_apply_group_updates(lab.hass, lab.entry, previous)
    assert not group_records(lab.entry)
    assert first.data["conference_group"] == second.data["conference_group"] == ""


async def test_migration_preserves_exact_csv_alias_case_spacing_order_and_duplicates(phone_lab):
    from custom_components.voip_stack.ha.configuration.group_config import reconcile_group_records
    from custom_components.voip_stack.ha.configuration.group_memberships import sync_group_membership_projection
    from custom_components.voip_stack.ha.configuration.group_records import group_records

    lab = phone_lab
    first, _ = add_account(lab, "first", conference_group="CG Casa, CG Monitor")
    raw = "  cg monitor , CG CASA, CG-Casa  "
    second, _ = add_account(lab, "second", conference_group=raw)
    before = {row.subentry_id: deepcopy(dict(row.data)) for row in (first, second)}
    reconcile_group_records(lab.hass, lab.entry)
    sync_group_membership_projection(lab.hass, lab.entry)
    assert {row.subentry_id: dict(row.data) for row in (first, second)} == before
    assert second.data["conference_group"] == raw
    assert len(group_records(lab.entry, "conference")) == 2


@pytest.mark.parametrize("remove", [False, True], ids=["rename", "delete"])
async def test_populated_conference_updates_old_contact_csv_without_recreating_a_ghost(phone_lab, remove):
    from custom_components.voip_stack.ha.configuration.const import CONF_PHONEBOOK_CONTACTS
    from custom_components.voip_stack.ha.configuration.group_config import reconcile_group_records, group_records, async_apply_group_updates
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.pbx.plan.directory import GroupKind

    lab = phone_lab
    phone, _ = add_account(lab, "desk", conference_group="Legacy room")
    contact = {"id": "door", "name": "Door", "number": "333", "metadata": {
        "conference_group": "Legacy room", "conference_ring": True, "preserved": "original"}}
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, CONF_PHONEBOOK_CONTACTS: [contact]})
    reconcile_group_records(lab.hass, lab.entry)
    previous = group_records(lab.entry)
    row = next(item for item in lab.entry.subentries.values() if item.subentry_type == "group")
    assert row.data["members"] == ["desk", "door"]
    if remove:
        lab.hass.config_entries.async_remove_subentry(lab.entry, row.subentry_id)
    else:
        lab.hass.config_entries.async_update_subentry(lab.entry, row, title="New room", data={**row.data, "name": "New room"})
    await async_apply_group_updates(lab.hass, lab.entry, previous)
    expected = "" if remove else "New room"
    assert phone.data["conference_group"] == expected
    assert contact_dicts(lab.entry) == [{**contact, "metadata": {**contact["metadata"], "conference_group": expected}}]
    published = [item for item in compose_directory_entries(lab.hass, [], [])
                 if item.group is not None and item.group.kind is GroupKind.CONFERENCE]
    assert [item.name for item in published] == ([] if remove else ["New room"])


async def test_administrator_conference_import_after_migration_uses_the_same_native_owner(phone_lab):
    import json
    from unittest.mock import AsyncMock
    from homeassistant.core import ServiceCall
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.configuration.group_config import reconcile_group_records, group_records
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.services.phonebook_services import build_phonebook_service_handlers
    from custom_components.voip_stack.ha.services.group_membership_commands import async_set_phone_memberships_service
    from custom_components.voip_stack.ha.directory.directory_runtime import compose_directory_entries
    from custom_components.voip_stack.pbx.plan.directory import GroupKind

    lab = phone_lab
    add_account(lab, "desk")
    reconcile_group_records(lab.hass, lab.entry)
    handlers = build_phonebook_service_handlers(AsyncMock())
    contact = {"id": "door", "name": "Door", "number": "333", "metadata": {
        "conference_group": "Imported room", "conference_ring": True}}

    async def imported(value):
        await handlers["set_contacts"](ServiceCall(lab.hass, "voip_stack", "set_contacts", {"roster_json": json.dumps(value)}))

    await imported([contact])
    records = group_records(lab.entry, "conference")
    assert len(records) == 1
    identity, record = next(iter(records.items()))
    assert record["name"] == "Imported room" and record["members"] == ["door"]
    await async_set_phone_memberships_service(ServiceCall(lab.hass, "voip_stack", "set_phone_memberships", {
        "phone": "desk", "field": "conference_group", "value": [identity]}))
    assert group_records(lab.entry, "conference")[identity]["members"] == ["door", "desk"]
    before = {key: deepcopy(dict(row.data)) for key, row in lab.entry.subentries.items()}
    with pytest.raises(ServiceValidationError, match="existing"):
        await async_set_phone_memberships_service(ServiceCall(lab.hass, "voip_stack", "set_phone_memberships", {
            "phone": "desk", "field": "conference_group", "value": ["Unknown room"]}))
    assert {key: dict(row.data) for key, row in lab.entry.subentries.items()} == before
    await imported([{**contact, "name": "Renamed contact", "number": "334"}])
    assert group_records(lab.entry, "conference")[identity]["members"] == ["door", "desk"]
    assert contact_dicts(lab.entry)[0]["metadata"]["conference_group"] == "Imported room"
    published = [row for row in compose_directory_entries(lab.hass, [], [])
                 if row.group is not None and row.group.kind is GroupKind.CONFERENCE]
    assert len(published) == 1 and published[0].group.identity == identity
    await handlers["remove_contact"](ServiceCall(lab.hass, "voip_stack", "remove_contact", {"name": "door"}))
    assert group_records(lab.entry, "conference")[identity]["members"] == ["desk"]
    assert contact_dicts(lab.entry) == []
