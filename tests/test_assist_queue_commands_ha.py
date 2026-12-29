"""Assist controls only the speaking account's existing queue membership."""

import asyncio
from copy import deepcopy
from dataclasses import replace

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import Context, callback
from homeassistant.helpers import entity_registry as er

from custom_components.voip_stack.ha.assist.queue_commands import self_queue
from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
from custom_components.voip_stack.ha.configuration.const import QUEUE_EVENT
from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
from .test_automation_originate_ha import assert_call_resources_released
from .test_conference_media_transition_ha import duplex
from .test_group_devices_ha import add_phone
from .test_managed_phones_ha import (
    account_service_device, custom_integration_path as custom_integration_path, managed as managed,
    phone_lab as phone_lab, phone_record,
)
from .test_queue_call_ha import (
    dial_queue, lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge,
)

pytestmark = pytest.mark.ha


@pytest.fixture
async def team(managed):
    runtime = managed
    await runtime.controller.async_sync()
    runtime.identity = phone_record(runtime).endpoint_id
    runtime.account = account_service_device(runtime).id
    add_phone(runtime, "other")
    for name, extension, members in (
        ("Contabilità", "0041", [runtime.identity, "other"]),
        ("Support", "42", [runtime.identity]),
        ("Private", "43", ["other"]),
    ):
        data = normalize_group_data({"kind": "queue", "name": name, "extension": extension, "members": members})
        runtime.hass.config_entries.async_add_subentry(runtime.entry, ConfigSubentry(
            subentry_type="group", title=name, unique_id="group:" + data["group_id"], data=data))
    entities = er.async_get(runtime.hass)
    shared = entities.async_get_or_create("event", "voip_stack", "voip_stack_call_event",
        config_entry=runtime.entry)
    account = entities.async_get_or_create("sensor", "voip_stack", "queue_member",
        config_entry=runtime.entry, device_id=runtime.account)
    for entity in (shared, account):
        runtime.hass.states.async_set(entity.entity_id, "idle")
    manager = runtime.runtime.queues = runtime.manager = QueueManager(runtime.hass, runtime.entry)
    manager.refresh()
    runtime.queue = manager.resolve("0041")
    assert runtime.identity in runtime.queue.members
    try:
        yield runtime
    finally:
        await manager.close()


async def test_managed_esp_uses_its_own_account_and_emits_only_real_changes(team, hass_admin_user):
    context = Context(user_id=hass_admin_user.id)
    changes = []

    @callback
    def observe(event):
        if event.data["event_type"] == "agent_state_changed":
            changes.append((event.data["queue_id"], event.data["endpoint_id"],
                            event.data["previous_state"], event.data["state"]))

    remove = team.hass.bus.async_listen(QUEUE_EVENT, observe)
    try:
        for operation, name, state in (
            ("status", "Contabilità", "available"),
            ("logout", "contabilita", "logged_out"),
            ("logout", "0 0 4 1", "logged_out"),
            ("pause", "CONTABILITÀ", "paused"),
            ("resume", "٠٠٤١", "available"),
            ("pause", "Contabilità", "paused"),
            ("status", "Contabilita", "paused"),
            ("login", "Contabilità", "available"),
        ):
            before = len(changes)
            previous = team.manager.agent_states[team.queue.queue_id][team.identity]
            assert await self_queue(team.hass, context, team.account, name, operation) == {
                "queue": "Contabilità", "state": state}
            assert changes[before:] == ([(team.queue.queue_id, team.identity, previous, state)]
                                        if previous != state else [])
            assert team.manager.agent_states[team.queue.queue_id] == {team.identity: state, "other": "available"}
            assert team.manager.agent_states[team.manager.resolve("Support").queue_id] == {team.identity: "available"}
    finally:
        remove()


async def test_repeated_pause_preserves_the_previous_reason(team):
    team.manager.set_agent_state(team.queue.queue_id, team.identity, "paused", reason="lunch")
    assert await self_queue(team.hass, Context(), team.account, "0041", "pause") == {
        "queue": "Contabilità", "state": "paused"}
    assert team.manager.agent_stats[team.queue.queue_id][team.identity]["pause_reason"] == "lunch"


async def test_queue_read_and_control_are_independent_and_private(team, hass_read_only_user):
    context = Context(user_id=hass_read_only_user.id)
    assert await self_queue(team.hass, context, team.account, "0041", "status") == {
        "queue": "Contabilità", "state": "available"}
    assert await self_queue(team.hass, context, team.account, "0041", "pause") == {"error": "queue_failed"}
    assert await self_queue(team.hass, Context(user_id="missing"), team.account, "0041", "status") == {
        "error": "queue_failed"}
    assert team.manager.agent_states[team.queue.queue_id][team.identity] == "available"


async def test_device_reassignment_during_authorization_cannot_change_another_agent(
    team, hass_admin_user, monkeypatch,
):
    resolve = team.hass.auth.async_get_user
    before = deepcopy(team.manager.agent_states)

    async def reassign(user_id):
        user = await resolve(user_id)
        directory = team.runtime.endpoints
        if directory.by_device_id(team.account).endpoint_id == team.identity:
            directory.update(team.identity, account_device_id="")
            directory.update("other", account_device_id=team.account)
        return user

    monkeypatch.setattr(team.hass.auth, "async_get_user", reassign)
    assert await self_queue(team.hass, Context(user_id=hass_admin_user.id), team.account, "0041", "pause") == {
        "error": "queue_failed"}
    assert team.runtime.endpoints.by_device_id(team.account).endpoint_id == "other"
    assert team.manager.agent_states == before


async def test_spoken_values_cannot_select_another_phone_or_an_ambiguous_queue(team):
    before = deepcopy(team.manager.agent_states)
    for value in ("", "unknown", "41", "٤١", "43", "Private", team.queue.queue_id, "queue:0041", "other"):
        assert await self_queue(team.hass, Context(), team.account, value, "logout") == {"error": "queue_not_found"}
    for selector in ("", "other", team.identity, team.device.id):
        assert await self_queue(team.hass, Context(), selector, "0041", "logout") == {"error": "queue_failed"}
    assert await self_queue(team.hass, Context(), team.account, "0041", "remove") == {"error": "queue_failed"}
    support = team.manager.resolve("Support")
    team.manager.definitions[support.queue_id] = replace(support, name="Contabilita")
    assert await self_queue(team.hass, Context(), team.account, "contabilita", "logout") == {
        "error": "queue_ambiguous"}
    assert team.manager.agent_states == before


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_queue_tool_explains_the_same_error_for_unassigned_and_unknown_queues(queue_lab):
    from homeassistant.helpers.llm import LLM_API_ASSIST, ToolInput
    from custom_components.voip_stack.ha.assist.assist_intents import VoipQueueIntentHandler
    from custom_components.voip_stack.llm import async_get_tools
    from .test_assist_call_tools_ha import account_context

    lab = queue_lab
    _, _, context = account_context(lab)
    lab.runtime.endpoints.update("bedroom1", name="Avery")
    api = async_get_tools(lab.hass, context, LLM_API_ASSIST)
    tool = next(t for t in api.tools if t.name == "voip_stack__VoipQueue")
    before = deepcopy(lab.manager.agent_states)
    for member in ({}, {"member": "other"}):
        for action in ("status", "logout", "pause", "resume", "login"):
            command = ToolInput(tool.name, {"queue": "Reception", "operation": action, **member})
            result = await tool.async_call(lab.hass, command, context)
            assert result.data == {"error": "queue_self_only"}
            assert lab.manager.agent_states == before
    own = ToolInput(tool.name, tool.parameters({"queue": "Reception", "operation": "logout", "member": "self"}))
    assert (await tool.async_call(lab.hass, own, context)).data == {"queue": "Reception", "state": "logged_out"}
    assert lab.manager.agent_states[lab.identity]["bedroom1"] == "available"

    queue = replace(lab.manager.definitions[lab.identity], members=("bedroom1",))
    lab.manager.definitions[lab.identity] = queue
    lab.manager.agent_states[lab.identity] = {"bedroom1": "available"}
    for target in ("Avery", queue.name, "Unknown"):
        command = ToolInput(tool.name, {"queue": target, "operation": "logout", "member": "self"})
        result = await tool.async_call(lab.hass, command, context)
        assert result.data == {"error": "queue_not_found"}
    assert lab.manager.agent_states[lab.identity] == {"bedroom1": "available"}
    assert tool.description == VoipQueueIntentHandler().description
    assert result.data["error"] in tool.description


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize(("operation", "state"), [
    ("logout", "logged_out"), ("pause", "paused"), ("resume", "available"),
])
async def test_active_queue_call_keeps_the_explicit_state_when_the_phone_returns_idle(queue_lab, operation, state):
    runtime = queue_lab
    manager = runtime.manager
    manager.policies[runtime.identity] = replace(manager.policy(runtime.identity), wrap_up=0)
    manager.set_agent_state(runtime.identity, "bedroom1", "logged_out")
    device_id = runtime.runtime.endpoints.require("bedroom0").ha_device_id
    assert device_id
    caller, audio = await dial_queue(runtime)
    session = await wait_for_bridge(runtime, caller.dialog_ids.call_id)
    try:
        assert "bedroom0" in manager.conversations
        if operation == "resume":
            assert await self_queue(runtime.hass, Context(), device_id, "401", "pause") == {
                "queue": "Reception", "state": "paused"}
        expected = {"queue": "Reception", "state": state}
        assert await self_queue(runtime.hass, Context(), device_id, "Reception", operation) == expected
        assert await self_queue(runtime.hass, Context(), device_id, "401", "status") == expected
        assert not manager.eligible(runtime.identity)
        assert session.live and manager.conversations["bedroom0"].call_id == session.call_id
        await duplex(runtime, caller, audio, runtime.phones[0], phase=0)
    finally:
        await caller.terminate()
        await asyncio.wait_for(session.terminated.wait(), 3)
    assert_call_resources_released(runtime)
    assert not manager.conversations
    assert await self_queue(runtime.hass, Context(), device_id, "401", "status") == expected
    assert manager.agent_states[runtime.identity] == {"bedroom0": state, "bedroom1": "logged_out"}
    assert manager.eligible(runtime.identity) == (("bedroom0",) if state == "available" else ())
