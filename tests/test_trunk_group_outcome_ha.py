"""An initial trunk group failure must finish its caller without restoring HA."""

import asyncio

import pytest
from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import callback
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.ha.services import service_handlers as voip_stack
from custom_components.voip_stack.ha.services import services
from custom_components.voip_stack.ha.configuration.const import SIP_INCOMING_CALL_EVENT
from custom_components.voip_stack.ha.configuration.group_config import group_roster_entries, normalize_group_data
from custom_components.voip_stack.ha.configuration.store import config_entry
from custom_components.voip_stack.trigger import VoipCallTrigger

from .test_automation_originate_ha import lab as lab
from .test_trunk_route_outcomes_ha import (
    incoming,
    initial_ha_account,
    invite,
    route_outcome_runtime as route_outcome_runtime,
)

pytestmark = pytest.mark.ha


async def test_initial_dtmf_automation_group_rejection_finishes_caller(lab):
    initial = await initial_ha_account(lab)
    entry = config_entry(lab.hass)
    data = normalize_group_data({"kind": "ring", "name": "Incoming team",
        "members": ["bedroom0", "bedroom1"], "fallback": ""})
    lab.hass.config_entries.async_add_subentry(entry, ConfigSubentry(
        subentry_type="group", title=data["name"], unique_id="group:" + data["group_id"], data=data,
    ))
    lab.roster.extend(group_roster_entries(lab.hass, entry))
    lab.runtime.directory.replace(lab.roster)
    for phone in lab.phones:
        phone.final_status = 486
    await services.async_register_services(lab.hass, {
        "select_inbound_destination": voip_stack._handle_select_inbound_destination_service,
    })
    tasks = []

    def select(_payload, _description, context):
        task = lab.hass.async_create_task(lab.hass.services.async_call(
            "voip_stack", "select_inbound_destination", {"destination": "Incoming team"},
            blocking=True, context=context,
        ))
        tasks.append(task)
        return task

    trigger = VoipCallTrigger(lab.hass, TriggerConfig("voip_stack.route_requested",
        options={"trunk": "outcomes"}))
    detach = await trigger.async_attach_runner(select)
    received = []

    @callback
    def observe(event):
        received.append(event.data)

    unsubscribe = lab.hass.bus.async_listen(SIP_INCOMING_CALL_EVENT, observe)
    try:
        async with incoming(lab, "UDP", dtmf=True) as (caller, _):
            result = await invite(lab, caller)
            if result == "ringing":
                await caller.wait_for_final(timeout=2)
            await asyncio.gather(*tasks)
            assert [len(phone.invites) for phone in lab.phones] == [1, 1]
            assert caller.last_sip_status_code == 486, (
                caller.last_sip_status_code, caller.last_sip_reason,
                [(session.owner, session.state) for session in lab.calls.sessions.values()],
            )
            assert not initial.active_call_id
            assert lab.runtime.browser_phone_states.get(initial.endpoint_id, {}).get("state") != "ringing"
    finally:
        unsubscribe()
        detach()
        await asyncio.gather(*tasks, return_exceptions=True)
    assert sorted(data["dest_account_username"] for data in received
                  if data["event_type"] == "account_offered") == ["bedroom0", "bedroom1"]
    # A new leg can advance both counters without changing the group's view.
    states = [{key: value for key, value in data.items() if key not in {"sequence", "revision"}}
              for data in received if data["event_type"] == "state_changed"]
    assert {data["state"] for data in states} == {"connecting", "ringing"}
    assert all(state not in states[:index] for index, state in enumerate(states))
