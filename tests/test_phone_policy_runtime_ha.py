"""No-answer defaults share session timers and yield to accepted call changes."""

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.ha.presentation import call_occurrence


from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from types import SimpleNamespace

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy
from custom_components.voip_stack.ha.automation.phone_policy_runtime import apply_phone_policy_state
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime, registration_data


pytestmark = pytest.mark.ha
TIMER = "deadline:phone_policy"
DECISION = "deadline:phone_policy_decision"


@pytest.fixture
async def ringing(hass):
    from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
    from custom_components.voip_stack.ha.configuration.config import entry_transport_config
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({}))
    entry.add_to_hass(hass)
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint(
        endpoint_id="kitchen", name="Kitchen", kind="browser",
        policy=PhonePolicy.from_data({"ringing_timeout": 1, "no_answer": {"kind": "hangup"}}),
    ))
    calls = CallRegistry(allow_dark_sessions=True)
    from custom_components.voip_stack.ha.presentation.call_snapshot import capture_call_view
    # Match the composed HA view before the first call snapshot. This fixture
    # invokes policy publication explicitly instead of installing its listener.
    calls.capture_view_facts = capture_call_view
    calls.activate()
    entry.runtime_data = VoipStackRuntime(
        transport_config=entry_transport_config(entry), assist_config={}, trunk_config={}, endpoints=endpoints,
        phones=None, sip=calls,
    )
    ended = asyncio.Event()
    calls.bind_termination_observer(lambda *_args: ended.set())
    session = calls.upsert("call-one", state="ringing", owner="router", callee="Kitchen")
    call_occurrence.event_fields(calls, session.call_id, "ringing")
    payload = {"call_id": session.call_id, "generation": session.generation,
               "state": "ringing", "callee": "Kitchen", "scope": "sip"}
    yield SimpleNamespace(calls=calls, session=session, endpoints=endpoints, payload=payload, ended=ended)
    for current in tuple(calls.sessions.values()):
        if current.live:
            await calls.request_termination(current.call_id, legacy_intent_from(TerminationIntent, "test_done"))


async def test_replaying_a_phone_projection_cannot_arm_a_routing_deadline(hass, ringing):
    from custom_components.voip_stack.ha.presentation.call_events import fire_call_event

    fire_call_event(hass, ringing.payload, scope="session")
    assert ringing.calls.resource_for(ringing.session.call_id, TIMER) is None
    apply_phone_policy_state(hass, ringing.session.token)
    assert ringing.calls.resource_for(ringing.session.call_id, TIMER) is not None


async def test_real_timer_ends_only_its_own_call(hass, ringing):
    other = ringing.calls.upsert("other", state="ringing", owner="router", callee="Other")
    apply_phone_policy_state(hass, ringing.session.token)
    await asyncio.wait_for(ringing.ended.wait(), 2)
    assert ringing.session.termination_intent.reason == "no_answer"
    assert other.live
    assert not ringing.session.resources


@pytest.mark.parametrize("notify_automation", [False, True])
async def test_phone_and_automation_decision_deadlines_share_registry_clock(
    hass, ringing, notify_automation,
):
    from custom_components.voip_stack.ha.automation.inbound import SIP_ROUTE_DECISION_TIMEOUT
    from tests.support.virtual_clock import VirtualClock

    clock = VirtualClock()
    ringing.calls.clock = clock
    if notify_automation:
        registration_data(hass).unanswered_trigger_filters["notification"] = {"destination": "Kitchen"}
    apply_phone_policy_state(hass, ringing.session.token)
    assert len(clock.pending) == 1
    clock.advance(.5)
    assert ringing.session.live and not ringing.ended.is_set()
    clock.advance(.5)
    if notify_automation:
        decision = ringing.calls.resource_for("call-one", DECISION)
        assert decision is not None and not decision.closed
        assert len(clock.pending) == 1
        clock.advance(SIP_ROUTE_DECISION_TIMEOUT / 2)
        assert ringing.session.live and not ringing.ended.is_set()
        clock.advance(SIP_ROUTE_DECISION_TIMEOUT / 2)
    await asyncio.wait_for(ringing.ended.wait(), 2)
    assert ringing.session.termination_intent.reason == "no_answer"
    assert not clock.pending and not ringing.session.resources


async def test_unset_policy_owns_no_timer_and_later_edit_does_not_change_active_call(hass, ringing):
    configured = ringing.endpoints.require("kitchen").policy
    ringing.endpoints.update("kitchen", policy=PhonePolicy())
    apply_phone_policy_state(hass, ringing.session.token)
    assert not ringing.session.resources
    ringing.endpoints.update("kitchen", policy=configured)
    apply_phone_policy_state(hass, ringing.session.token)
    assert not ringing.session.resources


async def test_repeated_ringing_does_not_restart_deadline(hass, ringing):
    apply_phone_policy_state(hass, ringing.session.token)
    first = ringing.calls.resource_for("call-one", TIMER)
    assert first is not None
    apply_phone_policy_state(hass, ringing.session.token)
    assert ringing.calls.resource_for("call-one", TIMER) is first


async def test_answer_cancels_deadline_and_late_callback_cannot_hang_up(hass, ringing):
    apply_phone_policy_state(hass, ringing.session.token)
    first = ringing.calls.resource_for("call-one", TIMER)
    assert first is not None
    ringing.calls.upsert("call-one", owner="bridge", state="in_call")
    apply_phone_policy_state(hass, ringing.session.token)
    assert first.closed
    first._expired()
    assert not ringing.session.resources
    assert ringing.session.live


async def test_notification_only_automation_does_not_take_call_control(hass, ringing):
    registration_data(hass).unanswered_trigger_filters["notification"] = {"destination": "Kitchen"}
    apply_phone_policy_state(hass, ringing.session.token)
    ringing.calls.resource_for("call-one", TIMER)._expired()
    decision = ringing.calls.resource_for("call-one", DECISION)
    assert decision is not None
    assert ringing.session.live
    decision._expired()
    await asyncio.wait_for(ringing.ended.wait(), 2)
    assert ringing.session.termination_intent.reason == "no_answer"


async def test_accepted_automation_handoff_supersedes_fallback(hass, ringing):
    registration_data(hass).unanswered_trigger_filters["handler"] = {"destination": "Kitchen"}
    apply_phone_policy_state(hass, ringing.session.token)
    ringing.calls.resource_for("call-one", TIMER)._expired()
    decision = ringing.calls.resource_for("call-one", DECISION)
    ringing.calls.upsert("call-one", owner="automation", state="ringing")
    decision._expired()
    assert ringing.session.live
    assert not ringing.session.resources


async def test_group_does_not_arm_a_members_personal_fallback(hass, ringing):
    ringing.session.route_kind = "ring_group"
    apply_phone_policy_state(hass, ringing.session.token)
    assert not ringing.session.resources


async def test_old_generation_does_not_arm_current_call(hass, ringing):
    from dataclasses import replace
    apply_phone_policy_state(hass, replace(ringing.session.token, generation=ringing.session.generation + 1))
    assert not ringing.session.resources


@pytest.mark.parametrize("existing_deadline", [None, "ringing", "decision"])
async def test_admitted_dial_owns_answer_window_without_a_second_policy_deadline(
    hass, ringing, existing_deadline,
):
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt

    previous = None
    if existing_deadline is not None:
        registration_data(hass).unanswered_trigger_filters["handler"] = {"destination": "Kitchen"}
        apply_phone_policy_state(hass, ringing.session.token)
        previous = ringing.calls.resource_for("call-one", TIMER)
        if existing_deadline == "decision":
            previous._expired()
            previous = ringing.calls.resource_for("call-one", DECISION)
        assert previous is not None and not previous.closed

    dial = DialAttempt(ringing.session, offers=DocumentOffers(current=lambda _: True))
    assert dial.accepting and not ringing.session.policy.application_ringing_owned
    apply_phone_policy_state(hass, ringing.session.token)
    apply_phone_policy_state(hass, ringing.session.token)
    assert ringing.calls.resource_for("call-one", TIMER) is None
    assert ringing.calls.resource_for("call-one", DECISION) is None
    assert ringing.session.policy.ringing_target is None
    assert dial.accepting
    if previous is not None:
        assert previous.closed
        previous._expired()
        assert ringing.session.live and dial.accepting


async def test_revoked_dial_does_not_hide_a_new_policy_answer_window(hass, ringing):
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt

    previous = DialAttempt(ringing.session, offers=DocumentOffers(current=lambda _: True))
    previous.operation.finish()
    assert ringing.session.artifacts.dial_attempt is previous and not previous.accepting
    apply_phone_policy_state(hass, ringing.session.token)
    deadline = ringing.calls.resource_for("call-one", TIMER)
    assert deadline is not None and not deadline.closed
    assert ringing.session.policy.ringing_target == ("kitchen", "Kitchen")


async def test_native_notification_runs_once_and_fallback_still_executes(hass, ringing):
    from homeassistant.helpers.trigger import TriggerConfig
    from custom_components.voip_stack.trigger import VoipCallTrigger

    seen = []

    async def notify(data):
        seen.append(data["call"]["call_id"])

    subject = VoipCallTrigger(hass, TriggerConfig(
        "voip_stack.call_unanswered", options={"destination": "Kitchen"},
    ))
    detach = await subject.async_attach_runner(
        lambda data, *_args: hass.async_create_task(notify(data)),
    )
    try:
        apply_phone_policy_state(hass, ringing.session.token)
        ringing.calls.resource_for("call-one", TIMER)._expired()
        await hass.async_block_till_done()
        assert seen == ["call-one"]
        ringing.calls.resource_for("call-one", DECISION)._expired()
        await asyncio.wait_for(ringing.ended.wait(), 2)
        assert ringing.session.termination_intent.reason == "no_answer"
    finally:
        detach()
