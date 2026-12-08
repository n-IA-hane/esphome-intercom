"""Forward acceptance uses real Call/Plan owners and only in-memory I/O."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.composition.routing import call_forwarder
from custom_components.voip_stack.ha.composition.application_composition import compose_plan
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.ha.composition.routing.endpoint_routing import EndpointRouteResolver
from custom_components.voip_stack.pbx.dial.forward_plan import ForwardAdmission
from custom_components.voip_stack.ha.composition.forward_runtime import ForwardRuntime
from custom_components.voip_stack.ha.composition.application_route import ApplicationRoute
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.session import CallSession
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.plan.errors import PlanAdmissionError
from custom_components.voip_stack.pbx.call.route_receipt import ForwardAdmissionReceipt, TransferResult
from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.ha.services.phone_control import PhoneAdapterRegistry
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime, require_runtime_data
from tests.support.reference_driver import Gate, PortDriver
from tests.support.parking_inputs import MemoryApplicationDriver


pytestmark = pytest.mark.ha


class ObservedGate(Gate):
    """Pause technical source acquisition and expose its actual awaiting task."""

    def __init__(self) -> None:
        super().__init__()
        self.waiter: asyncio.Task | None = None

    async def wait(self) -> None:
        self.waiter = asyncio.current_task()
        await super().wait()


@dataclass
class AdmissionLab:
    """Composition plus a native frame port, with no alternate PBX decisions."""

    registry: CallRegistry
    session: CallSession
    runtime: ForwardRuntime
    admission: ForwardAdmission
    driver: PortDriver
    acquisition: ObservedGate
    destination_preparations: list[dict]

    async def forward(self, destination: str = "sip:next@example.invalid"):
        """Invoke the same public admission used by retained-call forwarding."""
        return await self.admission.forward(
            call_id=self.session.call_id,
            destination=destination,
        )


@pytest.fixture
def admission_lab(monkeypatch):
    """Control catalog I/O; keep admission, planning and execution real."""
    hass = SimpleNamespace()
    registry = CallRegistry(allow_dark_sessions=True)
    endpoints = EndpointRegistry()
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert("forward-call", state="in_call", caller="Caller",
        callee="Previous", owner="memory")
    source = registry.add_leg(session.call_id, "source", kind=LegKind.SIP, role="caller", state="in_call")
    driver = source.bind_driver(MemoryApplicationDriver(hass, registry, session, source))
    registry.attach_leg_media(session.call_id, source.leg_id, "audio", driver.port)
    # This is a technical source descriptor, never a Call ownership fixture.
    driver.port.invite = SimpleNamespace(call_id=session.call_id, caller="Caller",
        routing_caller="caller", target="Previous", source_host="memory", source_port=0)
    acquisition = ObservedGate()
    driver.acquire_gate = acquisition
    config = {"advertise_host": "127.0.0.1", "sip_port": 5060, "rtp_port": 10000}
    integration = VoipStackRuntime(transport_config=config, assist_config={},
        trunk_config={}, endpoints=endpoints, phones=PhoneAdapterRegistry(hass, endpoints),
        sip=registry)
    entry = SimpleNamespace(runtime_data=integration, data={}, options={},
        entry_id="forward-owner-test", title="PBX")
    hass.config_entries = SimpleNamespace(async_entries=lambda _domain: [entry])
    hass.async_create_background_task = lambda work, name, *, eager_start=False: (
        asyncio.create_task(work, name=name, eager_start=eager_start))
    resolver = EndpointRouteResolver(hass, "127.0.0.1", 5060)
    integration.plan = compose_plan(hass, resolver, "127.0.0.1")
    destination_preparations = []

    async def observed_catalog(_hass):
        return []

    def unavailable_peer(**arguments):
        destination_preparations.append(arguments)
        return None

    monkeypatch.setattr(call_forwarder, "_async_build_peer_snapshot", observed_catalog)
    monkeypatch.setattr(call_forwarder, "_roster_from_peers", lambda *_args: [])
    monkeypatch.setattr(call_forwarder, "_registered_roster_entries", lambda _hass: [])
    runtime = ForwardRuntime(hass, config, "127.0.0.1", resolver,
        lambda *_args: (), unavailable_peer, integration.plan)
    registry.activate()
    admission = call_forwarder.bind_forward_admission(runtime, registry)
    return AdmissionLab(registry, session, runtime, admission, driver, acquisition,
        destination_preparations)


@pytest.mark.asyncio
async def test_cancelling_forward_waiter_keeps_accepted_preparation_call_owned(admission_lab):
    lab = admission_lab
    command = asyncio.create_task(lab.forward())
    try:
        await asyncio.wait_for(lab.acquisition.entered.wait(), 1)
        accepted = lab.acquisition.waiter
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        assert not accepted.done(), "An accepted preparation was cancelled with its command waiter"
        assert accepted in lab.session.tasks
        assert lab.driver.current() and not lab.driver.port.closed

        lab.acquisition.release.set()
        receipt = await asyncio.wait_for(accepted, 1)
        assert isinstance(receipt, ForwardAdmissionReceipt)
        assert receipt.session is lab.session
        forward = receipt.task
        assert isinstance(forward, asyncio.Task)
        assert receipt.operation is lab.session.artifacts.route_token
        result = await asyncio.wait_for(forward, 1)
        assert isinstance(result, TransferResult)
        assert result.cause is TerminalReason.TRANSPORT_UNREACHABLE
        assert len(lab.destination_preparations) == 1
        assert lab.destination_preparations[0]["source_call_id"] == lab.session.call_id
    finally:
        lab.acquisition.release.set()
        await lab.registry.shutdown()
        await asyncio.gather(command, return_exceptions=True)
    assert not lab.session.tasks and not lab.session.cleanup_tasks
    assert lab.driver.port.closes == 1


@pytest.mark.asyncio
async def test_hangup_revokes_and_drains_the_accepted_forward_preparation(admission_lab):
    lab = admission_lab
    command = asyncio.create_task(lab.forward())
    try:
        await asyncio.wait_for(lab.acquisition.entered.wait(), 1)
        accepted = lab.acquisition.waiter
        command.cancel()
        await asyncio.gather(command, return_exceptions=True)
        assert not accepted.done(), "The waiter owned the accepted source acquisition"
        terminated = await lab.session.terminate(TerminationIntent(TerminalReason.CANCELLED))
        assert accepted.done() and accepted.cancelled()
        assert terminated.errors == ()
        assert not lab.destination_preparations
        assert not lab.driver.current()
        assert lab.driver.port.closes == 1
        assert not lab.session.tasks and not lab.session.cleanup_tasks
    finally:
        lab.acquisition.release.set()
        await lab.registry.shutdown()
        await asyncio.gather(command, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_second_forward_cannot_replace_preparation_after_acceptance(admission_lab):
    lab = admission_lab
    command = asyncio.create_task(lab.forward())
    try:
        await asyncio.wait_for(lab.acquisition.entered.wait(), 1)
        accepted = lab.acquisition.waiter
        with pytest.raises(PlanAdmissionError) as caught:
            await asyncio.wait_for(lab.forward("sip:other@example.invalid"), 1)
        assert caught.value.cause is TerminalReason.BUSY
        assert not accepted.done() and accepted in lab.session.tasks
        lab.acquisition.release.set()
        forward = await command
        result = await forward
        assert result.cause is TerminalReason.TRANSPORT_UNREACHABLE
        assert [row["uri_override"] for row in lab.destination_preparations] == [
            "sip:next@example.invalid"]
    finally:
        lab.acquisition.release.set()
        await lab.registry.shutdown()
        await asyncio.gather(command, return_exceptions=True)


@pytest.mark.asyncio
async def test_replaced_control_rejects_an_old_preparation_after_its_await(admission_lab):
    lab = admission_lab
    command = asyncio.create_task(lab.forward())
    try:
        await asyncio.wait_for(lab.acquisition.entered.wait(), 1)
        lab.session.install_conversation_control("successor")
        successor = lab.session.control
        lab.acquisition.release.set()
        with pytest.raises((PlanAdmissionError, RuntimeError)):
            await command
        assert lab.session.control is successor
        assert lab.driver.current() and not lab.driver.port.closed
        assert not lab.destination_preparations
        assert not lab.session.artifacts.forward_claim
    finally:
        lab.acquisition.release.set()
        await lab.registry.shutdown()
        await asyncio.gather(command, return_exceptions=True)


def application_for(lab):
    """Use the production host binder and the composed common route adapter."""
    from custom_components.voip_stack.ha.composition.automation_application import attach_automation_application
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry

    integration = require_runtime_data(lab.runtime.hass)
    integration.application_route = ApplicationRoute(lab.admission)
    return attach_automation_application(lab.runtime.hass, lab.session, lab.driver.port.invite,
        RosterEntry("Automation", metadata={"automation_timeout": 30}), "127.0.0.1",
        source_driver=lab.driver)


@pytest.mark.asyncio
async def test_application_forward_returns_its_completed_worker_after_another_real_route(admission_lab, monkeypatch):
    lab = admission_lab
    application = application_for(lab)
    lab.acquisition.release.set()
    actual = call_forwarder.async_admit_forward_request
    receipts = []

    async def delayed_delivery(runtime, request):
        first = await actual(runtime, request)
        await first.task
        second = await actual(runtime, replace(request,
            selection=DestinationSelection("sip:successor@example.invalid")))
        await second.task
        receipts.append((request, first, second))
        return first

    # Only receipt delivery is delayed. Both admissions and their completed
    # transport refusals belong to the production Call/Plan/forward owners.
    monkeypatch.setattr(call_forwarder, "async_admit_forward_request", delayed_delivery)
    assert require_runtime_data(lab.runtime.hass).forwarding is None
    try:
        task = await application.policy.call.forward("sip:first@example.invalid", ringing_timeout=7)
        request, first, second = receipts[0]
        assert len(receipts) == 1 and task is first.task and task is not second.task
        assert first.session is second.session is lab.session
        assert first.operation is not second.operation
        assert first.operation is not None and second.operation is not None
        assert request.selection == DestinationSelection("sip:first@example.invalid")
        assert request.ring_timeout == 7 and request.on_failure == "resume"
        assert task.done() and task.result().cause is TerminalReason.TRANSPORT_UNREACHABLE
        assert task.result().destination == "sip:first@example.invalid"
        assert second.task.result().destination == "sip:successor@example.invalid"
        assert len(lab.destination_preparations) == 2
        assert application.policy.call.current and lab.session.live
        assert not lab.driver.port.closed and not application.answered
    finally:
        await lab.registry.shutdown()
    assert lab.driver.port.closes == 1
    assert not lab.session.tasks and not lab.session.cleanup_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("hangup", [False, True])
async def test_application_forward_cancellation_keeps_the_same_accepted_owner(admission_lab, hangup):
    lab = admission_lab
    application = application_for(lab)
    command = asyncio.create_task(application.policy.call.forward("sip:next@example.invalid"))
    try:
        await asyncio.wait_for(lab.acquisition.entered.wait(), 1)
        accepted = lab.acquisition.waiter
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        assert accepted in lab.session.tasks and not accepted.done()
        assert application.policy.call.current and lab.driver.current()
        if hangup:
            terminated = await lab.session.terminate(TerminationIntent(TerminalReason.CANCELLED))
            assert terminated.errors == () and accepted.cancelled()
            assert not lab.destination_preparations
            assert lab.driver.port.closes == 1
        else:
            lab.acquisition.release.set()
            receipt = await asyncio.wait_for(accepted, 1)
            result = await receipt.task
            assert receipt.session is lab.session and receipt.operation is lab.session.artifacts.route_token
            assert result.cause is TerminalReason.TRANSPORT_UNREACHABLE
            assert application.policy.call.current and lab.session.live and not lab.driver.port.closed
    finally:
        lab.acquisition.release.set()
        await lab.registry.shutdown()
        await asyncio.gather(command, return_exceptions=True)
    assert not lab.session.tasks and not lab.session.cleanup_tasks
    assert lab.driver.port.closes == 1


@pytest.mark.asyncio
async def test_application_routing_rejects_a_captured_host_after_control_replacement(admission_lab):
    from custom_components.voip_stack.pbx.call.operations import OperationRevoked

    lab = admission_lab
    application = application_for(lab)
    old_receipt = application.commit_receipt
    route = require_runtime_data(lab.runtime.hass).application_route
    lab.session.install_conversation_control("successor")
    successor = lab.session.control
    try:
        with pytest.raises(OperationRevoked):
            await route.forward(old_receipt, DestinationSelection("sip:next@example.invalid"),
                on_failure="resume", trunk_id="", ringing_timeout=None)
        assert lab.session.control is successor and lab.session.live
        assert not lab.acquisition.entered.is_set() and not lab.destination_preparations
        assert not lab.session.tasks and not lab.session.artifacts.forward_claim
        assert lab.driver.current() and not lab.driver.port.closed
    finally:
        await lab.registry.shutdown()


@pytest.mark.asyncio
async def test_application_route_cannot_adopt_media_published_during_source_acquisition(admission_lab):
    lab = admission_lab
    driver = lab.driver
    application = application_for(lab)
    old_receipt = application.commit_receipt
    command = asyncio.create_task(application.policy.call.forward("sip:old@example.invalid"))
    try:
        await asyncio.wait_for(lab.acquisition.entered.wait(), 1)
        await application.answer()
        media_receipt = application.commit_receipt
        assert media_receipt is not old_receipt and media_receipt.control is old_receipt.control
        assert media_receipt.media is application.media and media_receipt.current
        lab.acquisition.release.set()
        with pytest.raises(PlanAdmissionError) as refused:
            await command
        assert refused.value.cause is TerminalReason.CANCELLED
        assert not lab.destination_preparations and not lab.session.artifacts.forward_claim
        assert application.policy.call.current and media_receipt.current
        assert lab.session.live and lab.session.answer_committed
        driver.port.dispatch(b"retained audio", None)
        assert application.media.received[-1] == b"retained audio"
    finally:
        lab.acquisition.release.set()
        await asyncio.gather(command, return_exceptions=True)
        await lab.registry.shutdown()
    assert driver.port.closes == 1 and not lab.session.tasks and not lab.session.cleanup_tasks


async def test_entry_reload_revokes_captured_forward_admission_even_for_same_call_id(admission_lab):
    lab = admission_lab
    original = lab.registry
    entry = require_runtime_data(lab.runtime.hass)
    capability = lab.admission
    assert capability.owns(lab.session)

    replacement = CallRegistry(allow_dark_sessions=True)
    replacement.activate()
    successor = replacement.upsert(lab.session.call_id, state="in_call", owner="bridge")
    entry.sip = replacement
    try:
        from custom_components.voip_stack.pbx.call.operations import OperationRevoked
        assert not capability.owns(lab.session) and not capability.owns(successor)
        before = (successor.control, successor.executor, successor.revision, tuple(successor.tasks))
        with pytest.raises(OperationRevoked, match="endpoint"):
            await capability.forward(call_id=successor.call_id, destination="desk")
        assert before == (successor.control, successor.executor, successor.revision, tuple(successor.tasks))
        assert not lab.acquisition.entered.is_set()
    finally:
        entry.sip = original
        await replacement.shutdown()
