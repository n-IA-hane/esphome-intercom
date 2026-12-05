"""Deadline replacement and stale guards using the real call resource owner."""

from custom_components.voip_stack.ha.presentation import call_occurrence


from custom_components.voip_stack.pbx.call.causes import TerminalReason


import asyncio

import pytest
from homeassistant.core import callback

from custom_components.voip_stack.ha.automation import call_deadlines as deadlines
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from .test_committed_projection_ha import projection as projection

pytestmark = pytest.mark.ha


@pytest.fixture
async def deadline_call(hass, projection):
    runtime, _state_events = projection
    registry = runtime.sip
    session = registry.upsert("call-1", state="ringing", owner="router")
    events = []
    fired = asyncio.Event()

    @callback
    def observe(event):
        if event.data.get("event_type") != "ringing_timeout_requested":
            return
        events.append((event.data, event.data["scope"]))
        fired.set()

    unsubscribe = hass.bus.async_listen(CALL_EVENT, observe)
    try:
        yield registry, session, events, fired
    finally:
        unsubscribe()


async def test_unchanged_call_fires_one_scoped_timeout_event(hass, deadline_call):
    registry, session, events, fired = deadline_call
    sequence = registry.event_context(session.call_id).sequence
    await deadlines.async_set_call_deadline(hass, {
        "call_id": session.call_id, "phase": "ringing", "timeout": 0,
        "expected_state": "ringing", "expected_sequence": sequence,
    })
    async with asyncio.timeout(2):
        await fired.wait()
    assert len(events) == 1
    payload, source = events[0]
    assert source == "automation_deadline"
    assert payload["event_type"] == "ringing_timeout_requested"
    assert payload["type"] == "ringing_timeout_requested"
    assert payload["state"] == "ringing"
    assert payload["generation"] == session.generation
    assert payload["armed_sequence"] == sequence
    assert not session.resources


async def test_state_or_sequence_change_suppresses_stale_timeout(hass, deadline_call):
    registry, session, events, _fired = deadline_call
    await deadlines.async_set_call_deadline(hass, {
        "call_id": session.call_id, "phase": "ringing", "timeout": 0.01,
    })
    registry.upsert(session.call_id, state="in_call", owner="bridge")
    call_occurrence.event_fields(registry, session.call_id, "in_call")
    await asyncio.sleep(0.03)
    assert events == []
    assert not session.resources


async def test_replacing_deadline_cancels_previous_owned_timer(hass, deadline_call):
    registry, session, events, fired = deadline_call
    await deadlines.async_set_call_deadline(hass, {
        "call_id": session.call_id, "phase": "ringing", "timeout": 10,
    })
    previous = registry.resource_for(session.call_id, "deadline")
    assert previous is not None
    await deadlines.async_set_call_deadline(hass, {
        "call_id": session.call_id, "phase": "ringing", "timeout": 0,
    })
    assert previous.closed
    async with asyncio.timeout(2):
        await fired.wait()
    assert len(events) == 1
    assert not session.resources


async def test_call_cleanup_cancels_its_deadline(hass, deadline_call):
    registry, session, events, _fired = deadline_call
    await deadlines.async_set_call_deadline(hass, {
        "call_id": session.call_id, "phase": "ringing", "timeout": 10,
    })
    deadline = registry.resource_for(session.call_id, "deadline")
    result = await registry.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
    assert result.errors == ()
    assert deadline.closed
    assert events == []


async def test_old_deadline_callback_cannot_fire_or_release_its_replacement(hass, deadline_call):
    registry, session, _events, _fired = deadline_call
    called = []
    old = deadlines.CallDeadline(registry, session, "deadline:call-1", lambda: called.append("old"))
    old.arm(hass.loop, 60)
    old.cancel()
    replacement = deadlines.CallDeadline(registry, session, "deadline:call-1", lambda: called.append("new"))
    replacement.arm(hass.loop, 60)
    try:
        old._expired()
        old.cancel()
        assert registry.resource_for(session.call_id, "deadline") is replacement
        assert not replacement.closed and called == []
        replacement._expired()
        assert called == ["new"] and registry.resource_for(session.call_id, "deadline") is None
    finally:
        replacement.cancel()


async def test_application_cutover_revokes_deadline_even_with_unchanged_phase(hass, deadline_call):
    from dataclasses import dataclass
    registry, session, _events, _fired = deadline_call
    called = []
    deadline = deadlines.CallDeadline(registry, session, "deadline:call-1", lambda: called.append(True))
    deadline.arm(hass.loop, 60)
    @dataclass
    class Application:
        session: object
    original_phase = session.phase
    session.control.bind_application(Application(session))
    deadline._expired()
    assert session.phase is original_phase and called == []
    assert deadline.closed and registry.resource_for(session.call_id, "deadline") is None
