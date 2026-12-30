"""Native group declarations own queue membership and policy for public actions."""

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ServiceValidationError

from .test_group_configuration_native_ha import add_account
from .test_group_configuration_native_ha import custom_integration_path as custom_integration_path
from .test_group_configuration_native_ha import phone_lab as phone_lab

pytestmark = pytest.mark.ha


async def test_public_membership_uses_explicit_native_queue_policy_before_runtime_reads_it(phone_lab):
    from custom_components.voip_stack.ha.composition.queue.queue_manager import async_setup_queues
    from custom_components.voip_stack.ha.configuration.group_config import group_records, group_subentries
    from custom_components.voip_stack.ha.services.group_membership_commands import async_set_phone_memberships_service
    from .group_flow_test_inputs import open_group_form, submit_group_form

    lab = phone_lab
    account, device = add_account(lab, "Operator")
    assert not group_records(lab.entry, "queue")
    assert lab.runtime.queues is None
    with pytest.raises(ServiceValidationError, match="existing"):
        await async_set_phone_memberships_service(ServiceCall(
            lab.hass, "voip_stack", "set_phone_memberships",
            {"phone": device.id, "field": "queues", "value": ["New support"]},
        ))
    assert not group_records(lab.entry) and "queues" not in account.data
    form = await open_group_form(lab, kind="queue")
    created = await submit_group_form(lab, form, {"name": "New support", "members": []})
    assert created["type"] == "create_entry"
    with pytest.raises(ServiceValidationError, match="existing"):
        await async_set_phone_memberships_service(ServiceCall(
            lab.hass, "voip_stack", "set_phone_memberships",
            {"phone": device.id, "field": "queues", "value": ["New support", "Missing queue"]},
        ))
    assert list(group_records(lab.entry, "queue").values())[0]["members"] == []

    await async_set_phone_memberships_service(ServiceCall(
        lab.hass, "voip_stack", "set_phone_memberships",
        {"phone": device.id, "field": "queues", "value": ["New support"]},
    ))

    # Inspect the actual stored subentry before constructing the runtime reader.
    (stored,) = group_subentries(lab.entry)
    identity = stored.data["group_id"]
    assert stored.data["name"] == "New support"
    assert stored.data["origin"] == "manual"
    assert stored.data["members"] == ["Operator"]
    durations = {key: stored.data["policy"][key]
                 for key in ("max_wait", "no_agent_wait", "retry_delay", "wrap_up")}
    assert durations == {"max_wait": 60, "no_agent_wait": 0, "retry_delay": 1, "wrap_up": 0}
    assert stored.data["policy"]["join_when"] == stored.data["policy"]["stay_when"] == "custom"
    assert set(stored.data["policy"]["join_exclude"]) == {"paused", "offline", "dnd"}
    assert "queues" not in account.data
    assert lab.runtime.queues is None

    manager = await async_setup_queues(lab.hass, lab.entry)
    try:
        queue = manager.resolve("New support")
        assert queue.queue_id == identity and queue.members == ("Operator",)
        assert {key: getattr(manager.policy(identity), key) for key in durations} == durations
        assert manager.agent_states[identity] == {"Operator": "available"}
        assert stored.data["policy"]["max_wait"] == 60

        await async_set_phone_memberships_service(ServiceCall(
            lab.hass, "voip_stack", "set_phone_memberships",
            {"phone": device.id, "field": "queues", "value": []},
        ))
        assert set(group_records(lab.entry, "queue")) == {identity}
        assert stored.data["members"] == []
        assert manager.resolve("New support").members == ()
        assert manager.agent_states[identity] == {}
        assert stored.data["policy"]["max_wait"] == 60
    finally:
        await manager.close()


async def test_account_unloaded_during_authorization_cannot_create_a_queue(phone_lab, monkeypatch):
    from custom_components.voip_stack.ha.configuration.group_records import group_records
    from custom_components.voip_stack.ha.services import service_endpoints
    from custom_components.voip_stack.ha.services.group_membership_commands import async_set_phone_memberships_service

    lab = phone_lab
    _, device = add_account(lab, "Operator")
    authorize = service_endpoints.async_require_phone_service_control

    async def unload_after_authorization(hass, call, *, endpoint):
        await authorize(hass, call, endpoint=endpoint)
        lab.entry.runtime_data = None

    monkeypatch.setattr(service_endpoints, "async_require_phone_service_control", unload_after_authorization)
    try:
        with pytest.raises(ServiceValidationError, match="configuration changed"):
            await async_set_phone_memberships_service(ServiceCall(
                lab.hass, "voip_stack", "set_phone_memberships",
                {"phone": device.id, "field": "queues", "value": ["New support"]},
            ))
        assert group_records(lab.entry) == {}
    finally:
        lab.entry.runtime_data = lab.runtime


@pytest.fixture
async def native_queue(phone_lab):
    from custom_components.voip_stack.ha.composition.queue.queue_manager import async_setup_queues
    from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
    from custom_components.voip_stack.ha.services.queue import async_configure_queue, async_get_queue_state
    from custom_components.voip_stack.ha.services.services import async_register_services

    lab = phone_lab
    for name in ("Alpha", "Bravo", "Charlie"):
        add_account(lab, name)
    data = normalize_group_data({"kind": "queue", "name": "Support", "members": ["Bravo", "Alpha"]})
    row = ConfigSubentry(subentry_type="group", title=data["name"], unique_id="group:" + data["group_id"], data=data)
    lab.hass.config_entries.async_add_subentry(lab.entry, row)
    manager = await async_setup_queues(lab.hass, lab.entry)
    try:
        await async_register_services(lab.hass, {"configure_queue": async_configure_queue,
                                                "get_queue_state": async_get_queue_state})
        yield lab, row, manager
    finally:
        await manager.close()


async def test_queue_state_uses_native_member_order_over_account_creation_order(native_queue):
    lab, row, manager = native_queue
    identity = row.data["group_id"]
    state = await lab.hass.services.async_call("voip_stack", "get_queue_state", {"queue": identity},
                                               blocking=True, return_response=True)

    assert [member["phone"] for member in state["members"]] == ["Bravo", "Alpha"]
    assert state["policy"]["agent_order"] == manager.resolve(identity).members == ("Bravo", "Alpha")


async def test_queue_edit_cannot_replace_missing_configured_durations_with_runtime_defaults(native_queue):
    lab, row, manager = native_queue
    data = dict(row.data)
    data.pop("policy", None)
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data=data)
    with pytest.raises(ServiceValidationError, match="Missing configured queue durations"):
        await lab.hass.services.async_call("voip_stack", "configure_queue",
            {"queue": data["group_id"], "retry_delay": 4}, blocking=True)
    assert dict(row.data) == data
    assert manager.policy(data["group_id"]).agent_order == tuple(data["members"])


async def test_queue_toggle_preserves_pending_native_edits_and_surviving_agent_intent(native_queue):
    from custom_components.voip_stack.switch import NativeServiceEnabledSwitch

    lab, row, manager = native_queue
    identity = row.data["group_id"]
    assert manager.endpoint_departed("Bravo", "previous-call", connected=True)
    last_ended = manager.last_ended["Bravo"]
    manager.set_agent_state(identity, "Bravo", "paused", reason="break")
    manager.set_agent_state(identity, "Alpha", "logged_out")
    edited = {**row.data, "members": ["Charlie", "Alpha", "Bravo"],
              "policy": {**row.data["policy"], "max_wait": 29, "strategy": "ordered"}}
    del edited["policy"]["fallback_disabled"]
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data=edited)
    assert "Charlie" not in manager.resolve(identity).members
    switch = NativeServiceEnabledSwitch(lab.entry, row.subentry_id)
    switch.hass = lab.hass
    await switch.async_turn_off()

    assert dict(row.data) == {**edited, "enabled": False}
    state = await lab.hass.services.async_call("voip_stack", "get_queue_state", {"queue": identity},
                                               blocking=True, return_response=True)
    assert state["policy"]["enabled"] is False
    assert state["policy"]["max_wait"] == 29 and state["policy"]["strategy"] == "ordered"
    assert [(member["phone"], member["state"], member["pause_reason"]) for member in state["members"]] == [
        ("Charlie", "available", ""), ("Alpha", "logged_out", ""), ("Bravo", "paused", "break")]
    assert state["members"][2]["last_ended"] == last_ended


async def test_configure_queue_priority_preserves_pending_native_policy_and_appends_members_in_order(native_queue):
    lab, row, manager = native_queue
    identity = row.data["group_id"]
    edited = {**row.data, "members": ["Charlie", "Bravo", "Alpha"], "enabled": False,
              "policy": {**row.data["policy"], "retry_delay": 4}}
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data=edited)
    assert manager.policy(identity).enabled is True
    await lab.hass.services.async_call("voip_stack", "configure_queue",
        {"queue": identity, "agent_order": ["Alpha"], "wrap_up": 7}, blocking=True)

    expected_order = ["Alpha", "Charlie", "Bravo"]
    saved = {**edited, "members": expected_order, "policy": {**edited["policy"], "wrap_up": 7}}
    assert dict(row.data) == saved
    assert manager.resolve(identity).members == manager.policy(identity).agent_order == tuple(expected_order)
    assert manager.policy(identity).enabled is False and manager.policy(identity).retry_delay == 4
    reduced = {**saved, "members": ["Alpha", "Charlie"]}
    lab.hass.config_entries.async_update_subentry(lab.entry, row, data=reduced)
    assert "Bravo" in manager.resolve(identity).members
    with pytest.raises(ServiceValidationError, match="only configured queue members"):
        await lab.hass.services.async_call("voip_stack", "configure_queue",
            {"queue": identity, "agent_order": ["Bravo"], "enabled": True}, blocking=True)
    assert dict(row.data) == reduced
