"""Executable guards for the canonical call-forwarding boundary."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

from homeassistant.exceptions import ServiceValidationError
from custom_components.voip_stack.ha.services.plan_errors import translate_plan_failures
from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
from custom_components.voip_stack.pbx.call.causes import TerminalReason
import pytest

from custom_components.voip_stack.ha.composition.routing import call_forwarder
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.session import CallEventContext
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime, require_runtime_data


pytestmark = pytest.mark.ha


def _runtime(registry: CallRegistry | None = None) -> call_forwarder.ForwardRuntime:
    resolver = Mock()
    resolver.for_call.return_value = resolver
    hass = SimpleNamespace()
    config = {}
    endpoints = EndpointRegistry()
    entry = SimpleNamespace(runtime_data=VoipStackRuntime(
        transport_config=config,
        assist_config={},
        trunk_config={},
        endpoints=endpoints,
        phones=PhoneAdapterRegistry(hass, endpoints),
        sip=registry or CallRegistry(allow_dark_sessions=True),
    ))
    hass.config_entries = SimpleNamespace(async_entries=lambda _domain: [entry])
    resolver.hass = hass
    return call_forwarder.ForwardRuntime(
        hass=hass,
        config=config,
        local_ip="127.0.0.1",
        route_resolver=resolver,
        browser_legs_for_member=Mock(return_value=()),
        prepare_outbound_leg=Mock(),
    )


def forward_commands(runtime):
    """Bind the same active endpoint and Call owner used by the actual command."""
    from custom_components.voip_stack.ha.runtime.entry import require_runtime_data

    registry = require_runtime_data(runtime.hass).sip
    registry.activate()
    return call_forwarder.bind_forward_admission(runtime, registry)


def _registry(
    *,
    invite: object | None = None,
    state: str = "ringing",
    sequence: int = 4,
    route_history: tuple[str, ...] = (),
) -> CallRegistry:
    registry = CallRegistry(allow_dark_sessions=True)
    session = registry.upsert("call-1", state=state)
    session.artifacts.pending_invite = invite
    session.event_context = CallEventContext(
        state=state,
        sequence=sequence,
        route_history=[{"action": "forward", "target": hop} for hop in route_history],
        route_hops=len(route_history),
    )
    return registry


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("call_id", "destination", "on_failure", "message"),
    [
        ("", "Test", "resume", "call_id and destination are required"),
        ("call-1", "", "resume", "call_id and destination are required"),
        ("call-1", "Test", "retry", "on_failure must be"),
    ],
)
async def test_forward_rejects_invalid_public_request(
    call_id: str,
    destination: str,
    on_failure: str,
    message: str,
) -> None:
    with pytest.raises(PlanAdmissionError, match=message):
        await forward_commands(_runtime()).forward(
            call_id=call_id,
            destination=destination,
            on_failure=on_failure,
        )


@pytest.mark.asyncio
async def test_forward_validation_error_exposes_translation_contract() -> None:
    boundary = translate_plan_failures(forward_commands(_runtime()).forward)
    with pytest.raises(ServiceValidationError) as captured:
        await boundary(
            call_id="",
            destination="Test",
        )

    error = captured.value
    assert error.translation_domain == "voip_stack"
    assert error.translation_key == "call_id_destination_required"
    assert error.translation_placeholders is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("expected_state", "expected_sequence", "message"),
    [
        ("in_call", 0, "is ringing, expected in_call"),
        ("", 9, "sequence is 4, expected 9"),
    ],
)
async def test_forward_rejects_stale_snapshot_before_route_mutation(
    expected_state: str,
    expected_sequence: int,
    message: str,
) -> None:
    registry = _registry(invite=object())
    runtime = _runtime(registry)
    session = registry.get_session("call-1")
    before = (session.revision, session.state, session.event_context.sequence)

    with pytest.raises(PlanAdmissionError, match=message):
        await forward_commands(runtime).forward(
            call_id="call-1",
            destination="Test",
            expected_state=expected_state,
            expected_sequence=expected_sequence,
        )
    assert registry.get_session("call-1") is session
    assert (session.revision, session.state, session.event_context.sequence) == before
    assert not session.artifacts.forward_claim and not session.tasks
    runtime.prepare_outbound_leg.assert_not_called()


@pytest.mark.asyncio
async def test_forward_rejects_route_loop_and_missing_invite() -> None:
    registry = _registry(invite=object(), route_history=("hop",) * 8)
    with pytest.raises(PlanAdmissionError, match="exceeded 8 routing hops"):
        await forward_commands(_runtime(registry)).forward(
            call_id="call-1", destination="Test"
        )

    registry = _registry()
    with pytest.raises(PlanAdmissionError, match="no forwardable participation"):
        await forward_commands(_runtime(registry)).forward(
            call_id="call-1", destination="Test"
        )


@pytest.mark.asyncio
async def test_forward_rejects_concurrent_owner_without_replacing_it() -> None:
    registry = _registry(invite=object(), state="ringing")
    owner = asyncio.create_task(asyncio.sleep(10))
    assert registry.own_task("call-1", owner, name="forward")
    session = registry.get_session("call-1")

    try:
        with pytest.raises(PlanAdmissionError, match="already being forwarded"):
            await forward_commands(_runtime(registry)).forward(
            call_id="call-1", destination="Test"
            )
        assert not owner.cancelled()
        assert registry.task_for("call-1", "forward") is owner
        assert session.tasks == {owner}
        assert not session.artifacts.forward_claim
    finally:
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)


@pytest.mark.asyncio
async def test_superseded_forward_releases_admission_but_keeps_late_task_supervised():
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection

    registry = _registry(invite=object(), state="in_call")
    session = registry.get_session("call-1")
    claim = session.control.admit_route()
    session.artifacts.forward_claim = claim
    completed = asyncio.Event()
    predecessor = session.create_task(completed.wait(), name="forward")
    successor = None
    try:
        session.install_conversation_control("bridge")
        assert not claim.current and not predecessor.done()
        admission = call_forwarder._ForwardAdmission(_runtime(registry),
            call_forwarder.ForwardRequest(call_id=session.call_id,
                selection=DestinationSelection("Test"), on_failure="resume",
                expected_state="", expected_sequence=0, initial_selection=False,
                trunk_id="", precondition=None, control_endpoint_id="",
                resolved_decision=None, ring_timeout=None, queue_offer=None), registry)
        assert admission.previous_worker(registry, session.artifacts) is None
        assert not session.artifacts.forward_claim
        assert registry.task_for(session.call_id, "forward") is None
        assert predecessor in session.tasks and not predecessor.cancelled()
        next_claim = session.control.admit_route()
        session.artifacts.forward_claim = next_claim
        successor = session.create_task(asyncio.Event().wait(), name="forward")
        completed.set()
        await predecessor
        assert registry.task_for(session.call_id, "forward") is successor
        assert session.artifacts.forward_claim is next_claim and next_claim.current
        assert successor in session.tasks and not successor.done()
    finally:
        completed.set()
        if successor is not None:
            successor.cancel()
        await asyncio.gather(predecessor, *([successor] if successor is not None else ()),
            return_exceptions=True)


@pytest.mark.parametrize("direct_uri", [False, True])
@pytest.mark.parametrize("collected", [False, True])
async def test_forbidden_external_forward_preserves_current_call(monkeypatch, direct_uri, collected):
    from unittest.mock import AsyncMock
    from custom_components.voip_stack.pbx.plan.routing import RouteAction, RouteDecision
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
    from custom_components.voip_stack.pbx.call.origin import CallPermissions

    invite = object()
    registry = _registry(invite=invite)
    session = registry.get_session("call-1")
    session.describe_owner('browser_phone')
    session.update_participants(source_endpoint_id="sip:restricted")
    session.set_routing(permissions=CallPermissions(("sip:restricted",)))
    monkeypatch.setattr(registry, "transition", Mock(
        side_effect=AssertionError("permission failure changed the source")))
    before = (session.revision, dict(session.metadata), session.state, session.owner)
    runtime = _runtime(registry)
    if not collected:
        runtime.config["external_call_blocked_endpoints"] = ["sip:restricted"]
    runtime.route_resolver.route.return_value = RouteDecision(
        RouteAction.DIRECT if direct_uri else RouteAction.TRUNK,
        sip_uri="sip:441234567890@provider.example" if direct_uri else "",
    )
    require_runtime_data(runtime.hass).trunk_config["trunk_server"] = "provider.example"
    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", AsyncMock(return_value=[]))
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_: [])
    monkeypatch.setattr(call_forwarder, "_registered_roster_entries", lambda _: [])
    with pytest.raises(PlanAdmissionError) as caught:
        await forward_commands(runtime).forward(
            call_id="call-1", destination="441234567890",
            selection=(DestinationSelection.collected("441234567890") if collected else None),
        )
    assert caught.value.cause is TerminalReason.FORBIDDEN
    assert caught.value.code == (
        "collected_external_destination_denied" if collected else "external_calls_disabled")
    assert (session.revision, dict(session.metadata), session.state, session.owner) == before
    assert not session.artifacts.forward_claim and not session.tasks and not session.named_tasks
    registry.transition.assert_not_called()
    runtime.prepare_outbound_leg.assert_not_called()
    assert registry.artifact_for("call-1", "pending_invite") is invite


@pytest.mark.asyncio
async def test_outgoing_route_selection_returns_the_owned_transfer_task(monkeypatch):
    from custom_components.voip_stack.ha.automation import route_decisions

    registry = _registry()
    from custom_components.voip_stack.pbx.call.pending_route import PendingRoute
    pending = PendingRoute(outgoing_automation=True)
    session = registry.get_session("call-1")
    session.artifacts.pending_route = pending
    completed = asyncio.Event()

    async def delayed_result(work):
        await completed.wait()
        return await work

    monkeypatch.setattr(call_forwarder, "create_runtime_task",
                        lambda _hass, coro: asyncio.create_task(delayed_result(coro), eager_start=False))
    select = Mock()
    monkeypatch.setattr(route_decisions, "set_pending_route_decision", select)

    task = await forward_commands(_runtime(registry)).forward(
            call_id="call-1", destination="Reception",
    )
    try:
        assert isinstance(task, asyncio.Task)
        assert session.tasks == {task}
        assert session.artifacts.pending_route is pending
        assert not task.done()
        completed.set()
        assert await task == call_forwarder.TransferResult("started", "Reception")
        assert select.call_args.args[1]["destination"] == "Reception"
    finally:
        completed.set()
        await asyncio.gather(task, return_exceptions=True)
