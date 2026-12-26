from __future__ import annotations

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.core import callback
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.runtime.entry import call_runtime_artifacts as call_registry
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.automation import inbound as automation
from custom_components.voip_stack.ha.automation.inbound import AutomationRoute
from custom_components.voip_stack.ha.automation import routing_automation
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT

pytestmark = pytest.mark.ha


@pytest.fixture
async def route_registry(hass):
    """Use the entry-owned runtime shared by routing and HA registration."""
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    endpoints = EndpointRegistry()
    registry = CallRegistry()
    registry.activate()
    entry.runtime_data = VoipStackRuntime(
        {}, {}, {}, endpoints, PhoneAdapterRegistry(hass, endpoints), sip=registry
    )
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime
    assert compose_call_runtime(hass, entry.runtime_data) is registry
    assert call_registry(hass) is registry
    try:
        yield registry
    finally:
        await registry.shutdown()
        endpoints.close()


def test_answer_ha_route_preserves_selected_endpoint() -> None:
    route = AutomationRoute.from_payload(
        {
            "action": "answer_ha",
            "endpoint_id": "browser:casa",
        }
    )

    assert route.action == "answer_ha"
    assert route.endpoint_id == "browser:casa"


@pytest.mark.parametrize("trunk_invite", [False, True])
async def test_route_request_commits_identity_before_projection(
    hass, route_registry, trunk_invite
) -> None:
    registry = route_registry
    registry.upsert("call-1", state="connecting", owner="router",
        ingress="trunk" if trunk_invite else "extension")
    projected = []

    @callback
    def published(event):
        details = event.data
        if not details.get("route_request"):
            return
        session = registry.control_session(details["call_id"])
        assert registry.get_session("call-1") is session
        assert (session.caller, session.callee) == ("Alice", "Casa")
        projected.append((session, details))
        registry.artifact_for(session.call_id, "pending_route").future.set_result(AutomationRoute(action="default"))
    detach = hass.bus.async_listen(CALL_EVENT, published)
    wire = SimpleNamespace(
        audio_format=SimpleNamespace(wire_token=lambda: "PCMA/8000"),
        wire_token=lambda: "pt=8:PCMA/8000/1/20ms",
    )
    invite = SimpleNamespace(
        call_id="call-1",
        caller="Alice",
        target="601",
        source_host="192.0.2.5",
        routing_caller="Alice",
        routing_target="601",
        send_format=wire,
        recv_format=wire,
        selected_format=SimpleNamespace(
            encoding="PCMA", sample_rate=8000, channels=1
        ),
    )
    decision = SimpleNamespace(
        action=SimpleNamespace(value="ha"), target="Casa", sip_uri="", entry=None
    )
    runtime = SimpleNamespace(hass=hass, ha_peer_name=lambda _hass: "Lab")

    try:
        result = await asyncio.wait_for(automation.request_route_override(
            runtime=runtime,
            invite=invite,
            decision=decision,
            authenticated_account=False,
            caller_is_trusted_endpoint=True,
            automation_routing_enabled=True,
            trunk_invite=trunk_invite,
        ), 1)
    finally:
        detach()

    assert result.action == "default"
    session = registry.get_session("call-1")
    assert session is not None
    assert (session.caller, session.callee) == ("Alice", "Casa")
    assert projected and projected[0][0] is session

    assert projected[0][1]["target_route"] == "601"
    assert projected[0][1]["dialed_target"] == "601"
    assert projected[0][1]["called_extension"] == "601"
    assert projected[0][1]["fallback_destination"] == "Casa"
    assert projected[0][1]["default_destination"] == "Casa"
    assert projected[0][1]["ingress"] == ("trunk" if trunk_invite else "extension")


def test_route_result_retains_the_selected_outbound_trunk():
    route = AutomationRoute.from_payload({"action": "forward", "destination": "External", "trunk_id": "work"})
    assert route.trunk_id == "work"


async def test_initial_window_is_shared_and_does_not_reopen(hass, route_registry, monkeypatch):
    created_at = 1_800_000_000.0
    monkeypatch.setattr(routing_automation, "time", SimpleNamespace(time=lambda: created_at))
    registry = route_registry
    registry.upsert("same-call", state="connecting", owner="router")
    projected = []

    @callback
    def published(event):
        details = event.data
        if not details.get("route_request"):
            return
        session = registry.control_session(details["call_id"])
        projected.append(details)
        route = registry.artifact_for(session.call_id, "pending_route")
        assert details["decision_timeout_ms"] == 1500
        assert details["decision_deadline"] - created_at == pytest.approx(1.5)
        payload = {"action": "forward", "destination": "First" if len(projected) == 1 else "Second"}
        asyncio.get_running_loop().call_soon(route.future.set_result, AutomationRoute.from_payload(payload))

    detach = hass.bus.async_listen(CALL_EVENT, published)
    wire = SimpleNamespace(audio_format=SimpleNamespace(wire_token=lambda: "PCMA/8000"), wire_token=lambda: "PCMA/8000")
    invite = SimpleNamespace(call_id="same-call", caller="Alice", target="Desk", source_host="192.0.2.1",
        routing_caller="Alice", routing_target="Desk", send_format=wire, recv_format=wire,
        selected_format=SimpleNamespace(encoding="PCMA", sample_rate=8000, channels=1))
    values = dict(runtime=SimpleNamespace(hass=hass, ha_peer_name=lambda _: "HA"), invite=invite,
        decision=SimpleNamespace(action=SimpleNamespace(value="direct"), target="Desk", sip_uri="", entry=None),
        authenticated_account=False, caller_is_trusted_endpoint=True, automation_routing_enabled=True, trunk_invite=False)
    first, second = await asyncio.gather(automation.request_route_override(**values), automation.request_route_override(**values))
    third = await automation.request_route_override(**values)
    assert first.destination == second.destination == third.destination == "First"
    assert len(projected) == 1
    assert registry.artifact_for("same-call", "pending_route") is None
    later = await routing_automation.request_route_window(values["runtime"].hass,
        registry.get_session("same-call"), invite=invite, stage="dtmf_fallback")
    assert later.destination == "Second"
    assert len(projected) == 2
    generation = registry.get_session("same-call").generation
    await registry.request_termination("same-call", legacy_intent_from(TerminationIntent, "test_done"))
    replacement = registry.upsert("same-call", state="connecting", owner="router")
    assert replacement.generation != generation
    assert (await automation.request_route_override(**values)).destination == "Second"
    assert len(projected) == 3
    detach()


async def test_initial_gate_cannot_replace_an_existing_group_decision(hass, route_registry):
    registry = route_registry
    session = registry.upsert("group-owned", state="ringing", owner="router")
    future = asyncio.get_running_loop().create_future()
    group = PendingRoute(future=future, ring_group_endpoint_ids=("desk",))
    group.publish(registry, session.call_id)
    try:
        with pytest.raises(RuntimeError):
            await routing_automation.request_route_window(hass, session)
        assert registry.artifact_for(session.call_id, "pending_route") is group
        assert not future.done()
    finally:
        future.cancel()


async def test_route_window_defaults_when_last_observer_finishes(hass, route_registry):
    session = route_registry.upsert("observers", state="connecting", owner="router")
    first, last = object(), object()
    filters = routing_automation.registration_data(hass).route_trigger_filters
    filters.update({first: {}, last: {}})
    task = asyncio.create_task(routing_automation.request_route_window(hass, session))
    try:
        await asyncio.sleep(0)
        route = route_registry.artifact_for(session.call_id, "pending_route")
        route.proposals.complete(first)
        assert not route.future.done()
        route.proposals.complete(last)
        assert route.future.done()
        assert (await task).action == "default"
        assert route_registry.artifact_for(session.call_id, "pending_route") is None
    finally:
        filters.pop(first)
        filters.pop(last)
        await task
