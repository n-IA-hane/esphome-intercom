#!/usr/bin/env python3
"""Executable lifecycle contract for the explicit PBX call session."""

from __future__ import annotations

from tests.terminal_test_inputs import legacy_intent_from

import asyncio
import importlib.util
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _load_module(name: str):
    if "custom_components" not in sys.modules:
        root_pkg = types.ModuleType("custom_components")
        root_pkg.__path__ = [str(ROOT / "custom_components")]
        sys.modules["custom_components"] = root_pkg
    if PKG_NAME not in sys.modules:
        pkg = types.ModuleType(PKG_NAME)
        pkg.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = pkg
    full_name = f"{PKG_NAME}.{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(full_name, PKG_DIR.joinpath(*name.split(".")).with_suffix(".py"))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {full_name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


_load_module("drivers.sip.session_cleanup")
endpoint_session = _load_module('pbx.call.session')


class EndpointCallSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_control_handoff_revokes_previous_authority_and_rollback_restores_it(self):
        session = endpoint_session.CallSession("control", 1)
        session.describe_owner("bridge")
        original = session.control
        first_application = types.SimpleNamespace(session=session)
        with self.assertRaisesRegex(RuntimeError, "publication failed"):
            with endpoint_session.SessionHandoff(None, session):
                session.describe_owner("parking")
                session.control.bind_application(first_application)
                failed = session.control
                self.assertIs(failed.application, first_application)
                with self.assertRaisesRegex(RuntimeError, "control changed"):
                    original.require_current()
                raise RuntimeError("publication failed")
        self.assertIs(session.control, original)
        original.require_current()
        with self.assertRaisesRegex(RuntimeError, "control changed"):
            failed.require_current()

    async def test_same_application_kind_does_not_reuse_previous_authority(self):
        session = endpoint_session.CallSession("control", 1)
        session.describe_owner("automation")
        first, second = (types.SimpleNamespace(session=session) for _ in range(2))
        session.control.bind_application(first)
        original = session.control
        session.control.bind_application(second)
        self.assertIs(session.control.application, second)
        with self.assertRaisesRegex(RuntimeError, "control changed"):
            original.require_application(first)

    async def test_control_cannot_restore_another_call_or_bind_its_application(self):
        first = endpoint_session.CallSession("first", 1)
        second = endpoint_session.CallSession("second", 1)
        with self.assertRaisesRegex(RuntimeError, "another call"):
            first.restore_control(second.control)
        with self.assertRaisesRegex(RuntimeError, "another call"):
            first.control.bind_application(types.SimpleNamespace(session=second))

    async def test_eager_factory_cannot_run_before_session_owns_task(self):
        session = endpoint_session.CallSession("eager", 1)
        loop = asyncio.get_running_loop()
        previous = loop.get_task_factory()
        seen = []
        async def fail_immediately():
            seen.append(asyncio.current_task() in session.tasks)
            raise ValueError("synchronous failure")
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            task = session.create_task(fail_immediately(), name="fast-failure")
            before_yield = list(seen)
            with self.assertRaisesRegex(ValueError, "synchronous failure"):
                await task
        finally:
            loop.set_task_factory(previous)
        self.assertEqual(before_yield, [])
        self.assertEqual(seen, [True])

    async def test_cleanup_dependency_includes_an_owned_tasks_helper_child(self):
        session = endpoint_session.CallSession("indirect", 1)
        seen = []
        async def helper():
            session.start_termination(legacy_intent_from(endpoint_session.TerminationIntent, "local_hangup"))
            seen.append(session.cleanup_waits_for(asyncio.current_task()))
        async def parent():
            await asyncio.shield(asyncio.create_task(helper()))
        task = session.create_task(parent(), name="parent")
        await session.terminated.wait()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(seen, [True])

    async def test_terminal_signaling_precedes_resource_cleanup_once(self) -> None:
        events: list[str] = []

        class PreparedSignal:
            def __init__(self, owner, intent):
                self.owner, self.intent = owner, intent

            def validate(self, owner):
                assert owner is self.owner and owner.live

            async def run(self):
                assert not self.owner.live
                events.append(f"signal:{self.owner.call_id}:{self.intent.reason}")

        def prepare(owner, intent):
            assert owner.live
            return PreparedSignal(owner, intent)

        session = endpoint_session.CallSession(
            "call-1",
            1,
            termination_preparer=prepare,
        )
        session.add_resource(
            "relay",
            object(),
            lambda reason: events.append(f"relay:{reason}"),
        )

        first = session.start_termination(
            legacy_intent_from(endpoint_session.TerminationIntent, "local_hangup")
        )
        second = session.start_termination(
            legacy_intent_from(endpoint_session.TerminationIntent, "duplicate")
        )
        self.assertIs(first, second)
        await first

        self.assertEqual(
            events,
            ["signal:call-1:local_hangup", "relay:local_hangup"],
        )

    async def test_termination_intent_derives_one_public_state_policy(self) -> None:
        self.assertEqual(
            legacy_intent_from(endpoint_session.TerminationIntent, "remote_hangup").state,
            "idle",
        )
        self.assertEqual(
            legacy_intent_from(endpoint_session.TerminationIntent, "busy").state,
            "busy",
        )
        self.assertEqual(
            legacy_intent_from(endpoint_session.TerminationIntent, "protocol_error").state,
            "transport_unreachable",
        )

    async def test_termination_claim_precedes_legacy_handoff_and_cleanup(self) -> None:
        events: list[str] = []
        session = endpoint_session.CallSession("call-1", 1)
        session.add_resource(
            "relay",
            object(),
            lambda reason: events.append(f"relay:{reason}"),
            stage=endpoint_session.CleanupStage.MEDIA,
        )
        revision = session.revision

        self.assertTrue(
            session.claim_termination(
                legacy_intent_from(endpoint_session.TerminationIntent, "remote_hangup")
            )
        )
        self.assertEqual(session.revision, revision + 1)
        self.assertFalse(
            session.claim_termination(legacy_intent_from(endpoint_session.TerminationIntent, "duplicate"))
        )
        self.assertEqual(session.revision, revision + 1)
        self.assertIs(session.phase, endpoint_session.SessionPhase.TERMINATING)
        self.assertEqual(session.terminal_reason, "remote_hangup")
        self.assertEqual(events, [])

        result = await session.start_termination(
            legacy_intent_from(endpoint_session.TerminationIntent, "duplicate")
        )

        self.assertEqual(result.reason, "remote_hangup")
        self.assertEqual(events, ["relay:remote_hangup"])
        self.assertEqual(session.revision, revision + 1)

    async def test_start_termination_is_synchronous_before_cleanup_runs(self) -> None:
        gate = asyncio.Event()
        session = endpoint_session.CallSession("call-1", 1)
        session.add_resource("blocked", object(), lambda _reason: gate.wait())

        cleanup = session.start_termination(
            legacy_intent_from(endpoint_session.TerminationIntent, "cancelled")
        )

        self.assertIs(session.phase, endpoint_session.SessionPhase.TERMINATING)
        self.assertEqual(session.terminal_reason, "cancelled")
        self.assertTrue(session.termination_started.is_set())
        self.assertFalse(cleanup.done())
        gate.set()
        await cleanup

    async def test_public_idle_is_published_only_after_cleanup_barrier(self) -> None:
        gate = asyncio.Event()
        session = endpoint_session.CallSession(
            "call-1",
            1,
            phase=endpoint_session.SessionPhase.ESTABLISHED,
        )
        session.apply_observation("in_call", endpoint_session.SessionPhase.ESTABLISHED)
        session.add_resource("blocked", object(), lambda _reason: gate.wait())

        cleanup = session.start_termination(
            legacy_intent_from(endpoint_session.TerminationIntent, "local_hangup", initiator=endpoint_session.TerminationInitiator.LOCAL_USER)
        )
        await asyncio.sleep(0)

        self.assertEqual(session.state, "in_call")
        self.assertIs(session.phase, endpoint_session.SessionPhase.TERMINATING)
        gate.set()
        await cleanup
        self.assertEqual(session.state, "idle")
        self.assertIs(session.phase, endpoint_session.SessionPhase.TERMINATED)

    async def test_terminal_projection_failure_cannot_break_cleanup_barrier(self) -> None:
        events: list[str] = []

        def retire(_session, _result) -> None:
            events.append("retired")

        async def broken_projection(_session, _intent) -> None:
            events.append("project")
            raise RuntimeError("projection failed")

        session = endpoint_session.CallSession(
            "call-1",
            1,
            termination_observer=broken_projection,
            on_terminated=retire,
        )
        session.add_resource(
            "relay",
            object(),
            lambda reason: events.append(f"relay:{reason}"),
        )

        result = await session.terminate(
            legacy_intent_from(endpoint_session.TerminationIntent, "remote_hangup")
        )

        self.assertEqual(
            events,
            ["relay:remote_hangup", "retired", "project"],
        )
        self.assertTrue(session.terminated.is_set())
        self.assertEqual(result.errors, ("observer:RuntimeError",))

    async def test_teardown_order_is_media_legs_then_reservations(self) -> None:
        events: list[str] = []
        session = endpoint_session.CallSession("call-1", 1)
        session.add_resource(
            "reservation",
            object(),
            lambda reason: events.append(f"reservation:{reason}"),
            stage=endpoint_session.CleanupStage.RESERVATION,
        )
        session.add_leg(
            endpoint_session.CallLeg(
                "callee",
                endpoint_session.LegKind.SIP,
                closer=lambda reason: events.append(f"leg:{reason}"),
            )
        )
        session.add_resource(
            "relay",
            object(),
            lambda reason: events.append(f"relay:{reason}"),
            stage=endpoint_session.CleanupStage.MEDIA,
        )

        result = await session.terminate(
            legacy_intent_from(endpoint_session.TerminationIntent, "cancelled")
        )

        self.assertEqual(
            events,
            ["relay:cancelled", "leg:cancelled", "reservation:cancelled"],
        )
        self.assertEqual(result.closed_legs, ("callee",))
        self.assertEqual(result.closed_resources, ("relay", "reservation"))
        self.assertEqual(session.phase, endpoint_session.SessionPhase.TERMINATED)

    async def test_terminate_is_idempotent_for_concurrent_observers(self) -> None:
        calls = 0
        entered = asyncio.Event()
        release = asyncio.Event()

        async def close(_reason: str) -> None:
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()

        session = endpoint_session.CallSession("call-1", 1)
        session.add_leg(
            endpoint_session.CallLeg(
                "callee", endpoint_session.LegKind.SIP, closer=close
            )
        )
        first = asyncio.create_task(
            session.terminate(legacy_intent_from(endpoint_session.TerminationIntent, "remote_hangup"))
        )
        await entered.wait()
        second = asyncio.create_task(
            session.terminate(legacy_intent_from(endpoint_session.TerminationIntent, "duplicate"))
        )
        release.set()

        first_result, second_result = await asyncio.gather(first, second)

        self.assertIs(first_result, second_result)
        self.assertEqual(first_result.reason, "remote_hangup")
        self.assertEqual(calls, 1)

    async def test_repeated_caller_cancellation_cannot_break_cleanup(self) -> None:
        entered = asyncio.Event()
        release = asyncio.Event()
        finished = asyncio.Event()

        async def close(_reason: str) -> None:
            entered.set()
            await release.wait()
            finished.set()

        session = endpoint_session.CallSession("call-1", 1)
        session.add_resource(
            "relay",
            object(),
            close,
            stage=endpoint_session.CleanupStage.MEDIA,
        )
        waiter = asyncio.create_task(
            session.terminate(legacy_intent_from(endpoint_session.TerminationIntent, "cancelled"))
        )
        await entered.wait()
        waiter.cancel()
        await asyncio.sleep(0)
        waiter.cancel()
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())

        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertTrue(finished.is_set())
        self.assertEqual(session.phase, endpoint_session.SessionPhase.TERMINATED)

    async def test_owned_tasks_are_cancelled_before_media_cleanup(self) -> None:
        events: list[str] = []
        started = asyncio.Event()

        async def watcher() -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("watcher.cancelled")
                raise

        session = endpoint_session.CallSession("call-1", 1)
        session.create_task(watcher(), name="watcher")
        session.add_resource(
            "relay",
            object(),
            lambda _reason: events.append("relay.closed"),
            stage=endpoint_session.CleanupStage.MEDIA,
        )
        await started.wait()

        await session.terminate(legacy_intent_from(endpoint_session.TerminationIntent, "local_hangup"))

        self.assertEqual(events, ["watcher.cancelled", "relay.closed"])

    async def test_cleanup_failure_does_not_skip_remaining_owners(self) -> None:
        events: list[str] = []

        async def broken(_reason: str) -> None:
            events.append("broken")
            raise OSError("boom")

        session = endpoint_session.CallSession("call-1", 1)
        session.add_resource(
            "broken",
            object(),
            broken,
            stage=endpoint_session.CleanupStage.MEDIA,
        )
        session.add_leg(
            endpoint_session.CallLeg(
                "callee",
                endpoint_session.LegKind.SIP,
                closer=lambda _reason: events.append("leg"),
            )
        )

        result = await session.terminate(
            legacy_intent_from(endpoint_session.TerminationIntent, "protocol_error")
        )

        self.assertEqual(events, ["broken", "leg"])
        self.assertEqual(result.errors, ("resource:broken:OSError",))

    async def test_leg_stage_resource_is_closed_with_the_leg_barrier(self) -> None:
        events: list[str] = []
        session = endpoint_session.CallSession("call-1", 1)
        session.add_resource(
            "leg-adjacent",
            object(),
            lambda reason: events.append(f"resource:{reason}"),
            stage=endpoint_session.CleanupStage.LEG,
        )

        result = await session.terminate(
            legacy_intent_from(endpoint_session.TerminationIntent, "remote_hangup")
        )

        self.assertEqual(events, ["resource:remote_hangup"])
        self.assertEqual(result.closed_resources, ("leg-adjacent",))

    async def test_terminal_adapter_can_transfer_before_cleanup_barrier(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        relay = object()
        session.add_resource("relay", relay, lambda _reason: None)

        self.assertTrue(
            session.claim_termination(
                legacy_intent_from(endpoint_session.TerminationIntent, "remote_hangup")
            )
        )
        transferred = session.release_resource("relay", value=relay)

        self.assertIs(transferred.value, relay)
        cleanup = session.start_termination(
            legacy_intent_from(endpoint_session.TerminationIntent, "remote_hangup")
        )
        with self.assertRaisesRegex(RuntimeError, "cleanup has started"):
            session.release_resource("relay")
        await cleanup

    def test_generation_token_rejects_stale_owner(self) -> None:
        session = endpoint_session.CallSession("call-1", 3)

        self.assertTrue(session.owns(endpoint_session.CallToken("call-1", 3)))
        self.assertFalse(session.owns(endpoint_session.CallToken("call-1", 2)))


if __name__ == "__main__":
    unittest.main()
