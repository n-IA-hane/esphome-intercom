"""The account switch, editor and action share one outbound call permission."""

import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState, SOURCE_RECONFIGURE
from homeassistant.core import Context
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityCategory

from custom_components.voip_stack.ha.composition.native_services import register_native_services
from custom_components.voip_stack.ha.configuration.account_policy import async_update_external_call_access
from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry
from custom_components.voip_stack.pbx.plan.trunk_policy import (
    EXTERNAL_CALL_ALLOWED_NUMBERS,
    EXTERNAL_CALL_BLOCKED_ENDPOINTS,
    external_call_denied,
)
from .support.ha_frontend import prepare_frontend_dependency
from .test_account_settings_transactions_ha import account
from .test_automation_originate_ha import assert_call_resources_released
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks
from .test_sip_capabilities_ha import wait_until
from .test_managed_phones_ha import (
    account_service_device,
    custom_integration_path as custom_integration_path,
    managed as managed,
    phone_lab as phone_lab,
    phone_record,
)

pytestmark = pytest.mark.ha


@pytest.fixture
async def switches(phone_lab):
    lab = phone_lab
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source",
                                       "network", "stream", "web_rtc", "stt", "tts", "voip_stack"})
    prepare_frontend_dependency(lab.hass)
    await register_native_services(lab.hass)
    await account(lab, "desk", "desk", "201", username_source="user",
                  external_call_allowed_numbers=["0023", "+123"])
    await account(lab, "office", "office", "202", username_source="user")
    sync_registry_from_entry(lab.hass, lab.entry)
    async_update_external_call_access(lab.hass, lab.entry, "desk", False)
    lab.entry.mock_state(lab.hass, ConfigEntryState.LOADED)
    await lab.hass.config_entries.async_forward_entry_setups(lab.entry, ["switch"])
    try:
        yield lab
    finally:
        await lab.hass.config_entries.async_unload_platforms(lab.entry, ["switch"])


def permission(lab, identity):
    registry = er.async_get(lab.hass)
    uid = f"phone_endpoint_{identity}_allow_external_calls"
    entity_id = registry.async_get_entity_id("switch", "voip_stack", uid)
    assert entity_id is not None
    row = registry.async_get(entity_id)
    assert row.entity_category == EntityCategory.CONFIG
    assert row.translation_key == "phone_endpoint_allow_external_calls"
    assert row.config_subentry_id == lab.runtime.endpoints.subentry_ids[identity]
    assert row.device_id == lab.runtime.endpoints.require(identity).ha_device_id
    return row


async def test_switch_and_service_share_live_access_without_removing_number_exceptions(switches, hass_admin_user):
    lab = switches
    desk, office = permission(lab, "desk"), permission(lab, "office")
    states = lab.hass.states
    assert states.get(desk.entity_id).state == "off"
    assert states.get(desk.entity_id).name == "Desk Can call external numbers"
    assert states.get(office.entity_id).state == "on"
    assert EXTERNAL_CALL_ALLOWED_NUMBERS not in states.get(desk.entity_id).attributes
    transport = lab.runtime.transport_config
    lab.runtime.endpoints.claim_call("desk", "active")
    await lab.hass.services.async_call("switch", "turn_on", {"entity_id": desk.entity_id},
                                       blocking=True, context=Context(user_id=hass_admin_user.id))
    assert states.get(desk.entity_id).state == "on"
    assert EXTERNAL_CALL_BLOCKED_ENDPOINTS not in lab.entry.data
    await lab.hass.services.async_call("voip_stack", "set_external_call_access",
                                       {"device_id": desk.device_id, "allowed": False}, blocking=True)
    assert states.get(desk.entity_id).state == "off"
    assert states.get(office.entity_id).state == "on"
    assert lab.entry.data[EXTERNAL_CALL_BLOCKED_ENDPOINTS] == ["desk"]
    assert lab.runtime.transport_config is transport
    assert lab.runtime.endpoints.require("desk").active_call_id == "active"
    assert external_call_denied(transport, "desk", number="0023") == ""
    assert external_call_denied(transport, "desk", number="23") == "desk"
    assert external_call_denied(transport, "desk", number="+123") == ""
    row = lab.entry.subentries[desk.config_subentry_id]
    assert row.data[EXTERNAL_CALL_ALLOWED_NUMBERS] == ["0023", "+123"]
    assert "allow_external_calls" not in row.data


async def test_switch_preserves_admin_check_and_internal_automation_context(switches, hass_admin_user):
    lab = switches
    office = permission(lab, "office")
    user = await lab.hass.auth.async_create_user("Operator", group_ids=[GROUP_ID_USER])
    assert not user.is_admin
    assert user.permissions.check_entity(office.entity_id, "control")
    target = {"entity_id": office.entity_id}
    with pytest.raises(Unauthorized):
        await lab.hass.services.async_call("switch", "turn_off", target, blocking=True, context=Context(user_id=user.id))
    assert lab.hass.states.get(office.entity_id).state == "on"
    assert lab.entry.data[EXTERNAL_CALL_BLOCKED_ENDPOINTS] == ["desk"]
    await lab.hass.services.async_call("switch", "turn_off", target, blocking=True)
    assert lab.hass.states.get(office.entity_id).state == "off"
    assert lab.entry.data[EXTERNAL_CALL_BLOCKED_ENDPOINTS] == ["desk", "office"]


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("saved,typed", [("78001", "+78001"), ("+78001", "78001")])
@pytest.mark.parametrize("by_name", [False, True])
@pytest.mark.parametrize("allowed", [False, True])
async def test_number_exception_matches_the_literal_or_the_named_contacts_number(
    queue_lab, saved, typed, by_name, allowed
):
    """Observe the Request-URI on the test provider after changing the account permission."""
    from custom_components.voip_stack.core.sip import parse_sip_uri
    from custom_components.voip_stack.ha.configuration.account_records import phone_subentry_by_endpoint_id
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.configuration.contact_rules import contact_from_data
    from custom_components.voip_stack.ha.configuration.contact_writer import replace_contacts
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device

    lab = queue_lab
    entry, registry = config_entry(lab.hass), lab.runtime.endpoints
    contact = {"id": "Supplier", "name": "Supplier", "number": saved}
    replace_contacts(lab.hass, entry, [*contact_dicts(entry), contact])
    lab.roster.append(contact_from_data(contact))
    lab.runtime.directory.replace(lab.roster)
    row = phone_subentry_by_endpoint_id(entry, "bedroom1")
    device = async_ensure_endpoint_device(lab.hass, entry, registry.require("bedroom1"), registry)
    expected, other = (saved, typed) if by_name else (typed, saved)
    lab.hass.config_entries.async_update_subentry(entry, row, data={
        **row.data, EXTERNAL_CALL_ALLOWED_NUMBERS: [expected if allowed else other]})
    await lab.hass.services.async_call("voip_stack", "set_external_call_access",
        {"device_id": device.id, "allowed": False}, blocking=True)
    caller, _ = await lab.caller(name="bedroom1", address="127.0.0.3")
    try:
        result = await caller.invite(target="Supplier" if by_name else typed, remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
        if result == "ringing":
            result = await caller.wait_for_final(timeout=3)
        if allowed:
            assert result == "in_call"
            invite, = lab.phones[0].invites
            assert parse_sip_uri(invite.uri).user == expected
            assert not lab.phones[1].invites
        else:
            assert caller.last_sip_status_code == 403
            assert not any(phone.invites for phone in lab.phones)
    finally:
        await caller.terminate()
    await wait_until(lambda: not lab.calls.sessions)
    assert_call_resources_released(lab)


async def test_account_editor_and_renamed_switch_stay_in_sync(switches):
    lab = switches
    desk = permission(lab, "desk")
    registry = er.async_get(lab.hass)
    renamed = registry.async_update_entity(desk.entity_id, new_entity_id="switch.desk_outbound")
    await lab.hass.async_block_till_done()
    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": desk.config_subentry_id})
    values = form["data_schema"]({"password": ""})
    assert values["allow_external_calls"] is False
    values["allow_external_calls"] = True
    saved = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], values)
    assert saved["reason"] == "reconfigure_successful"
    await lab.hass.async_block_till_done()
    assert lab.hass.states.get(renamed.entity_id).state == "on"
    await lab.hass.services.async_call("switch", "turn_off", {"entity_id": renamed.entity_id}, blocking=True)
    reopened = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "phone"),
        context={"source": SOURCE_RECONFIGURE, "subentry_id": desk.config_subentry_id})
    assert reopened["data_schema"]({"password": ""})["allow_external_calls"] is False
    lab.hass.config_entries.subentries.async_abort(reopened["flow_id"])


async def test_managed_phone_has_one_switch_on_the_account_and_removes_it_with_the_account(switches, managed):
    lab = managed
    lab.controller.start()
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    phone = phone_record(lab)
    service = account_service_device(lab)
    switch = permission(lab, phone.endpoint_id)
    assert switch.device_id == service.id != lab.device.id
    await lab.hass.services.async_call("switch", "turn_off", {"entity_id": switch.entity_id}, blocking=True)
    assert external_call_denied(lab.runtime.transport_config, phone.endpoint_id) == phone.endpoint_id
    await lab.hass.services.async_call("voip_stack", "set_external_call_access",
                                       {"device_id": lab.device.id, "allowed": True}, blocking=True)
    assert lab.hass.states.get(switch.entity_id).state == "on"
    lab.hass.config_entries.async_remove_subentry(lab.entry, switch.config_subentry_id)
    await lab.hass.async_block_till_done(wait_background_tasks=True)
    assert er.async_get(lab.hass).async_get(switch.entity_id) is None
    assert lab.hass.states.get(switch.entity_id) is None
