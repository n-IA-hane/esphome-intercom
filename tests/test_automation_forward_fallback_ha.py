"""One fallback per Automation contact, respecting the controlling script's lifetime."""

import asyncio

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.automation.automation_call import async_wait_unanswered
from custom_components.voip_stack.ha.services.service_handlers import _handle_sip_forward_service
from custom_components.voip_stack.ha.services.services import async_register_services
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .native_document_test_inputs import until
from .test_automation_originate_ha import assert_call_resources_released
from .test_native_route_precedence_ha import attach
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


def _forward(target, **options):
    return {"action": "voip_stack.forward", "data": {"destination": target, **options}}


async def _dial_contact(runtime, caller):
    state = await caller.invite(target="999", remote_host="127.0.0.1",
        remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=4)
    return await caller.wait_for_final(timeout=4) if state == "ringing" else state


@pytest.mark.parametrize(("case", "actions", "final", "offers"), [
    ("unknown", [_forward("Missing")], "in_call", (1, 0)),
    ("offline", [_forward("bedroom1", on_failure="resume")], "in_call", (1, 0)),
    ("dnd", [_forward("bedroom1")], "in_call", (1, 0)),
    ("late_busy", [_forward("bedroom1")], "in_call", (1, 1)),
    ("twice", [_forward("Missing"), _forward("Missing again")], "in_call", (1, 0)),
    ("retry", [_forward("Missing"), _forward("bedroom1")], "in_call", (0, 1)),
    ("retry_terminate", [_forward("Missing"), _forward("Missing again", on_failure="terminate")],
     "sip_480", (0, 0)),
    ("terminate", [_forward("Missing", on_failure="terminate")], "sip_480", (0, 0)),
    ("busy", [_forward("Missing", on_failure="busy")], "busy", (0, 0)),
    ("observe", [{"event": "contact_observed"}], "in_call", (1, 0)),
    ("handled", [_forward("Missing"), {"action": "voip_stack.wait_unanswered",
                                       "data": {"duration": 1}}], "sip_480", (0, 0)),
    ("cancel", [_forward("Missing"), {"event": "resumed_contact"}, {"delay": 60}], "in_call", (1, 0)),
    ("error", [_forward("Missing"), {"action": "voip_stack.forward",
                                      "data": {"use_collected_digits": True}}], "in_call", (1, 0)),
])
async def test_last_forward_controls_contact_fallback(queue_lab, case, actions, final, offers):
    runtime = queue_lab
    if case == "handled":
        await async_register_services(runtime.hass, {
            "wait_unanswered": async_wait_unanswered, "forward": _handle_sip_forward_service})
    timeout = 30 if case in {"error", "cancel", "handled"} else 1
    runtime.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": timeout, "fallback_destination": "bedroom0"}))
    runtime.runtime.directory.replace(runtime.roster)
    if case == "offline":
        runtime.runtime.endpoints.update("bedroom1", availability="offline")
    elif case == "dnd":
        runtime.runtime.endpoints.update("bedroom1", dnd=True)
    elif case == "late_busy":
        runtime.phones[1].final_status = 486
    elif case == "retry":
        runtime.phones[1].auto_answer = False
    run = await attach(runtime, {"destination": "On call"}, actions, trigger_name="voip_stack.call_received")
    caller, _audio = await runtime.caller()
    resumed = asyncio.Event()

    async def after_forward(_event):
        resumed.set()

    remove = runtime.hass.bus.async_listen("resumed_contact", after_forward)

    dialing = asyncio.create_task(_dial_contact(runtime, caller))
    try:
        await asyncio.wait_for(run.started.wait(), 2)
        if case == "cancel":
            await asyncio.wait_for(resumed.wait(), 2)
            run.tasks[0].cancel()
        await asyncio.wait_for(run.completed.wait(), 3)
        if case == "retry":
            await asyncio.wait_for(runtime.phones[1].invited.wait(), 2)
            app = runtime.calls.resource_for(caller.dialog_ids.call_id, "automation")
            assert not app.policy.call.current and app.deadline is None
            assert not runtime.phones[0].invites
            runtime.phones[1].answer()
        if case in {"unknown", "offline", "dnd", "twice", "observe"}:
            await until(lambda: dialing.done() or runtime.phones[0].invited.is_set() or
                (app := runtime.calls.resource_for(caller.dialog_ids.call_id, "automation")) is not None
                and app.deadline is not None and not app.deadline.closed)
            assert not dialing.done() and not runtime.phones[0].invites
            session = runtime.calls.get_session(caller.dialog_ids.call_id)
            assert len([r for r in session.resources if r.name.startswith("deadline:automation:")]) == 1
        assert await dialing == final
        assert tuple(len(phone.invites) for phone in runtime.phones) == offers
        assert len(run.snapshots) == 1
        if case == "cancel":
            assert run.tasks[0].cancelled()
        elif case == "error":
            assert isinstance(run.tasks[0].exception(), ServiceValidationError)
        if final == "in_call":
            session = runtime.calls.get_session(caller.dialog_ids.call_id)
            assert session.live and session.control.application is None
            assert runtime.calls.resource_for(session.call_id, "automation") is None
            await caller.terminate()
        await until(lambda: not runtime.calls.sessions)
        assert_call_resources_released(runtime)
    finally:
        remove()
        run.detach()
        for task in (*run.tasks, dialing):
            if not task.done():
                task.cancel()
        await asyncio.gather(*run.tasks, dialing, return_exceptions=True)
        await caller.close()


@pytest.mark.parametrize("outcome", ["busy", "declined", "no_answer", "observer", "retry", "collision"])
async def test_resume_after_a_real_offer_respects_the_forwarding_execution(queue_lab, outcome):
    runtime = queue_lab
    runtime.roster.append(RosterEntry("On call", extension="999", metadata={
        "virtual_endpoint": "automation", "automation_timeout": 12, "fallback_destination": "bedroom0"}))
    runtime.runtime.directory.replace(runtime.roster)
    fallback, phone = runtime.phones
    phone.auto_answer = False
    retry = outcome in {"retry", "collision"}
    runtime.hass.states.async_set("input_boolean.try_again", "off")
    actions = [_forward("bedroom1", on_failure="resume", ringing_timeout=1 if outcome == "no_answer" else 5)]
    if retry:
        actions.extend([{"wait_template": "{{ is_state('input_boolean.try_again', 'on') }}"}, _forward("bedroom1")])

    async def handler(steps, gate=None):
        return await attach(runtime, {"destination": "On call"}, steps, gate=gate, trigger_name="voip_stack.call_received")

    run = await handler(actions)
    gate = asyncio.Event()
    runs = [run]
    if outcome in {"observer", "collision"}:
        steps = [_forward("bedroom0")] if outcome == "collision" else [{"event": "contact_observed"}]
        other = await handler(steps, gate)
        runs.append(other)
    caller, _audio = await runtime.caller()
    dialing = asyncio.create_task(_dial_contact(runtime, caller))
    try:
        await asyncio.wait_for(phone.invited.wait(), 2)
        app = runtime.calls.resource_for(caller.dialog_ids.call_id, "automation")
        if not retry:
            await until(lambda: not run.executions[0].active)
        assert not fallback.invites and not dialing.done()
        if outcome != "no_answer":
            phone.respond(phone.last_request, phone.remote, 603 if outcome == "declined" else 486)
        if retry:
            await until(lambda: app.policy.call.current and app.policy._resume_route.done())
            if outcome == "collision":
                gate.set()
                await until(lambda: other.executions and not other.executions[0].active)
                assert isinstance(other.tasks[0].exception(), ServiceValidationError)
            assert run.executions[0].active and not fallback.invites and app.deadline is None
            phone.auto_answer = True
            runtime.hass.states.async_set("input_boolean.try_again", "on")

        # A finished controller must beat the 12-second inactivity timeout.
        assert await asyncio.wait_for(dialing, 3) == "in_call"
        assert (len(fallback.invites), len(phone.invites)) == ((0, 2) if retry else (1, 1))
        if outcome == "observer":
            assert not other.completed.is_set()
            gate.set()
            await asyncio.wait_for(other.completed.wait(), 2)
        await caller.terminate()
        await until(lambda: not runtime.calls.sessions)
        assert_call_resources_released(runtime)
    finally:
        gate.set()
        runtime.hass.states.async_set("input_boolean.try_again", "on")
        for item in runs:
            item.detach()
        if not dialing.done():
            dialing.cancel()
        await asyncio.gather(dialing, *(task for item in runs for task in item.tasks), return_exceptions=True)
        await caller.close()
