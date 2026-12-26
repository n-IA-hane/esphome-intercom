"""Native HA conditions arbitrate initial routes before any losing SIP offer."""

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.script import Script, async_validate_actions_config
from homeassistant.helpers.trigger import TriggerConfig

from custom_components.voip_stack.ha.services import service_handlers as voip_stack
from custom_components.voip_stack.ha.services import services
from custom_components.voip_stack.ha.automation.automation_context import current_execution
from custom_components.voip_stack.trigger import VoipCallTrigger

from .test_pbx_route_gate_ha import (
    assert_route_document_drained,
    browser_route_lab as browser_route_lab,
    call_from_browser,
)
from .test_trunk_calls_ha import trunks as trunks, lab as lab

pytestmark = pytest.mark.ha


async def attach(lab, options, actions, *, gate=None, trigger_name="voip_stack.route_requested"):
    script = Script(lab.hass, await async_validate_actions_config(lab.hass, cv.SCRIPT_SCHEMA(actions)),
                    "Ordered initial route", "automation", script_mode="parallel")
    run = SimpleNamespace(
        tasks=[], snapshots=[], executions=[],
        started=asyncio.Event(), completed=asyncio.Event(),
    )

    async def execute(payload, context):
        run.executions.append(current_execution.get())
        run.started.set()
        if gate is not None:
            await gate.wait()
        try:
            return await script.async_run({"trigger": payload}, context)
        finally:
            run.completed.set()

    def dispatch(payload, _description, context):
        run.snapshots.append(payload["call"])
        task = lab.hass.async_create_task(execute(payload, context))
        run.tasks.append(task)
        return task

    trigger = VoipCallTrigger(lab.hass, TriggerConfig(trigger_name, options=options))
    run.detach = await trigger.async_attach_runner(dispatch)
    return run


def select(trunk):
    return {"action": "voip_stack.select_inbound_destination",
            "data": {"destination": "External", "trunk_id": trunk}}


async def cleanup(lab, source, runs):
    active = lab.runtime.endpoints.require(source.endpoint_id).active_call_id
    if active:
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": source.device_id, "call_id": active},
            blocking=True, context=lab.route_context)
    for run in runs:
        run.detach()
        await asyncio.gather(*run.tasks)
    await assert_route_document_drained(lab)
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("exact_first", [False, True])
@pytest.mark.parametrize("condition", [False, True])
async def test_exact_conditional_rule_and_generic_fallback_ignore_task_order(browser_route_lab, exact_first, condition):
    lab, source = browser_route_lab
    gate = asyncio.Event()
    configs = [
        ({"destination": "bedroom0"}, [
            {"condition": "template", "value_template": "{{ true }}" if condition else "{{ false }}"},
            select("work")], gate),
        ({"destination": ".*", "destination_match": "pattern"}, [select("home")], None),
    ]
    if not exact_first:
        configs.reverse()
    runs = [await attach(lab, options, actions, gate=wait) for options, actions, wait in configs]
    exact, fallback = (runs if exact_first else runs[::-1])
    observer = await attach(lab, {"destination": "bedroom0", "caller": source.name}, [
        {"event": "route_observation", "event_data": {"observed": True}}])
    runs.append(observer)
    call = lab.hass.async_create_task(call_from_browser(lab, source, "bedroom0"))
    try:
        await asyncio.wait_for(fallback.completed.wait(), 2)
        await asyncio.wait_for(exact.started.wait(), 2)
        assert not call.done() and not any(peer.invites for peer in lab.phones)
        session, = lab.calls.sessions.values()
        assert session.callee == "bedroom0"
        assert session.policy.outbound_trunk_id == "home"
        gate.set()
        await asyncio.wait_for(call, 4)
        await asyncio.wait_for(observer.completed.wait(), 2)
        index = 1 if condition else 0
        assert len(lab.phones[index].invites) == 1 and not lab.phones[1 - index].invites
        assert session.policy.outbound_trunk_id == ("work" if condition else "home")
        assert all(len(run.snapshots) == 1 for run in runs)
    finally:
        gate.set()
        await asyncio.gather(call, return_exceptions=True)
        await cleanup(lab, source, runs)


@pytest.mark.parametrize("same_destination", [False, True])
async def test_equal_rules_reject_conflicting_choices_and_deduplicate_identical_choices(browser_route_lab, same_destination):
    lab, source = browser_route_lab
    runs = [await attach(lab, {"destination": "bedroom0"}, [select(line)])
            for line in ("home", "home" if same_destination else "work")]
    try:
        if same_destination:
            await call_from_browser(lab, source, "bedroom0")
            assert len(lab.phones[0].invites) == 1 and not lab.phones[1].invites
        else:
            with pytest.raises(ServiceValidationError):
                await call_from_browser(lab, source, "bedroom0")
            assert not any(peer.invites for peer in lab.phones)
        from homeassistant.helpers import issue_registry as ir
        issue = ir.async_get(lab.hass).async_get_issue("voip_stack", "ambiguous_call_routing")
        assert (issue is None) is same_destination
    finally:
        await cleanup(lab, source, runs)


async def test_explicit_priority_selects_route_and_slow_forward_cannot_retarget_it(browser_route_lab):
    lab, source = browser_route_lab
    await services.async_register_services(lab.hass, {
        "call": voip_stack._handle_sip_call_target_service,
        "hangup": voip_stack._handle_sip_hangup_service,
        "select_inbound_destination": voip_stack._handle_select_inbound_destination_service,
        "forward": voip_stack._handle_sip_forward_service,
    })
    late = asyncio.Event()
    runs = [
        await attach(lab, {"destination": "bedroom0"}, [{"action": "voip_stack.forward",
            "data": {"destination": "External", "trunk_id": "home"}}], gate=late),
        await attach(lab, {"destination": "bedroom0", "priority": 10}, [select("work")]),
    ]
    try:
        await call_from_browser(lab, source, "bedroom0")
        session, = lab.calls.sessions.values()
        assert len(lab.phones[1].invites) == 1 and not lab.phones[0].invites
        window = runs[0].executions[0].route_window
        assert window is not None and window.closed
        assert runs[1].executions[0].route_window is window
        pending = lab.calls.artifact_for(session.call_id, "pending_route")
        assert pending is None or pending.proposals is not window
        late.set()
        await asyncio.gather(*runs[0].tasks)
        assert len(lab.phones[1].invites) == 1 and not lab.phones[0].invites
        assert session.live and session.policy.outbound_trunk_id == "work"
    finally:
        late.set()
        await cleanup(lab, source, runs)


async def test_slow_observer_uses_existing_route_deadline_without_discarding_received_fallback(browser_route_lab):
    lab, source = browser_route_lab
    late = asyncio.Event()
    runs = [
        await attach(lab, {"destination": "bedroom0"}, [
            {"event": "route_observation", "event_data": {"observed": True}}], gate=late),
        await attach(lab, {}, [select("work")]),
    ]
    try:
        await asyncio.wait_for(call_from_browser(lab, source, "bedroom0"), 4)
        assert len(lab.phones[1].invites) == 1 and not lab.phones[0].invites
        assert not runs[0].completed.is_set()
        late.set()
        await asyncio.gather(*runs[0].tasks)
        assert runs[0].completed.is_set()
    finally:
        late.set()
        await cleanup(lab, source, runs)


async def test_repair_names_only_conflicting_core_automations(browser_route_lab, enable_custom_integrations):
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.setup import async_setup_component

    lab, source = browser_route_lab
    rules = [
        {"id": key, "alias": label,
         "triggers": [{"trigger": "voip_stack.route_requested",
                       "options": {"destination": "bedroom0", "priority": priority}}],
         "actions": [select(line)]}
        for key, label, priority, line in (
            ("door_day", "Door daytime", 1, "home"),
            ("door_evening", "Door evening", 1, "work"),
            ("door_fallback", "Fallback", 0, "work"),
        )
    ]
    assert await async_setup_component(lab.hass, "automation", {"automation": rules})
    await lab.hass.async_start()
    await lab.hass.async_block_till_done()
    with pytest.raises(ServiceValidationError):
        await call_from_browser(lab, source, "bedroom0")
    issue = ir.async_get(lab.hass).async_get_issue("voip_stack", "ambiguous_call_routing")
    assert issue is not None
    labels = issue.translation_placeholders["rules"]
    assert "Door daytime" in labels and "Door evening" in labels
    assert "Fallback" not in labels and "bedroom0" not in labels
    assert not any(peer.invites for peer in lab.phones)
    await cleanup(lab, source, [])
