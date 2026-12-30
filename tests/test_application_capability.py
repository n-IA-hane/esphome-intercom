"""Application policies exercise ordinary imports and the real Call installer."""

import asyncio
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from custom_components.voip_stack.apps.queue.agent import QueueAgent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.operations import OperationRevoked
from tests.support.reference_applications import application_fixture, Gate, ReferenceApplicationHost


class States:
    def __init__(self):
        self.value, self.writes = "logged_out", []
    def read(self):
        return self.value
    def write(self, value):
        self.value = value
        self.writes.append(value)


@pytest.mark.asyncio
async def test_queue_agent_uses_real_application_answer_and_completion():
    registry, call, driver, host = application_fixture(kind="queue_agent")
    states = States()
    host.policy = QueueAgent(host.call, states, "login")
    try:
        await host.policy.run()
        await call.terminated.wait()
        assert states.writes == ["available"]
        assert driver.answers == driver.activations == 1
        assert call.termination_intent.reason is TerminalReason.COMPLETED
        assert host.close_calls == 1 and driver.port.closes == 1
        assert not host.call.current
        assert all(not hasattr(host.policy, name) for name in ("hass", "session", "driver", "registry"))
        assert all(not hasattr(host.call, name) for name in ("host", "session", "driver", "registry"))
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_answer", "preparation", "accepted_answer", "after_answer"])
async def test_application_cannot_complete_or_write_for_successor_same_call(when):
    registry, call, driver, host = application_fixture(kind="queue_agent")
    states = States()
    host.policy = QueueAgent(host.call, states, "pause")
    gate = Gate()
    task = None
    if when == "preparation":
        driver.prepare_gate = gate
    elif when == "accepted_answer":
        driver.answer_gate = gate
    try:
        if when == "after_answer":
            await host.call.answer()
        elif when != "before_answer":
            task = asyncio.create_task(host.policy.run())
            await gate.entered.wait()
        previous_receipt = host.commit_receipt
        successor = ReferenceApplicationHost(call, driver, kind="successor")
        generation, control = call.generation, call.control
        gate.release.set()
        if task is None:
            with pytest.raises(OperationRevoked):
                await host.policy.run()
        else:
            with pytest.raises((OperationRevoked, RuntimeError)):
                await task
        assert not host.call.finish(TerminationIntent(TerminalReason.APPLICATION_FAILED))
        assert not previous_receipt.current and successor.call.current
        assert call.live and call.generation == generation and call.control is control
        assert states.writes == [] and not call.termination_started.is_set()
        if when == "preparation":
            assert driver.preparations[0].rollbacks == 1
    finally:
        gate.release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["before", "after"])
async def test_failed_application_publication_restores_provisional_receipt(point):
    registry, call, driver, host = application_fixture()
    receipt, control = host.commit_receipt, call.control
    host.publication_error = point
    try:
        with pytest.raises(ValueError, match="publication rejected"):
            await host.call.answer()
        assert host.commit_receipt is receipt and call.control is control
        assert host.call.current and host.media is None
        assert registry.resource_for(call.call_id, "relay") is None
        assert driver.preparations[0].rollbacks == 1 and not driver.port.closed
        assert host.call.finish(TerminationIntent(TerminalReason.APPLICATION_FAILED))
        await call.terminated.wait()
    finally:
        await registry.shutdown()


def test_application_policies_and_installer_import_and_run_without_home_assistant():
    script = textwrap.dedent('''
        import asyncio, importlib.abc, sys
        class NoHost(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name == "homeassistant" or name.startswith("homeassistant.") or name == "custom_components.voip_stack.ha" or name.startswith("custom_components.voip_stack.ha."):
                    raise AssertionError("Policy attempted host import: " + name)
        sys.meta_path.insert(0, NoHost())
        from custom_components.voip_stack.apps.queue.agent import QueueAgent
        from custom_components.voip_stack.apps.voicemail import VoicemailDeposit
        from custom_components.voip_stack.apps.voicemail.menu import VoicemailMenu
        from custom_components.voip_stack.apps.automation import Automation
        from custom_components.voip_stack.apps.parking import Parking
        from custom_components.voip_stack.apps.queue import Queue
        from custom_components.voip_stack.apps.assist import Assist
        from custom_components.voip_stack.apps.paging import Paging
        from custom_components.voip_stack.apps.conference import Conference, ConferenceMember
        from tests.support.reference_applications import application_fixture
        class States:
            def read(self): return "paused"
            def write(self, state): assert state == "available"
        async def main():
            registry, call, driver, host = application_fixture(kind="queue_agent")
            host.policy = QueueAgent(host.call, States(), "pause")
            await host.policy.run()
            await call.terminated.wait()
            assert driver.answers == 1 and driver.port.closes == 1
            await registry.shutdown()
        asyncio.run(main())
        assert "tests.support.module_loader" not in sys.modules
        print("ordinary policy imports and application execution without HA")
    ''')
    result = subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "without HA" in result.stdout


@pytest.mark.asyncio
async def test_capability_facts_cannot_redirect_its_authority():
    registry, call, _driver, host = application_fixture()
    try:
        with pytest.raises(AttributeError):
            host.call.facts = None
        assert host.call.current and registry.get_session(call.call_id) is call
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_same_host_and_control_cannot_renew_an_old_route_capability():
    from custom_components.voip_stack.pbx.application import ApplicationCall
    from custom_components.voip_stack.pbx.call.application_receipt import ApplicationCommitReceipt
    registry, call, _driver, host = application_fixture()
    old, control = host.call, call.control
    try:
        route = control.admit_route()
        host.commit_receipt = ApplicationCommitReceipt.capture(call, host)
        successor = ApplicationCall(host)
        route.finish()
        assert call.control is control and successor.current
        assert not old.current
        with pytest.raises(OperationRevoked):
            await old.wait_current()
        assert not old.finish(TerminationIntent(TerminalReason.APPLICATION_FAILED))
        assert call.live and not call.termination_started.is_set()
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_owner", [False, True])
async def test_suspended_capability_waits_exact_forward_without_renewing_successor(replace_owner):
    registry, call, driver, host = application_fixture()
    release, entered = asyncio.Event(), asyncio.Event()
    waiting = None
    try:
        await host.call.answer()
        media, receipt = host.media, host.commit_receipt
        route = call.control.admit_route()
        async def forward():
            entered.set()
            try:
                await release.wait()
            finally:
                route.finish()
        worker = call.create_task(forward(), name="forward")
        await entered.wait()
        waiting = asyncio.create_task(host.call.wait_current())
        await asyncio.sleep(0)
        assert not waiting.done() and not host.call.current
        if replace_owner:
            successor = ReferenceApplicationHost(call, driver, kind="successor")
        release.set()
        await worker
        if replace_owner:
            with pytest.raises(OperationRevoked):
                await waiting
            assert successor.call.current and not host.call.current
        else:
            await waiting
            assert host.call.current and host.commit_receipt is receipt
        assert host.media is media and not media.closed.is_set()
        assert call.live and not call.termination_started.is_set()
    finally:
        release.set()
        if waiting is not None:
            await asyncio.gather(waiting, return_exceptions=True)
        await registry.shutdown()


class PipelinePort:
    """Only controlled provider I/O; no Call or routing decisions in the fake."""

    available = True

    def __init__(self):
        self.operations = []
        self.gate = None
        self.failure = None
        self.turns = 0

    def open(self):
        from contextlib import nullcontext
        self.operations.append("open")
        return nullcontext()

    async def opening(self):
        self.operations.append("opening")

    async def listen(self):
        self.operations.append("listen")
        if self.gate is not None:
            await self.gate.wait()
        if self.failure is not None:
            raise self.failure
        self.turns += 1
        return self.turns < 2

    async def drain(self):
        self.operations.append("drain")


@pytest.mark.asyncio
@pytest.mark.parametrize("speak_first", [False, True])
async def test_assist_policy_sequences_native_turns_then_completes_its_receipt(speak_first):
    from custom_components.voip_stack.apps.assist import Assist
    registry, call, _driver, host = application_fixture(kind="assist")
    pipeline = PipelinePort()
    host.policy = Assist(host.call, pipeline, speak_first=speak_first)
    try:
        await host.call.answer()
        await host.policy.run()
        await call.terminated.wait()
        assert pipeline.operations == ["open", *(["opening", "drain"] if speak_first else []),
            "listen", "drain", "listen"]
        assert call.termination_intent.detail == "pipeline_complete"
        assert host.close_calls == 1
        assert all(not hasattr(host.policy, name) for name in ("hass", "session", "registry", "media", "driver"))
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("late_error", [False, True])
async def test_assist_late_turn_cannot_complete_or_drain_a_successor(late_error):
    from custom_components.voip_stack.apps.assist import Assist
    registry, call, driver, host = application_fixture(kind="assist")
    pipeline = PipelinePort()
    pipeline.gate = Gate()
    pipeline.failure = ValueError("late provider failure") if late_error else None
    host.policy = Assist(host.call, pipeline)
    task = None
    try:
        await host.call.answer()
        task = asyncio.create_task(host.policy.run())
        await pipeline.gate.entered.wait()
        successor = ReferenceApplicationHost(call, driver, kind="successor")
        control, generation = call.control, call.generation
        pipeline.gate.release.set()
        await task
        assert pipeline.operations == ["open", "listen"]
        assert call.live and not call.termination_started.is_set()
        assert call.control is control and call.generation == generation
        assert successor.call.current and not host.call.current
    finally:
        pipeline.gate.release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await registry.shutdown()


class AutomationServices:
    @staticmethod
    def execution_controls(_controller):
        return False


@pytest.mark.asyncio
async def test_automation_playback_and_idle_use_real_attachment_and_owned_clock():
    from custom_components.voip_stack.apps.automation import Automation, AutomationAction, AutomationSettings
    from tests.support.virtual_clock import VirtualClock
    clock = VirtualClock()
    registry, call, driver, host = application_fixture(kind="automation", clock=clock)
    policy = host.policy = Automation(host.call, AutomationServices(), AutomationSettings(10))
    async def frames():
        yield b"\x01\x00" * 320
    try:
        await policy.play(AutomationAction("play", "controller", call.generation), frames, timeout=30)
        assert driver.answers == 1 and host.media.transmitted == [b"\x01\x00" * 320]
        assert host.media.output == []
        assert policy.controller == "controller" and policy.operation is None and not policy.lock.locked()
        assert policy.deadline is not None and not policy.deadline.closed
        clock.advance(10)
        await call.terminated.wait()
        assert call.termination_intent.reason is TerminalReason.TIMEOUT
        assert driver.port.closes == 1 and not clock.pending
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_automation_stale_playback_cannot_flush_or_terminate_successor():
    from custom_components.voip_stack.apps.automation import Automation, AutomationAction, AutomationSettings
    from custom_components.voip_stack.pbx.application import ApplicationRejected
    registry, call, driver, host = application_fixture(kind="automation")
    policy = host.policy = Automation(host.call, AutomationServices(), AutomationSettings(10))
    gate = Gate()
    async def frames():
        yield b"old"
        await gate.wait()
        yield b"late"
    action = AutomationAction("play", "controller", call.generation)
    task = asyncio.create_task(policy.play(action, frames, timeout=None))
    try:
        await gate.entered.wait()
        with pytest.raises(ApplicationRejected, match="already running"):
            await policy.run_operation(action, lambda: asyncio.sleep(0), timeout=None)
        successor = ReferenceApplicationHost(call, driver, kind="successor")
        gate.release.set()
        with pytest.raises(OperationRevoked):
            await task
        assert successor.call.current and call.live and not call.termination_started.is_set()
        assert host.media.output == [b"old"]
        assert policy.operation is None and not policy.lock.locked() and policy.deadline is None
    finally:
        gate.release.set()
        await asyncio.gather(task, return_exceptions=True)
        await registry.shutdown()


@pytest.mark.asyncio
async def test_superseded_automation_deadline_cannot_end_same_generation():
    from custom_components.voip_stack.apps.automation import Automation, AutomationSettings
    from tests.support.virtual_clock import VirtualClock
    clock = VirtualClock()
    registry, call, driver, host = application_fixture(kind="automation", clock=clock)
    policy = host.policy = Automation(host.call, AutomationServices(), AutomationSettings(10))
    try:
        policy.arm_deadline()
        successor = ReferenceApplicationHost(call, driver, kind="successor")
        clock.advance(10)
        await asyncio.sleep(0)
        assert successor.call.current and call.live and not call.termination_started.is_set()
    finally:
        await registry.shutdown()


class ParkingServices:
    slot = "701"
    def __init__(self):
        self.armed, self.released = [], 0
    def audio(self, reference):
        raise AssertionError(f"Empty hold configuration requested content: {reference}")
    def arm_return(self, timeout):
        self.armed.append(timeout)
    def release(self):
        self.released += 1
    def return_target(self):
        return "", None


@pytest.mark.asyncio
async def test_parking_policy_answers_records_and_expires_through_real_call():
    from custom_components.voip_stack.apps.parking import Parking, ParkingSettings
    from custom_components.voip_stack.pbx.call.activity import CallActivityKind
    registry, call, driver, host = application_fixture(kind="parking", events=(CallActivityKind.PARKED,))
    services = ParkingServices()
    policy = host.policy = Parking(host.call, services, ParkingSettings(15))
    try:
        await policy.run()
        assert services.armed == [15] and driver.answers == 1
        await policy.return_call(None)
        await call.terminated.wait()
        assert call.termination_intent.reason is TerminalReason.TIMEOUT
        assert services.released == 1 and driver.port.closes == 1
    finally:
        await registry.shutdown()


class QueueServices:
    def audio(self, reference):
        raise AssertionError(f"Empty hold configuration requested content: {reference}")
    def audio_unavailable(self, error):
        raise AssertionError("Empty hold configuration produced an audio failure") from error
    def __init__(self, *, gate=None):
        self.gate, self.exits, self.finished, self.released = gate, [], 0, 0
    async def wait_entry(self):
        pass
    def snapshot(self):
        from custom_components.voip_stack.apps.queue import QueueSnapshot
        from custom_components.voip_stack.apps.queue.policy import QueuePolicy
        policy = QueuePolicy(max_wait=30, no_agent_wait=0, retry_delay=1, wrap_up=0)
        return QueueSnapshot(policy, "Support", True, False, 0, 30, self.gate is not None)
    def claim_turn(self):
        return ("agent",)
    async def ring(self, members, **_settings):
        assert members == ("agent",)
        await self.gate.wait()
    def release_attempt(self):
        self.released += 1
    def record_exit(self, reason, destination):
        self.exits.append((reason, destination))
    def finish(self, _reason=None):
        self.finished += 1


@pytest.mark.asyncio
async def test_queue_no_agent_policy_records_outcome_then_ends_its_call():
    from custom_components.voip_stack.apps.queue import Queue
    registry, call, driver, host = application_fixture(kind="queue")
    services = QueueServices()
    policy = host.policy = Queue(host.call, services)
    try:
        await policy.run()
        await call.terminated.wait()
        assert services.exits == [("queue_no_agents", "")]
        assert call.termination_intent.reason is TerminalReason.UNAVAILABLE
        assert driver.answers == driver.port.closes == 1
    finally:
        await registry.shutdown()


@pytest.mark.asyncio
async def test_queue_late_attempt_only_releases_its_ticket_after_successor():
    from custom_components.voip_stack.apps.queue import Queue
    registry, call, driver, host = application_fixture(kind="queue")
    gate = Gate()
    services = QueueServices(gate=gate)
    policy = host.policy = Queue(host.call, services)
    task = asyncio.create_task(policy.run())
    try:
        await gate.entered.wait()
        successor = ReferenceApplicationHost(call, driver, kind="successor")
        gate.release.set()
        await task
        assert services.released == 1 and services.exits == []
        assert successor.call.current and call.live and not call.termination_started.is_set()
    finally:
        gate.release.set()
        await asyncio.gather(task, return_exceptions=True)
        await registry.shutdown()
