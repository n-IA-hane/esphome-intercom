"""Queue policy uses actual Call/Plan admission with only memory media and time."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace

from homeassistant.config_entries import ConfigSubentry
import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.ha.composition.routing import call_forwarder
from custom_components.voip_stack.ha.composition.queue import queue_application as queue_call
from custom_components.voip_stack.ha.composition.application_composition import compose_plan
from custom_components.voip_stack.ha.composition.queue.queue_manager import QueueManager
from custom_components.voip_stack.ha.configuration.const import QUEUE_EVENT
from custom_components.voip_stack.ha.configuration.duration_config import initialize_duration_config
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.pbx.dial.forward_plan import ForwardRequest
from custom_components.voip_stack.ha.composition.forward_runtime import ForwardRuntime
from custom_components.voip_stack.ha.configuration.group_config import normalize_group_data
from custom_components.voip_stack.ha.composition.queue.route import QueueRoute
from custom_components.voip_stack.pbx.account.membership import GROUP_MEMBERSHIP_VERSION
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.snapshots import CallPrecondition
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.pbx.plan.phone_directory import PhoneDirectory
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from tests.support.parking_inputs import parking_application_request
from tests.support.reference_driver import Gate
from tests.support.virtual_clock import VirtualClock


pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(1):
        while not predicate():
            await asyncio.sleep(0)


@pytest.fixture
async def queue_owner(hass, caplog):
    clock = VirtualClock()
    calls = CallRegistry(allow_dark_sessions=True, clock=clock)
    calls.activate()
    endpoints = EndpointRegistry()
    endpoints.register(PhoneEndpoint(endpoint_id="agent", name="Agent", username="agent",
        kind="sip_account", availability="offline"))
    calls.bind_endpoint_registry(endpoints)
    config = {"advertise_host": "127.0.0.1", "sip_port": 5060, "rtp_port": 10000}
    runtime = VoipStackRuntime(config, {}, {}, endpoints, PhoneAdapterRegistry(hass, endpoints), sip=calls)
    entry = MockConfigEntry(domain="voip_stack", data=initialize_duration_config({
        GROUP_MEMBERSHIP_VERSION: 1,
    }))
    entry.runtime_data = runtime
    entry.add_to_hass(hass)
    for identity, name, no_agents in (("support", "Support", 120), ("immediate", "Immediate", 0)):
        data = normalize_group_data({
            "group_id": identity, "kind": "queue", "name": name, "members": ["agent"],
            "policy": {"max_wait": 20, "no_agent_wait": no_agents, "retry_delay": 5,
                       "wrap_up": 3, "ring_timeout": 4},
        })
        hass.config_entries.async_add_subentry(entry, ConfigSubentry(
            subentry_type="group", title=name, data=data, unique_id=f"group:{identity}",
        ))
    manager = runtime.queues = QueueManager(hass, entry)
    manager.refresh()
    runtime.directory = PhoneDirectory()
    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    runtime.plan = compose_plan(hass, resolver, "127.0.0.1")
    destinations = []

    def unavailable(**arguments):
        destinations.append(arguments)
        return None

    forward = ForwardRuntime(hass, config, "127.0.0.1", resolver,
        lambda *_args: (), unavailable, runtime.plan)
    runtime.queue_route = QueueRoute(call_forwarder.bind_forward_admission(forward, calls))
    from custom_components.voip_stack.ha.composition.application_route import ApplicationRoute
    runtime.forwarding = runtime.queue_route.admission
    runtime.application_route = ApplicationRoute(runtime.forwarding)
    request, driver = parking_application_request(hass, calls, call_id="queue-source")
    selection = DestinationSelection("Support")
    execution = runtime.plan.resolve(request.session.routing_origin,
        request.session.routing_permissions, selection, "Support", entries=manager.roster_entries())
    request = replace(request, decision=execution.step.decision, selection=selection,
        source=replace(request.source, target="Support"))
    driver.port.invite = request.source
    activities = []
    unsubscribe = hass.bus.async_listen(QUEUE_EVENT, lambda event: activities.append(event.data))
    state = SimpleNamespace(hass=hass, calls=calls, session=request.session, driver=driver,
        runtime=runtime, manager=manager, clock=clock, request=request,
        execution=execution, forward=forward, activities=activities, destinations=destinations)
    try:
        yield state
    finally:
        unsubscribe()
        await runtime.services.shutdown(calls)
        await manager.close()
    assert driver.port.closes == 1
    assert not calls.sessions and not request.session.tasks and not request.session.cleanup_tasks
    assert not manager.waiting and not manager.reservations and not manager.staged_admissions
    assert not clock.pending and not request.session.task_failures
    assert not [record for record in caplog.records
        if record.name == "custom_components.voip_stack.core.transactions" and record.levelname == "ERROR"]


async def start_waiting(state):
    result = await state.runtime.plan.execute(state.execution, state.request)
    application = result.application
    await until(lambda: application.answered and bool(state.clock.pending))
    assert state.session.control.application is application and application.commit_receipt.current
    assert application.media.audio_leg is state.driver.port and not state.driver.port.closed
    return application


@pytest.mark.parametrize("termination", ["residence", "cancel"])
async def test_queue_wait_uses_call_clock_and_drains_its_own_ticket(queue_owner, termination):
    state = queue_owner
    application = await start_waiting(state)
    assert application.ticket.deadline == 20 and state.clock.time() == 0
    assert state.clock.pending[0].when == 5
    state.driver.port.dispatch(b"waiting source", None)
    assert application.media.received[-1] == b"waiting source"
    if termination == "residence":
        state.clock.advance(20)
        await asyncio.wait_for(state.session.terminated.wait(), 1)
        assert state.session.termination_intent.reason is TerminalReason.TIMEOUT
        assert state.session.termination_intent.detail == "queue_timeout"
    else:
        await state.session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        assert state.clock.time() == 0
    await state.hass.async_block_till_done()
    assert not state.manager.waiting and not state.clock.pending
    exits = [event for event in state.activities if event["event_type"] == "exited"]
    assert len(exits) == 1 and exits[0]["entry_id"] == application.ticket.entry_id
    assert not state.destinations


async def test_queue_already_expired_cannot_start_a_late_offer(queue_owner):
    state = queue_owner
    state.runtime.endpoints.update("agent", availability="available")
    assert state.manager.eligible("Support") == ("agent",)
    result = await state.runtime.plan.execute(state.execution, state.request)
    state.clock.advance(result.application.ticket.policy.max_wait)
    await asyncio.wait_for(state.session.terminated.wait(), 1)
    assert state.session.termination_intent.detail == "queue_timeout"
    assert not state.destinations


async def test_queue_installation_failure_rolls_back_ticket_call_and_observation(queue_owner, monkeypatch):
    state = queue_owner
    before = (state.session.control, state.session.committed_state,
        tuple(state.session.resources), state.driver.port.attachment)
    records = []
    state.calls.subscribe_committed(records.append)
    actual = queue_call._bind_queue_policy
    failed = []

    def reject(application):
        actual(application)
        failed.append(application.ticket)
        raise RuntimeError("rejected queue application publication")

    monkeypatch.setattr(queue_call, "_bind_queue_policy", reject)
    with pytest.raises(RuntimeError, match="rejected queue application publication"):
        await state.runtime.plan.execute(state.execution, state.request)
    await state.hass.async_block_till_done()
    assert (state.session.control, state.session.committed_state,
        tuple(state.session.resources), state.driver.port.attachment) == before
    assert len(failed) == 1 and failed[0].closed
    assert not state.manager.waiting and not state.manager.staged_admissions
    assert not records and not state.activities and not state.session.tasks
    assert not state.driver.port.closed
    monkeypatch.undo()
    application = await start_waiting(state)
    assert application.ticket is not failed[0] and application.ticket.entry_id != failed[0].entry_id


async def test_queue_offer_awaits_actual_fast_refusal_and_releases_only_its_reservation(queue_owner, monkeypatch):
    state = queue_owner
    state.runtime.endpoints.update("agent", availability="available")
    actual = call_forwarder.async_admit_forward_request
    deliveries = []

    async def completed_delivery(runtime, request):
        admitted = await actual(runtime, request)
        result = await admitted.task
        deliveries.append((admitted, result, request))
        return admitted

    # Delay only the receipt delivery; queue admission, Plan, group preparation,
    # failure reduction and application resume are all the production owners.
    monkeypatch.setattr(call_forwarder, "async_admit_forward_request", completed_delivery)
    application = await start_waiting(state)
    assert len(deliveries) == 1 and len(state.destinations) == 1
    admitted, result, request = deliveries[0]
    assert admitted.session is state.session and admitted.operation is not None
    assert admitted.task.done() and admitted.task.result() is result
    assert result.status == "failed_resumed" and result.cause is TerminalReason.TRANSPORT_UNREACHABLE
    assert request.queue_offer.coordinator is state.manager
    assert request.queue_offer.ticket is application.ticket
    assert state.destinations[0]["member"] == "agent"
    assert not application.ticket.reserved and not state.manager.reservations
    assert state.manager.eligible("Support") == ("agent",)
    assert state.session.live and state.session.termination_intent is None
    assert application.commit_receipt.current and not application.waiter.done()
    state.driver.port.dispatch(b"queue after refused agent route", None)
    assert application.media.received[-1] == b"queue after refused agent route"


async def test_queue_entry_retains_exact_forward_worker_before_starting_immediate_policy(queue_owner, monkeypatch):
    state = queue_owner
    previous = await start_waiting(state)
    source_identity = state.driver.leg, state.driver.port
    gate = Gate()
    actual = state.runtime.plan.applications.start
    installed = []

    async def hold_result(name, request):
        result = await actual(name, request)
        if name == "queue":
            installed.append(result.application)
            await gate.wait()
        return result

    monkeypatch.setattr(state.runtime.plan.applications, "start", hold_result)
    admitted = await call_forwarder.async_admit_forward_request(state.forward, ForwardRequest(
        call_id=state.session.call_id, selection=DestinationSelection("Immediate"),
        on_failure="resume", expected_state="", expected_sequence=0, initial_selection=False,
        trunk_id="", precondition=CallPrecondition.capture(state.session), control_endpoint_id="",
        resolved_decision=None, ring_timeout=None, queue_offer=None,
    ))
    try:
        await asyncio.wait_for(gate.entered.wait(), 1)
        application, = installed
        assert application is not previous and application.ticket is not previous.ticket
        assert application.entry_task is admitted.task and not admitted.task.done()
        for _ in range(3):
            await asyncio.sleep(0)
        assert state.session.live and state.session.termination_intent is None
        assert not application.waiter.done() and application.ticket.policy.no_agent_wait == 0
        assert (state.driver.leg, state.driver.port) == source_identity
        state.driver.port.dispatch(b"accepted queue before route completion", None)
        assert application.media.received[-1] == b"accepted queue before route completion"
        gate.release.set()
        result = await asyncio.wait_for(admitted.task, 1)
        assert result.status == "connected" and result.committed
        await asyncio.wait_for(state.session.terminated.wait(), 1)
        assert state.session.termination_intent.reason is TerminalReason.UNAVAILABLE
        assert state.session.termination_intent.detail == "queue_no_agents"
        assert previous.ticket.closed and application.ticket.closed
    finally:
        gate.release.set()


@pytest.mark.parametrize("rejected", [False, True], ids=["waiting-timeout", "refused-admission"])
async def test_queue_fallback_uses_the_committed_application_route(queue_owner, rejected):
    state = queue_owner
    state.manager.policies["support"] = replace(state.manager.policies["support"],
        enabled=not rejected, fallback_timeout="Immediate", fallback_disabled="Immediate")
    owner = state.session
    if rejected:
        await state.runtime.plan.execute(state.execution, state.request)
        assert not owner.answer_committed
    else:
        await start_waiting(state)
        assert owner.answer_committed
        state.clock.advance(20)
    await asyncio.wait_for(owner.terminated.wait(), 1)
    await state.hass.async_block_till_done()
    exit_event, = (event for event in state.activities
                   if event["event_type"] == "exited" and event["queue_id"] == "support")
    assert exit_event["call_id"] == owner.call_id and exit_event["destination"] == "Immediate"
    assert exit_event["reason"] == ("queue_disabled" if rejected else "queue_timeout")
    assert owner.termination_intent.detail == "queue_no_agents"
    assert not state.manager.waiting and not state.manager.reservations
