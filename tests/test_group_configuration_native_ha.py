"""Native group flows preserve ordered canonical membership and HA ownership."""

from custom_components.voip_stack.pbx.call.causes import TerminalReason


import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.helpers import device_registry as dr

from .test_managed_phones_ha import custom_integration_path as custom_integration_path
from .test_managed_phones_ha import phone_lab as phone_lab
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_until
from .support.ha_frontend import prepare_frontend_dependency

pytestmark = pytest.mark.ha


def add_account(lab, username, **fields):
    from custom_components.voip_stack.ha.entities.endpoint_device import async_ensure_endpoint_device
    from custom_components.voip_stack.ha.configuration.phone_config import sync_registry_from_entry

    row = ConfigSubentry(subentry_type="phone", title=username, unique_id="phone:" + username,
        data={"kind": "sip_account", "name": username, "username": username,
              "password": "fixture-only-password", **fields})
    lab.hass.config_entries.async_add_subentry(lab.entry, row)
    sync_registry_from_entry(lab.hass, lab.entry)
    registry = lab.runtime.endpoints
    device = async_ensure_endpoint_device(lab.hass, lab.entry, registry.require(username), registry)
    return row, device


def prepare_flows(lab):
    lab.hass.config.components.update({"assist_pipeline", "ffmpeg", "http", "lovelace", "media_source", "network"})
    prepare_frontend_dependency(lab.hass)


async def test_queue_editor_offers_department_mailbox_separately_from_its_phone(phone_lab):
    lab = phone_lab
    prepare_flows(lab)
    add_account(lab, "receipts", extension="3000", voicemail={"enabled": True, "max_seconds": 180})
    add_account(lab, "sales", extension="3001")
    flows = lab.hass.config_entries.subentries
    form = await flows.async_init((lab.entry.entry_id, "group"), context={"source": "user", "language": "it"})
    form = await flows.async_configure(form["flow_id"], {"kind": "queue"})
    section = next(field for key, field in form["data_schema"].schema.items() if key.schema == "fallbacks")
    options = next(field.config["options"] for key, field in section.schema.schema.items()
                   if key.schema == "fallback_no_agents")
    choices = {item["value"]: item["label"] for item in options}
    assert "voicemail.sales" not in choices
    mailbox = next(value for value in choices if "3000" in value)
    assert mailbox != choices["receipts"] and "receipts" in mailbox
    result = await flows.async_configure(form["flow_id"], {"name": "Reception", "members": [],
        "fallback_no_agents": mailbox})
    assert result["type"] == "create_entry"
    saved = next(row for row in lab.entry.subentries.values() if row.subentry_type == "group")
    assert saved.data["policy"]["fallback_no_agents"] == "voicemail.receipts"
    from custom_components.voip_stack.ha.configuration.account_migration_records import rewrite_account_record
    renamed = rewrite_account_record(
        {"policy": {"fallback_no_agents": "voicemail.receipts"}}, "group", {"receipts": "billing"})
    assert renamed["policy"]["fallback_no_agents"] == "voicemail.billing"


async def test_group_refresh_reads_native_groups_once_for_all_accounts(phone_lab, monkeypatch):
    from custom_components.voip_stack.ha.configuration import group_records
    from custom_components.voip_stack.ha.configuration.group_config import reconcile_group_records
    from custom_components.voip_stack.ha.configuration.group_memberships import sync_group_membership_projection

    lab = phone_lab
    add_account(lab, "desk", queues=["Support"], ring_group="Reception")
    add_account(lab, "office", queues=["Support", "Escalation"])
    reconcile_group_records(lab.hass, lab.entry)
    reads = []
    original = group_records.group_subentries

    def counted(entry):
        rows = original(entry)
        reads.extend(row.subentry_id for row in rows)
        return rows

    monkeypatch.setattr(group_records, "group_subentries", counted)
    sync_group_membership_projection(lab.hass, lab.entry)
    assert len(reads) == len(set(reads)) == 3
    assert lab.runtime.endpoints.require("desk").queues == ("Support",)
    assert lab.runtime.endpoints.require("desk").ring_group == "Reception"
    assert lab.runtime.endpoints.require("office").queues == ("Support", "Escalation")


async def test_one_time_phone_declarations_become_the_single_group_owner(phone_lab):
    from custom_components.voip_stack.ha.configuration.group_config import group_records, reconcile_group_records
    from custom_components.voip_stack.ha.configuration.group_memberships import iter_phone_memberships
    from custom_components.voip_stack.ha.configuration.group_records import project_phone_memberships

    lab = phone_lab
    first, _ = add_account(lab, "First @ 100%", queues=["Support"], ring_group="Reception")
    add_account(lab, "Second, account", queues=["Support"])
    reconcile_group_records(lab.hass, lab.entry)
    groups = group_records(lab.entry)
    queue = next(record for record in groups.values() if record["kind"] == "queue")
    assert queue["members"] == ["First @ 100%", "Second, account"]
    assert queue["policy"]["agent_order"] == queue["members"]
    assert lab.entry.data["group_membership_version"] == 1
    assert "queues" not in first.data and "ring_group" not in first.data
    assert project_phone_memberships(lab.entry, "First @ 100%", {}) == {
        "queues": ["Support"], "ring_group": "Reception"}
    # An obsolete field cannot resurrect a removed assignment after conversion.
    lab.hass.config_entries.async_update_subentry(lab.entry, first, data={**first.data, "queues": ["Injected"]})
    reconcile_group_records(lab.hass, lab.entry)
    assert dict(iter_phone_memberships(lab.hass, lab.entry, "queue"))["First @ 100%"] == ("Support",)
    assert group_records(lab.entry) == groups


async def test_native_ring_editor_projects_policy_and_public_destinations(phone_lab):
    from custom_components.voip_stack.pbx.plan.dial_plan import RingPolicy
    from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries

    lab = phone_lab
    prepare_flows(lab)
    _account, device = add_account(lab, "Literal @ account")
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, "group_membership_version": 1})
    form = await lab.hass.config_entries.subentries.async_init(
        (lab.entry.entry_id, "group"), context={"source": "user"})
    form = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {"kind": "ring"})
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({
        "name": "Reception", "members": [{"device": device.id}, {"destination": "+3902123456"},
                                             {"destination": "sip:door@example.net"}],
        "strategy": "sequential", "inherit_ringing_timeout": False, "overall_timeout": 30, "step_timeout": 15,
        "fallback": "Literal @ account", "keep_empty": True,
    }))
    assert result["type"] == "create_entry"
    row = next(row for row in lab.entry.subentries.values() if row.subentry_type == "group")
    assert row.data["members"] == ["Literal @ account", "+3902123456", "sip:door@example.net"]
    assert "ring_order" not in row.data and "ring_destinations" not in row.data
    (published,) = list(group_roster_entries(lab.hass, lab.entry))
    policy = RingPolicy.from_metadata(published.metadata)
    assert policy.strategy == "sequential" and policy.overall_timeout == 30 and policy.step_timeout == 15
    assert published.metadata["members"] == row.data["members"]
    assert published.metadata["fallback_destination"] == "Literal @ account"


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_reconfigured_ring_extensions_stay_local_after_reopening(queue_lab, custom_integration_path):
    """The editor submits nested settings. Dial both saved numbers with a trunk available."""
    from custom_components.voip_stack.core.sip import parse_sip_uri
    from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries
    from custom_components.voip_stack.ha.configuration.store import config_entry
    from .test_automation_originate_ha import assert_call_resources_released

    room = queue_lab
    prepare_flows(room)
    entry = config_entry(room.hass)
    room.hass.config_entries.async_update_entry(entry, data={**entry.data, "group_membership_version": 1})
    flows = room.hass.config_entries.subentries
    groups = [("Phones", "0315", "bedroom0"), ("Team", "821", "bedroom1")]
    for name, number, member in groups:
        form = await flows.async_init((entry.entry_id, "group"), context={"source": "user"})
        form = await flows.async_configure(form["flow_id"], {"kind": "ring"})
        fields = {"name": name, "members": [{"destination": member}]}
        result = await flows.async_configure(form["flow_id"], fields)
        assert result["type"] == "create_entry"
        row = next(item for item in entry.subentries.values() if item.subentry_type == "group" and item.title == name)
        context = {"source": "reconfigure", "subentry_id": row.subentry_id}
        form = await flows.async_init((entry.entry_id, "group"), context=context)
        result = await flows.async_configure(form["flow_id"], {
            **fields, "settings": {"extension": number, "keep_empty": True}})
        assert result["reason"] == "reconfigure_successful"
        reopened = await flows.async_init((entry.entry_id, "group"), context=context)
        assert reopened["data_schema"]({})["extension"] == row.data["extension"] == number
        flows.async_abort(reopened["flow_id"])

    room.roster.extend(group_roster_entries(room.hass, entry))
    room.runtime.directory.replace(room.roster)
    for index, (_, number, member) in enumerate(groups):
        caller, audio = await room.caller()
        try:
            result = await caller.invite(target=number, remote_host="127.0.0.1",
                remote_sip_port=room.runtime.transport_config["sip_port"], timeout=3)
            if result in ("ringing", "progress"):
                result = await caller.wait_for_final(timeout=3)
            assert result == "in_call"
            assert room.calls.get_session(caller.dialog_ids.call_id).route_kind == "group"
            assert sum(len(phone.invites) for phone in room.phones) == index + 1
            invite, = room.phones[index].invites
            assert parse_sip_uri(invite.uri).user == member
        finally:
            if caller.dialog:
                await caller.terminate()
            await caller.close()
            audio.close()
            await wait_until(lambda: not room.calls.sessions)
        assert_call_resources_released(room)


async def test_queue_missing_device_remains_editable_and_uses_one_ordered_list(phone_lab):
    from custom_components.voip_stack.ha.configuration.group_config import group_records, normalize_group_data

    lab = phone_lab
    prepare_flows(lab)
    _account, device = add_account(lab, "Live account")
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, "group_membership_version": 1})
    data = normalize_group_data({"kind": "queue", "name": "Support", "members": ["Missing account", "Live account"]})
    row = ConfigSubentry(subentry_type="group", title="Support", unique_id="group:" + data["group_id"], data=data)
    lab.hass.config_entries.async_add_subentry(lab.entry, row)
    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "group"),
        context={"source": "reconfigure", "subentry_id": row.subentry_id})
    assert form["type"] == "form"
    defaults = form["data_schema"]({})
    assert defaults["members"] == [{"destination": "Missing account"}, {"device": device.id}]
    assert defaults["waiting_tone"] is False
    assert "queue_members" not in defaults and "agent_order" not in defaults
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {
        **defaults, "members": [{"device": device.id}], "retry_delay": 0.1,
        "hold_media": {"media_content_id": "media-source://media_source/local/wait.wav", "media_content_type": "music"},
        "fallback_timeout": "sip:fallback@example.net",
    })
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    assert row.data["members"] == ["Live account"]
    assert "agent_order" not in row.data["policy"]
    assert group_records(lab.entry)[data["group_id"]]["policy"]["agent_order"] == ["Live account"]
    assert row.data["policy"]["retry_delay"] == 0.1
    assert row.data["policy"]["hold_media"] == "media-source://media_source/local/wait.wav"
    assert row.data["policy"]["fallback_timeout"] == "sip:fallback@example.net"


async def test_paging_flow_owns_one_service_device_and_keeps_receiver_order(phone_lab):
    from custom_components.voip_stack.ha.configuration.paging_config import sync_paging_devices

    lab = phone_lab
    prepare_flows(lab)
    _first, first_device = add_account(lab, "First")
    _second, second_device = add_account(lab, "Second")
    form = await lab.hass.config_entries.subentries.async_init(
        (lab.entry.entry_id, "paging"), context={"source": "user"})
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], form["data_schema"]({
        "name": "Announcement", "members": [{"device": second_device.id}, {"device": first_device.id}],
    }))
    assert result["type"] == "create_entry"
    row = next(row for row in lab.entry.subentries.values() if row.subentry_type == "paging")
    sync_paging_devices(lab.hass, lab.entry)
    registry = dr.async_get(lab.hass)
    device = registry.async_get_device_by_identifier(("voip_stack", "paging:" + row.data["paging_group_id"]), lab.entry.entry_id)
    identity = device.id
    assert device.config_subentry_id == row.subentry_id
    assert row.data["members"] == ["Second", "First"] and row.data["enabled"] is True
    assert "enabled" not in form["data_schema"]({})
    from custom_components.voip_stack.switch import NativeServiceEnabledSwitch
    switch = NativeServiceEnabledSwitch(lab.entry, row.subentry_id)
    switch.hass = lab.hass
    await switch.async_turn_off()
    assert row.data["enabled"] is False
    assert row.data["answer_timeout"] is None
    registry.async_update_device(identity, name_by_user="My announcement")
    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "paging"),
        context={"source": "reconfigure", "subentry_id": row.subentry_id})
    defaults = form["data_schema"]({})
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"], {**defaults, "name": "Renamed announcement"})
    assert result["type"] == "abort"
    sync_paging_devices(lab.hass, lab.entry)
    kept = registry.async_get_device_by_identifier(("voip_stack", "paging:" + row.data["paging_group_id"]), lab.entry.entry_id)
    assert row.data["enabled"] is False
    assert kept.id == identity and kept.name_by_user == "My announcement"
    assert row.data["members"] == ["Second", "First"]
    assert row.data["answer_timeout"] is None


@pytest.mark.parametrize("saved", [0, 5])
async def test_paging_form_preserves_explicit_answer_window_and_can_restore_inheritance(phone_lab, saved):
    lab = phone_lab
    prepare_flows(lab)
    from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group
    add_account(lab, "Receiver")
    data = normalize_paging_group({"timeout": 120, "name": "Announcement", "members": ["Receiver"], "answer_timeout": saved})
    row = ConfigSubentry(subentry_type="paging", title="Announcement", unique_id="paging:" + data["paging_group_id"], data=data)
    lab.hass.config_entries.async_add_subentry(lab.entry, row)
    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "paging"),
        context={"source": "reconfigure", "subentry_id": row.subentry_id})
    defaults = form["data_schema"]({})
    assert defaults["inherit_ringing_timeout"] is False
    assert defaults["answer_timeout"] == saved
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"],
        {**defaults, "inherit_ringing_timeout": True})
    assert result["type"] == "abort", result.get("errors")
    assert row.data["answer_timeout"] is None

    form = await lab.hass.config_entries.subentries.async_init((lab.entry.entry_id, "paging"),
        context={"source": "reconfigure", "subentry_id": row.subentry_id})
    result = await lab.hass.config_entries.subentries.async_configure(form["flow_id"],
        {**form["data_schema"]({}), "name": "Receiver"})
    assert result["errors"] == {"base": "invalid_paging_group"}
    assert row.data["name"] == "Announcement"


async def test_native_application_entities_follow_existing_owners_without_polling(phone_lab):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from homeassistant.components.sensor import SensorEntity
    from homeassistant.helpers import entity_registry as er
    from custom_components.voip_stack import sensor, switch
    from custom_components.voip_stack.ha.composition.queue.queue_manager import async_setup_queues
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data, sync_group_devices
    from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group, sync_paging_devices
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.ha.sip.endpoint_termination import EndpointTerminationHandler
    from custom_components.voip_stack.ha.entities.service_entity import NativeServiceEntity
    from custom_components.voip_stack.drivers.sip.sip_registrar import SipAccount
    from custom_components.voip_stack.ha.directory.account_runtime import recompute_account_availability
    from .test_sip_account_username_identity_ha import register_client

    lab = phone_lab
    username = "Queue @ account"
    add_account(lab, username)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, "group_membership_version": 1})
    queue = normalize_group_data({"kind": "queue", "name": "Support", "members": [username]})
    row = ConfigSubentry(subentry_type="group", title="Support", unique_id="group:" + queue["group_id"], data=queue)
    lab.hass.config_entries.async_add_subentry(lab.entry, row)
    paging = normalize_paging_group({"timeout": 120, "name": "Announcement", "members": [username]})
    page = ConfigSubentry(subentry_type="paging", title="Announcement", unique_id="paging:" + paging["paging_group_id"], data=paging)
    lab.hass.config_entries.async_add_subentry(lab.entry, page)
    sync_group_devices(lab.hass, lab.entry)
    sync_paging_devices(lab.hass, lab.entry)
    devices, registry = dr.async_get(lab.hass), er.async_get(lab.hass)
    pbx = devices.async_get_or_create(config_entry_id=lab.entry.entry_id,
        identifiers={("voip_stack", lab.entry.entry_id)}, name="VoIP Stack", model="PBX")
    manager = await async_setup_queues(lab.hass, lab.entry)
    captured = []

    def capture(entities, **kwargs):
        for entity in entities:
            if not isinstance(entity, NativeServiceEntity):
                continue
            domain = "sensor" if isinstance(entity, SensorEntity) else "switch"
            identifier = next(iter(entity.device_info["identifiers"]))
            device = devices.async_get_device_by_identifier(identifier, lab.entry.entry_id)
            native = registry.async_get_or_create(domain, "voip_stack", entity.unique_id, config_entry=lab.entry,
                config_subentry_id=kwargs.get("config_subentry_id"), device_id=device.id)
            entity.hass, entity.entity_id, entity._ready = lab.hass, native.entity_id, True
            entity.async_write_ha_state = Mock()
            entity.async_remove = AsyncMock()
            captured.append(entity)

    await sensor.async_setup_entry(lab.hass, lab.entry, capture)
    await switch.async_setup_entry(lab.hass, lab.entry, capture)
    try:
        assert all(not entity.should_poll for entity in captured)
        pbx_counts = {entity.key: entity for entity in captured if isinstance(entity, sensor.PbxCountSensor)}
        queue_counts = {entity.key: entity for entity in captured if isinstance(entity, sensor.QueueCountSensor)}
        toggles = {entity.subentry_id: entity for entity in captured if isinstance(entity, switch.NativeServiceEnabledSwitch)}
        assert set(pbx_counts) == {"active_calls", "registered_contacts"}
        assert all(registry.async_get(entity.entity_id).device_id == pbx.id for entity in pbx_counts.values())
        assert all(registry.async_get(entity.entity_id).config_subentry_id == row.subentry_id for entity in queue_counts.values())
        assert set(toggles) == {row.subentry_id, page.subentry_id}
        assert queue_counts["waiting"].native_value == queue_counts["available_agents"].native_value == 0
        session = lab.runtime.sip.upsert("native-active-counter", state="ringing", owner="router")
        await lab.hass.async_block_till_done()
        assert pbx_counts["active_calls"].native_value == 1
        lab.runtime.sip.upsert(session.call_id, state="in_call", owner="router")
        session.event_context.connected_at -= 5
        pbx_counts["active_calls"].async_write_ha_state.reset_mock()
        # Even if the SIP transaction keeps draining, the caller has hung up.
        assert EndpointTerminationHandler(lab.hass).request(
            session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
        assert not session.live and not session.terminated.is_set()
        pbx_counts["active_calls"].async_write_ha_state.assert_called_once()
        assert pbx_counts["active_calls"].native_value == 0
        assert session.event_context.duration_seconds == 5
        await asyncio.wait_for(session.terminated.wait(), 2)
        assert session.event_context.duration_seconds == 5
        assert pbx_counts["active_calls"].native_value == 0
        lab.registrar.enabled = True
        lab.registrar.update_accounts([SipAccount(username, username, "fixture-only-password")])
        await register_client(lab, SimpleNamespace(username=username, password="fixture-only-password"))
        recompute_account_availability(lab.hass)
        await lab.hass.async_block_till_done()
        assert pbx_counts["registered_contacts"].native_value == 1
        assert queue_counts["available_agents"].native_value == 1
        queue_counts["available_agents"].async_write_ha_state.assert_called()
        manager.set_agent_state(queue["group_id"], username, "paused")
        await lab.hass.async_block_till_done()
        assert queue_counts["available_agents"].native_value == 0
        # A new queue excludes the last paused operator. Explicitly allow
        # waiting without staff for the counter and entity lifetime checks.
        assert manager.admission_rejection(queue["group_id"]).cause == "queue_join_empty"
        manager.configure(queue["group_id"], {"join_when": "always"})
        ticket = manager.enqueue(queue["group_id"], "queued-native-state", 1)
        await lab.hass.async_block_till_done()
        assert queue_counts["waiting"].native_value == 1
        queue_counts["waiting"].async_write_ha_state.assert_called()
        manager.finish(ticket)
        await lab.hass.async_block_till_done()
        assert queue_counts["waiting"].native_value == 0
        await toggles[row.subentry_id].async_turn_off()
        await toggles[page.subentry_id].async_turn_off()
        await lab.hass.async_block_till_done()
        assert row.data["enabled"] is False and page.data["enabled"] is False
        assert manager.policy(queue["group_id"]).enabled is False
        assert row.data["members"] == [username] and page.data["members"] == [username]
        kept_ids = {entity.unique_id: entity.entity_id for entity in captured}
        lab.hass.config_entries.async_update_subentry(lab.entry, row, title="Renamed", data={**row.data, "name": "Renamed"})
        await lab.hass.async_block_till_done()
        assert all(entity.entity_id == kept_ids[entity.unique_id] for entity in captured)
        assert all(registry.async_get(entity.entity_id) is not None for entity in captured)
    finally:
        await manager.close()
        lab.runtime.queues = None


async def test_contact_ring_declarations_convert_once_to_public_group_members(phone_lab):
    from custom_components.voip_stack.ha.configuration.group_config import group_records, reconcile_group_records

    lab = phone_lab
    add_account(lab, 'Operator', ring_group='Reception')
    contact = ConfigSubentry(subentry_type='contact', title='Courier', unique_id='contact:private-contact-id',
        data={'id': 'private-contact-id', 'name': 'Courier', 'number': '+3902123456',
              'metadata': {'ring_group': 'Reception'}})
    lab.hass.config_entries.async_add_subentry(lab.entry, contact)
    reconcile_group_records(lab.hass, lab.entry)
    group = next(row for row in lab.entry.subentries.values() if row.subentry_type == 'group')
    assert group.data['members'] == ['Operator', '+3902123456']
    assert 'ring_group' not in contact.data['metadata']
    assert all('private-contact-id' not in value for value in group.data['members'])
    lab.hass.config_entries.async_update_subentry(lab.entry, group, data={**group.data, 'members': ['Operator']})
    reconcile_group_records(lab.hass, lab.entry)
    assert next(iter(group_records(lab.entry).values()))['members'] == ['Operator']


async def test_administrator_contact_import_consumes_group_commands_without_shadow_membership(phone_lab):
    import json
    from unittest.mock import AsyncMock
    from homeassistant.core import ServiceCall
    from custom_components.voip_stack.ha.configuration.contact_config import contact_dicts
    from custom_components.voip_stack.ha.configuration.group_config import group_records, reconcile_group_records
    from custom_components.voip_stack.ha.services.phonebook_services import build_phonebook_service_handlers

    lab = phone_lab
    add_account(lab, 'Operator', ring_group='Reception')
    reconcile_group_records(lab.hass, lab.entry)
    refresh = AsyncMock()
    handlers = build_phonebook_service_handlers(refresh_and_push_phonebook=refresh)
    await handlers['add_contact'](ServiceCall(lab.hass, 'voip_stack', 'add_contact', {
        'name': 'Courier', 'number': '+3902123456', 'ring_group': 'Reception'}))
    assert next(iter(group_records(lab.entry).values()))['members'] == ['Operator', '+3902123456']
    assert 'ring_group' not in contact_dicts(lab.entry)[0]['metadata']
    await handlers['add_contact'](ServiceCall(lab.hass, 'voip_stack', 'add_contact', {
        'name': 'Courier', 'number': '+3902123456', 'ring_group': ''}))
    assert next(iter(group_records(lab.entry).values()))['members'] == ['Operator']
    await handlers['set_contacts'](ServiceCall(lab.hass, 'voip_stack', 'set_contacts', {'roster_json': json.dumps([
        {'id': 'administrator-import', 'name': 'Dispatcher', 'sip_uri': 'sip:dispatcher@example.net',
         'metadata': {'ring_group': 'Reception'}}])}))
    assert next(iter(group_records(lab.entry).values()))['members'] == ['Operator', 'sip:dispatcher@example.net']
    assert 'ring_group' not in contact_dicts(lab.entry)[0]['metadata']
    assert refresh.await_count == 3


async def test_group_namespace_rejects_exact_account_username_without_alphanumeric_alias_guess(phone_lab):
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data, validate_group_namespace
    lab = phone_lab
    add_account(lab, 'A-B')
    validate_group_namespace(lab.hass, lab.entry, normalize_group_data({'kind': 'ring', 'name': 'AB'}))
    with pytest.raises(ValueError, match='another destination'):
        validate_group_namespace(lab.hass, lab.entry, normalize_group_data({'kind': 'ring', 'name': 'a-b'}))


async def test_membership_actions_adapt_native_group_devices_and_reject_wrong_group_type(phone_lab):
    from homeassistant.core import ServiceCall
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data, sync_group_devices
    from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group, sync_paging_devices
    from custom_components.voip_stack.ha.services.group_membership_commands import async_set_phone_memberships_service

    lab = phone_lab
    _phone, phone_device = add_account(lab, 'Operator')
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, 'group_membership_version': 1})
    queue = normalize_group_data({'kind': 'queue', 'name': 'Support'})
    queue_row = ConfigSubentry(subentry_type='group', title='Support', unique_id='group:' + queue['group_id'], data=queue)
    paging = normalize_paging_group({"timeout": 120, 'name': 'Announcement'})
    page_row = ConfigSubentry(subentry_type='paging', title='Announcement', unique_id='paging:' + paging['paging_group_id'], data=paging)
    for row in (queue_row, page_row):
        lab.hass.config_entries.async_add_subentry(lab.entry, row)
    sync_group_devices(lab.hass, lab.entry)
    sync_paging_devices(lab.hass, lab.entry)
    devices = dr.async_get(lab.hass)
    queue_device = devices.async_get_device_by_identifier(('voip_stack', 'group:' + queue['group_id']), lab.entry.entry_id)
    page_device = devices.async_get_device_by_identifier(('voip_stack', 'paging:' + paging['paging_group_id']), lab.entry.entry_id)
    await async_set_phone_memberships_service(ServiceCall(lab.hass, 'voip_stack', 'set_phone_memberships', {
        'phone': phone_device.id, 'field': 'queues', 'value': [queue_device.id]}))
    await async_set_phone_memberships_service(ServiceCall(lab.hass, 'voip_stack', 'set_phone_memberships', {
        'phone': phone_device.id, 'field': 'paging_groups', 'value': [page_device.id]}))
    assert queue_row.data['members'] == page_row.data['members'] == ['Operator']
    before = dict(queue_row.data)
    with pytest.raises(ServiceValidationError):
        await async_set_phone_memberships_service(ServiceCall(lab.hass, 'voip_stack', 'set_phone_memberships', {
            'phone': phone_device.id, 'field': 'queues', 'value': [page_device.id]}))
    assert dict(queue_row.data) == before


async def test_registrar_activation_is_immediate_and_later_global_off_uses_same_live_owner(phone_lab, monkeypatch):
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.ha.composition import config_entry_runtime
    from custom_components.voip_stack.ha.sip import trunk_runtime
    from custom_components.voip_stack.ha.device import phone_services
    from custom_components.voip_stack.ha.configuration.phone_config import _add_phone_subentry, sip_account_phone_data

    lab = phone_lab
    key = 'sip_registrar_enabled'
    lab.hass.config_entries.async_update_entry(lab.entry, version=7, minor_version=4,
        data={**lab.entry.data, key: False, 'group_membership_version': 1}, options={key: False})
    lab.runtime.transport_config[key] = False
    lab.registrar.enabled = False
    _add_phone_subentry(lab.hass, lab.entry, title='Desk', data=sip_account_phone_data({
        'username': 'Desk', 'password': 'fixture-activation-password'}))
    assert lab.entry.data[key] is True and lab.entry.options[key] is True
    assert lab.runtime.transport_config[key] is True and lab.registrar.enabled is True
    reload_entry = AsyncMock()
    monkeypatch.setattr(lab.hass.config_entries, 'async_reload', reload_entry)
    monkeypatch.setattr(config_entry_runtime, 'async_refresh_directory', AsyncMock())
    monkeypatch.setattr(trunk_runtime, 'async_reconcile_trunks', AsyncMock())
    monkeypatch.setattr(phone_services, 'async_reconcile_phone_services', AsyncMock())
    lab.runtime.entry_runtime_signature = config_entry_runtime.entry_runtime_signature(lab.entry)
    lab.runtime.entry_phone_signature = config_entry_runtime.entry_phone_signature(lab.entry)
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, key: False}, options={key: False})
    await config_entry_runtime.async_config_entry_updated(lab.hass, lab.entry)
    assert lab.runtime.transport_config[key] is False and lab.registrar.enabled is False
    assert lab.entry.data[key] is False and lab.entry.options[key] is False
    reload_entry.assert_not_awaited()


@pytest.mark.parametrize("kind", ["paging", "queue", "ring", "conference"])
async def test_device_block_preserves_service_switch_and_membership(phone_lab, kind):
    from homeassistant.exceptions import ServiceValidationError
    from custom_components.voip_stack.ha.composition.queue.queue_manager import async_setup_queues
    from custom_components.voip_stack.ha.configuration.group_config import (
        group_roster_entries, normalize_group_data, sync_group_devices,
    )
    from custom_components.voip_stack.ha.configuration.group_devices import watch_group_devices
    from custom_components.voip_stack.ha.configuration.paging_config import (
        normalize_paging_group, paging_group_configs, paging_group_entries, resolve_paging_targets, sync_paging_devices,
    )
    from custom_components.voip_stack.switch import NativeServiceEnabledSwitch

    lab = phone_lab
    add_account(lab, "desk")
    entry = lab.entry
    lab.hass.config_entries.async_update_entry(entry, data={**entry.data, "group_membership_version": 1})
    base = {"name": "Reception", "extension": "711", "members": ["desk"], "kind": kind, "timeout": 30}
    paging = kind == "paging"
    data = normalize_paging_group(base) if paging else normalize_group_data(base)
    identity = data["paging_group_id" if paging else "group_id"]
    category = "paging" if paging else "group"
    key = f"{category}:{identity}"
    row = ConfigSubentry(subentry_type=category, title="Reception", unique_id=key, data=data)
    lab.hass.config_entries.async_add_subentry(entry, row)
    (sync_paging_devices if paging else sync_group_devices)(lab.hass, entry)
    devices = dr.async_get(lab.hass)
    device = devices.async_get_device_by_identifier(("voip_stack", key), entry.entry_id)
    switch = NativeServiceEnabledSwitch(entry, row.subentry_id)
    switch.hass = lab.hass
    manager = await async_setup_queues(lab.hass, entry)
    watch_group_devices(lab.hass, entry)

    def effective():
        if kind == "queue":
            return manager.get_state(identity)["policy"]["enabled"]
        if paging:
            return paging_group_entries(entry, hass=lab.hass)[0].enabled
        return next(r.enabled for r in group_roster_entries(lab.hass, entry) if r.name == "Reception")

    try:
        assert effective() and switch.is_on
        devices.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
        await lab.hass.async_block_till_done()
        assert switch.is_on and not effective()
        if paging:
            for ref in (device.id, "Reception", "711", identity):
                with pytest.raises(ServiceValidationError, match="disabled"):
                    resolve_paging_targets(lab.runtime, paging_group_configs(entry), [ref], hass=lab.hass)
        if kind == "queue":
            manager.configure(identity, {"enabled": True})
            assert not effective()
        devices.async_update_device(device.id, disabled_by=None)
        await lab.hass.async_block_till_done()
        assert effective()
        await switch.async_turn_off()
        devices.async_update_device(device.id, disabled_by=dr.DeviceEntryDisabler.USER)
        await lab.hass.async_block_till_done()
        devices.async_update_device(device.id, disabled_by=None)
        await lab.hass.async_block_till_done()
        assert not effective() and not switch.is_on
        assert row.data["members"] == ["desk"] and row.data["extension"] == "711"
    finally:
        await manager.close()
        lab.runtime.queues = None


@pytest.mark.parametrize("members,two_way,valid", [
    ([], False, True), (["First", "Second"], False, True),
    (["First"], True, True), ([], True, True),
    (["First", "Second"], True, True), (["First"], "false", False),
])
def test_two_way_paging_group_validation(members, two_way, valid):
    from custom_components.voip_stack.ha.configuration.paging_config import normalize_paging_group

    data = {"name": "Intercom", "timeout": 120, "members": members}
    assert normalize_paging_group(data)["two_way"] is False
    if valid:
        assert normalize_paging_group({**data, "two_way": two_way})["two_way"] is two_way
    else:
        with pytest.raises(ValueError):
            normalize_paging_group({**data, "two_way": two_way})


async def test_two_way_paging_form_persists_and_can_disable_mode(phone_lab):
    lab = phone_lab
    prepare_flows(lab)
    _, first = add_account(lab, "First")
    _, second = add_account(lab, "Second")
    flows = lab.hass.config_entries.subentries
    form = await flows.async_init((lab.entry.entry_id, "paging"), context={"source": "user"})
    assert form["data_schema"]({"name": "Intercom"})["two_way"] is False
    values = {"name": "Intercom", "members": [{"device": first.id}], "two_way": True}
    result = await flows.async_configure(form["flow_id"], form["data_schema"](values))
    assert result["type"] == "create_entry", result.get("errors")
    row = next(row for row in lab.entry.subentries.values() if row.subentry_type == "paging")
    assert row.data["two_way"] is True
    form = await flows.async_init((lab.entry.entry_id, "paging"),
        context={"source": "reconfigure", "subentry_id": row.subentry_id})
    defaults = form["data_schema"]({})
    assert defaults["two_way"] is True
    members = [{"device": first.id}, {"device": second.id}]
    result = await flows.async_configure(form["flow_id"], {**defaults, "members": members})
    assert result["type"] == "abort", result.get("errors")
    assert row.data["members"] == ["First", "Second"]
    assert row.data["two_way"] is True
    form = await flows.async_init((lab.entry.entry_id, "paging"),
        context={"source": "reconfigure", "subentry_id": row.subentry_id})
    result = await flows.async_configure(form["flow_id"], {**form["data_schema"]({}), "two_way": False})
    assert result["type"] == "abort", result.get("errors")
    assert row.data["two_way"] is False
    assert row.data["members"] == ["First", "Second"]


async def test_queue_presence_levels_and_prompts_survive_native_editor_and_service(phone_lab):
    from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
    from custom_components.voip_stack.ha.services.queue import async_configure_queue
    from custom_components.voip_stack.ha.services.services import async_register_services

    lab = phone_lab
    prepare_flows(lab)
    _, office = add_account(lab, "Office")
    _, backup = add_account(lab, "Backup")
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, "group_membership_version": 1})
    flows = lab.hass.config_entries.subentries
    flow = await flows.async_init((lab.entry.entry_id, "group"), context={"source": "user"})
    form = await flows.async_configure(flow["flow_id"], {"kind": "queue"})
    recording = {"media_content_type": "audio/wav", "media_content_id": "media-source://media_source/local/start.wav"}
    saved = await flows.async_configure(form["flow_id"], {
        "name": "Reception", "members": [{"device": office.id}, {"device": backup.id, "level": 2}],
        "settings": {"extension": "1002"},
        "capacity": {"join_when": "logged_in", "stay_when": "custom", "stay_exclude": ["dnd", "offline"],
                     "join_wait": 4},
        "ringing": {"no_agent_wait": 2, "escalate_after": 15, "skip_empty_levels": True},
        "fallbacks": {"fallback_join_empty": "After hours", "exit_key": "9", "fallback_key": "Callback"},
        "hold_audio": {"waiting_tone": True, "announcement_tts": "tts.test", "announcement_interval": 20,
                       "announcements": [{"event": "welcome", "media": recording},
                                         {"event": "position", "message": "Position {position}"}]},
    })
    assert saved["type"] == "create_entry", saved
    queue, = [row for row in lab.entry.subentries.values() if row.subentry_type == "group"]
    assert queue.data["members"] == ["Office", "Backup"]
    assert queue.data["policy"]["agent_levels"] == [{"phone": "Backup", "level": 2}]
    assert queue.data["policy"]["announcements"][0]["media"] == recording["media_content_id"]
    manager = QueueManager(lab.hass, lab.entry)
    lab.runtime.queues = manager
    manager.refresh()
    policy = manager.policy("Reception")
    assert policy.join_when == "logged_in" and policy.join_wait == 4
    assert policy.stay_when == "custom" and policy.stay_exclude == ("dnd", "offline")
    assert policy.skip_empty_levels and policy.escalate_after == 15
    assert policy.waiting_tone
    assert policy.exit_key == "9" and policy.fallback_key == "Callback"
    await async_register_services(lab.hass, {"configure_queue": async_configure_queue})
    await lab.hass.services.async_call("voip_stack", "configure_queue", {
        "queue": "Reception", "stay_when": "ready", "agent_levels": [{"phone": office.id, "level": 3}],
        "announcements": [{"event": "periodic", "media": recording}],
    }, blocking=True)
    manager.refresh()
    updated = manager.policy("Reception")
    assert updated.join_when == policy.join_when and updated.stay_when == "ready"
    assert updated.agent_levels[0].phone == "Office" and updated.agent_levels[0].level == 3
    assert updated.prompt("periodic").media == recording["media_content_id"]
    form = await flows.async_init((lab.entry.entry_id, "group"),
        context={"source": "reconfigure", "subentry_id": queue.subentry_id})
    defaults = form["data_schema"]({})
    assert defaults["members"] == [{"device": office.id, "level": 3}, {"device": backup.id}]
    assert defaults["announcements"][0]["media"]["media_content_id"] == recording["media_content_id"]
    assert defaults["stay_when"] == "ready" and defaults["join_wait"] == 4
    assert defaults["waiting_tone"] is True
    result = await flows.async_configure(form["flow_id"], defaults)
    assert result["type"] == "abort" and result["reason"] == "reconfigure_successful"
    manager.refresh()
    assert manager.policy("Reception") == updated
    await lab.hass.services.async_call("voip_stack", "configure_queue", {
        "queue": "Reception", "waiting_tone": False,
    }, blocking=True)
    manager.refresh()
    assert not manager.policy("Reception").waiting_tone
    assert manager.policy("Reception").announcements == updated.announcements
    await manager.close()


async def test_paging_flow_keeps_physical_identity_across_line_reassignment(phone_lab):
    from custom_components.voip_stack.ha.configuration.paging_config import (
        normalize_paging_group, paging_group_entries, paging_group_configs, resolve_paging_targets,
    )
    from custom_components.voip_stack.ha.device.physical_phone_provisioning import PhysicalPhoneProvisioner
    from .test_physical_phone_runtime_ha import add, phone

    lab = phone_lab
    prepare_flows(lab)
    add_account(lab, "First")
    add_account(lab, "Second")
    lab.hass.config_entries.async_update_entry(lab.entry, data={**lab.entry.data, "phone_provisioning": {"enabled": True}})
    desk = phone(lines=[{"slot": "1", "endpoint_id": "First"}])
    record = add(lab, desk)
    lab.runtime.physical_phones = PhysicalPhoneProvisioner(lab.hass, lab.entry)
    flows = lab.hass.config_entries.subentries
    form = await flows.async_init((lab.entry.entry_id, "paging"), context={"source": "user"})
    values = form["data_schema"]({"name": "Office", "physical_phones": [desk["phone_id"]]})
    result = await flows.async_configure(form["flow_id"], values)
    assert result["type"] == "create_entry", result.get("errors")
    group, = paging_group_configs(lab.entry).values()
    assert group["physical_phones"] == [desk["phone_id"]] and not group["members"]
    assert paging_group_entries(lab.entry)[0].enabled
    for changes in ({"members": ["First"]}, {"two_way": True}):
        with pytest.raises(ValueError):
            normalize_paging_group({**group, **changes})
    for name in ("First", "Second"):
        lab.hass.config_entries.async_update_subentry(lab.entry, record, data={
            **record.data, "lines": [{"slot": "1", "endpoint_id": name}]})
        target, = resolve_paging_targets(lab.runtime, paging_group_configs(lab.entry), ["Office"], hass=lab.hass)
        assert target.endpoint.endpoint_id == name
        assert target.physical_phones == (desk["phone_id"],)
    lab.runtime.physical_phones = None
