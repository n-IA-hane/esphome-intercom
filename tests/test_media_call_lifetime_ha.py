"""Actual registry notifications wake browser media on the HA event loop."""

import asyncio
import threading

import pytest
from homeassistant.core import ServiceCall

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.web import media_call_lifetime
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from tests.test_projection_work_ha import prepare

pytestmark = pytest.mark.ha


def admit(registry, call_id, endpoint_id):
    session = registry.upsert(call_id, state="in_call", owner='browser_phone',
        endpoint_id=endpoint_id, source_endpoint_id=endpoint_id)
    registry.claim_endpoint(call_id, endpoint_id, role="source")
    registry.observe_leg(call_id, f"browser:{endpoint_id}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
        state="in_call", endpoint_id=endpoint_id)
    return session


async def test_browser_media_end_notification_runs_on_ha_loop(hass, monkeypatch):
    _entry, runtime, _endpoints, registry = prepare(hass, 1)
    session = admit(registry, "call", "p000")
    runtime.browser_phone_states["p000"] = {"call_id": "stale", "state": "idle"}
    ended, unsubscribe = media_call_lifetime.listen_for_media_call_end(hass, session.call_id, "p000")
    original_set = ended.set
    threads = []

    def observed_set():
        threads.append(threading.get_ident())
        original_set()

    monkeypatch.setattr(ended, "set", observed_set)
    try:
        hass.bus.async_fire(CALL_EVENT, {"call_id": session.call_id, "endpoint_id": "p000", "state": "idle"})
        await hass.async_block_till_done()
        assert not ended.is_set(), "Rendering a terminal event cannot end a live participant"
        registry.observe_leg(session.call_id, "browser:p000", kind=LegKind.BROWSER, role='browser_phone', state="cancelled")
        await asyncio.wait_for(ended.wait(), 2)
        assert threads == [threading.get_ident()]
    finally:
        unsubscribe()
        await registry.shutdown()


async def test_implicit_command_selects_actual_browser_call_despite_stale_view(hass):
    from custom_components.voip_stack.ha.services.browser_commands import async_resolve_browser_call_command
    from custom_components.voip_stack.ha.services.browser_termination import async_hangup_browser_call

    _entry, runtime, endpoints, registry = prepare(hass, 2)
    selected = admit(registry, "actual", "p000")
    foreign = admit(registry, "foreign", "p001")
    runtime.browser_phone_states["p000"] = {"call_id": foreign.call_id, "state": "in_call"}
    command = None
    try:
        call = ServiceCall(hass, "voip_stack", "hangup", {})
        command = await async_resolve_browser_call_command(hass, call,
            endpoint_id="p000", endpoint=endpoints.require("p000"))
        assert command.call_id == selected.call_id
        await async_hangup_browser_call(hass, command)
        assert registry.get_session(selected.call_id) is None
        assert registry.get_session(foreign.call_id) is foreign and foreign.live
    finally:
        await registry.shutdown()


async def test_rendered_foreign_call_cannot_be_chosen_for_implicit_hangup(hass):
    from custom_components.voip_stack.ha.services.browser_commands import async_resolve_browser_call_command
    from custom_components.voip_stack.ha.services.browser_termination import async_hangup_browser_call

    _entry, runtime, endpoints, registry = prepare(hass, 2)
    foreign = admit(registry, "foreign", "p001")
    runtime.browser_phone_states["p000"] = {"call_id": foreign.call_id, "state": "in_call"}
    try:
        call = ServiceCall(hass, "voip_stack", "hangup", {})
        command = await async_resolve_browser_call_command(hass, call,
            endpoint_id="p000", endpoint=endpoints.require("p000"))
        assert command.call_id == ""
        await async_hangup_browser_call(hass, command)
        assert registry.get_session(foreign.call_id) is foreign and foreign.live
    finally:
        await registry.shutdown()
