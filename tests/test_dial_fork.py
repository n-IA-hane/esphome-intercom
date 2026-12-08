#!/usr/bin/env python3
"""Behavioral tests for the shared PBX outbound fork."""

from __future__ import annotations

from tests.terminal_test_inputs import legacy_intent_from

import asyncio
from dataclasses import replace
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
dial_fork = _load_module("pbx.dial.dial_fork")


answer_gate = _load_module("pbx.dial.answer_gate")
sip_results = _load_module("drivers.sip.dial_result")


class FakeCandidate:
    def __init__(
        self,
        candidate_id: str,
        outcome,
        *,
        tier: int = 0,
        order: int = 0,
        dial_gate: asyncio.Event | None = None,
        close_gate: asyncio.Event | None = None,
    ) -> None:
        self.candidate_id = candidate_id
        self.outcome = outcome
        self.dial_gate = dial_gate
        self.close_gate = close_gate
        self.close_started = asyncio.Event()
        self.closes: list[object] = []
        self.candidate = dial_fork.DialCandidate(
            candidate_id,
            self.dial,
            self.close,
            tier=tier,
            order=order,
        )

    async def dial(self):
        if self.dial_gate is not None:
            await self.dial_gate.wait()
        return self.outcome

    async def close(self, mode) -> None:
        self.closes.append(mode)
        self.close_started.set()
        if self.close_gate is not None:
            await self.close_gate.wait()


class DialForkControllerTest(unittest.IsolatedAsyncioTestCase):
    async def test_adoption_exception_retains_cause_and_detail_for_each_launch_policy(self):
        for strategy in dial_fork.ForkStrategy:
            with self.subTest(strategy=strategy):
                session = endpoint_session.CallSession("admission-fault", 1)
                branch = FakeCandidate("ready", dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED))

                async def fail_commit():
                    raise RuntimeError("injected topology publication failure")

                candidate = replace(branch.candidate, adopt=fail_commit)
                result = await dial_fork.DialForkController(session, (candidate,),
                    strategy=strategy, step_timeout=1).run(lambda *_: True)
                self.assertIsNone(result.winner)
                self.assertIs(result.outcome.disposition, dial_fork.DialDisposition.PROTOCOL_ERROR)
                self.assertIs(result.outcome.terminal_reason, dial_fork.TerminalReason.PROTOCOL_ERROR)
                from custom_components.voip_stack.drivers.sip.outcomes import forward_failure_response
                from custom_components.voip_stack.pbx.call.termination import TerminationIntent
                self.assertIsNone(sip_results.dial_response(result.outcome))
                self.assertEqual(forward_failure_response(
                    TerminationIntent(result.outcome.terminal_reason), result.outcome).status, 500)
                self.assertEqual(result.outcome.detail, "injected topology publication failure")
                self.assertTrue(branch.closes)
                self.assertTrue(session.live)
                self.assertFalse(session.answer_committed)

    async def test_failed_adoption_keeps_next_answer_available_for_each_launch_policy(self):
        for strategy in dial_fork.ForkStrategy:
            with self.subTest(strategy=strategy):
                session = endpoint_session.CallSession("admission-retry", 1)
                answer = dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED)
                failed, next_answer = FakeCandidate("first", answer), FakeCandidate("second", answer, order=1)
                accepted = []

                async def fail_commit():
                    raise RuntimeError("the first account lost admission")

                candidate = replace(failed.candidate, adopt=fail_commit)
                result = await dial_fork.DialForkController(session,
                    (candidate, next_answer.candidate), strategy=strategy, step_timeout=1).run(
                        lambda winner, _outcome: not accepted.append(winner.candidate_id))
                self.assertIs(result.winner, next_answer.candidate)
                self.assertEqual(accepted, ["second"])
                self.assertTrue(failed.closes)
                self.assertFalse(next_answer.closes)

    async def test_retain_all_keeps_both_answers_and_closes_only_failed_branches(self):
        session = endpoint_session.CallSession("page", 1)
        first = FakeCandidate("first", dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED))
        second = FakeCandidate("second", dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED))
        busy = FakeCandidate("busy", dial_fork.DialOutcome(dial_fork.DialDisposition.BUSY))
        result = await dial_fork.DialForkController(session, (first.candidate, second.candidate, busy.candidate), step_timeout=15).run_all(lambda *_: True)
        self.assertEqual(result.answered, (first.candidate, second.candidate))
        self.assertFalse(first.closes)
        self.assertFalse(second.closes)
        self.assertEqual(busy.closes, [dial_fork.LegCloseMode.CANCEL_OR_BYE])

    async def test_retain_all_cancellation_closes_accepted_and_pending_branches(self):
        session = endpoint_session.CallSession("page", 1)
        first = FakeCandidate("first", dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED))
        pending = FakeCandidate("pending", dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED), dial_gate=asyncio.Event())
        accepted = asyncio.Event()
        def commit(*_args):
            accepted.set()
            return True
        task = asyncio.create_task(dial_fork.DialForkController(session, (first.candidate, pending.candidate), step_timeout=15).run_all(commit))
        await asyncio.wait_for(accepted.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(first.closes, [dial_fork.LegCloseMode.CANCEL_OR_BYE])
        self.assertEqual(pending.closes, [dial_fork.LegCloseMode.CANCEL_OR_BYE])

    async def test_failed_external_commit_keeps_original_branch_running(self):
        session = endpoint_session.CallSession("call", 1)
        ready = asyncio.Event()
        original = FakeCandidate("original", dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED), dial_gate=ready)
        gate = answer_gate.ForkAnswerGate()
        external = dial_fork.DialCandidate("pickup", gate.dial, gate.reject, control=True, confirm=gate.confirm)
        runner = asyncio.create_task(dial_fork.DialForkController(session, (original.candidate, external), step_timeout=15).run(lambda *_: True))
        answer = gate.submit("picker")
        try:
            self.assertTrue(await asyncio.wait_for(answer.selected, 1))
            self.assertEqual(original.closes, [])
            answer.finish(False)
            ready.set()
            result = await asyncio.wait_for(runner, 1)
            self.assertIs(result.winner, original.candidate)
            self.assertEqual(original.closes, [])
        finally:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
            await gate.close()

    async def test_rearmed_pickup_closes_its_own_ticket_when_source_cancels(self):
        session = endpoint_session.CallSession("rearmed-pickup", 1)
        original = FakeCandidate("original", dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED),
                                 dial_gate=asyncio.Event())
        gate = answer_gate.ForkAnswerGate()
        external = dial_fork.DialCandidate("pickup", gate.dial, gate.reject, control=True, confirm=gate.confirm)
        controller = dial_fork.DialForkController(session, (original.candidate, external), step_timeout=15)
        worker = asyncio.create_task(controller.run(lambda *_: True))
        try:
            async with asyncio.timeout(1):
                first = gate.submit("first-picker")
                self.assertTrue(await first.selected)
                first.finish(False)
                second = gate.submit("second-picker")
                self.assertTrue(await second.selected)
                worker.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await worker
                self.assertFalse(await second.committed)
                self.assertFalse(await second.settled)
                self.assertEqual(original.closes, [dial_fork.LegCloseMode.CANCEL_OR_BYE])
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await gate.close()

    async def test_two_ready_external_answers_keep_second_after_first_loses_admission(self):
        session = endpoint_session.CallSession("two-ready-pickups", 1)
        first = answer_gate.ForkAnswerGate()
        second = answer_gate.ForkAnswerGate()
        offers = tuple(
            dial_fork.DialCandidate(name, gate.dial, gate.reject, control=True, confirm=gate.confirm)
            for name, gate in (("first", first), ("second", second))
        )
        first_ticket = first.submit("one")
        second_ticket = second.submit("two")
        published = []

        def commit(candidate, _outcome):
            published.append(candidate.candidate_id)
            return True

        worker = asyncio.create_task(dial_fork.DialForkController(session, offers).run(commit))
        try:
            async with asyncio.timeout(1):
                self.assertTrue(await first_ticket.selected)
                first_ticket.finish(False)
                self.assertTrue(await second_ticket.selected)
                second_ticket.finish(True)
                result = await worker
            self.assertIs(result.winner, offers[1])
            self.assertEqual(published, ["second"])
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
            await asyncio.gather(first.close(), second.close())

    async def test_cancellation_after_winner_commit_drains_external_pickup_waiter(self):
        session = endpoint_session.CallSession("committed-then-ended", 1)
        ready = asyncio.Event()
        pickup_started = asyncio.Event()
        pickup_tasks = []
        winner = FakeCandidate("answered", dial_fork.DialOutcome(
            dial_fork.DialDisposition.ANSWERED), dial_gate=ready)
        gate = answer_gate.ForkAnswerGate()

        async def await_pickup():
            pickup_tasks.append(asyncio.current_task())
            pickup_started.set()
            return await gate.dial()

        external = dial_fork.DialCandidate("external:pickup", await_pickup,
            gate.reject, control=True, confirm=gate.confirm, keeps_offer_open=False)

        def commit(_candidate, _outcome):
            # A Call can end as soon as its answer is published. Cancellation
            # lands at the controller's first finalization await, with the
            # external pickup branch still waiting on its mailbox.
            asyncio.current_task().cancel()
            return True

        runner = asyncio.create_task(dial_fork.DialForkController(session,
            (winner.candidate, external), overall_timeout=1).run(commit))
        try:
            await pickup_started.wait()
            ready.set()
            with self.assertRaises(asyncio.CancelledError):
                await runner
            self.assertEqual(len(pickup_tasks), 1)
            self.assertTrue(pickup_tasks[0].done(),
                "the retired Call must not retain an external pickup waiter")
            self.assertTrue(pickup_tasks[0].cancelled())
            self.assertEqual(winner.closes, [])
        finally:
            for task in pickup_tasks:
                task.cancel()
            await asyncio.gather(*pickup_tasks, return_exceptions=True)
            await gate.close()

    async def test_all_dnd_preserves_dnd_instead_of_unreachable(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        first = FakeCandidate(
            "first",
            dial_fork.DialOutcome(dial_fork.DialDisposition.DND),
        )
        second = FakeCandidate(
            "second",
            dial_fork.DialOutcome(dial_fork.DialDisposition.DND),
            order=1,
        )

        result = await dial_fork.DialForkController(
            session,
            (first.candidate, second.candidate),
            step_timeout=15,
        ).run(lambda _candidate, _outcome: True)

        self.assertIs(result.outcome.disposition, dial_fork.DialDisposition.DND)
        self.assertIsNone(sip_results.dial_response(result.outcome))
        self.assertIs(result.outcome.terminal_reason, dial_fork.TerminalReason.DND)

    async def test_dnd_member_does_not_block_available_group_winner(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        dnd = FakeCandidate(
            "dnd",
            dial_fork.DialOutcome(dial_fork.DialDisposition.DND),
        )
        available = FakeCandidate(
            "available",
            dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED),
            order=1,
        )

        result = await dial_fork.DialForkController(
            session,
            (dnd.candidate, available.candidate),
            step_timeout=15,
        ).run(lambda _candidate, _outcome: True)

        self.assertIs(result.winner, available.candidate)

    async def test_busy_takes_precedence_over_dnd_for_failed_group(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        dnd = FakeCandidate(
            "dnd",
            dial_fork.DialOutcome(dial_fork.DialDisposition.DND),
        )
        busy = FakeCandidate(
            "busy",
            dial_fork.DialOutcome(dial_fork.DialDisposition.BUSY),
            order=1,
        )

        result = await dial_fork.DialForkController(
            session,
            (dnd.candidate, busy.candidate),
            step_timeout=15,
        ).run(lambda _candidate, _outcome: True)

        self.assertIs(result.outcome.disposition, dial_fork.DialDisposition.BUSY)

    async def test_parallel_first_answer_wins_and_losers_cancel(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        answer = dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED)
        busy = dial_fork.DialOutcome(dial_fork.DialDisposition.BUSY)
        winner = FakeCandidate("winner", answer, order=0)
        loser = FakeCandidate("loser", busy, order=1)
        committed: list[str] = []

        result = await dial_fork.DialForkController(
            session,
            (winner.candidate, loser.candidate),
            step_timeout=15,
        ).run(lambda candidate, _outcome: not committed.append(candidate.candidate_id))

        self.assertIs(result.winner, winner.candidate)
        self.assertEqual(committed, ["winner"])
        self.assertEqual(loser.closes, [dial_fork.LegCloseMode.ANSWERED_ELSEWHERE])
        self.assertEqual(winner.closes, [])

    async def test_simultaneous_answers_use_configured_order(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        answer = dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED)
        second = FakeCandidate("second", answer, order=2)
        first = FakeCandidate("first", answer, order=1)

        result = await dial_fork.DialForkController(
            session,
            (second.candidate, first.candidate),
            step_timeout=15,
        ).run(lambda _candidate, _outcome: True)

        self.assertEqual(result.winner.candidate_id, "first")

    async def test_source_cancel_wins_over_simultaneous_answer(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        answer = FakeCandidate(
            "answer",
            dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED),
            order=0,
        )
        source_cancel = FakeCandidate(
            "source-control",
            dial_fork.DialOutcome(
                dial_fork.DialDisposition.SOURCE_CANCELLED,
            ),
            order=1,
        )

        result = await dial_fork.DialForkController(
            session,
            (answer.candidate, source_cancel.candidate),
            step_timeout=15,
        ).run(lambda _candidate, _outcome: True)

        self.assertIsNone(result.winner)
        self.assertIs(
            result.outcome.disposition,
            dial_fork.DialDisposition.SOURCE_CANCELLED,
        )
        self.assertEqual(
            answer.closes,
            [dial_fork.LegCloseMode.CANCEL_OR_BYE],
        )

    async def test_reroute_is_a_control_result_not_a_dial_failure(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        reroute = FakeCandidate(
            "route-control",
            dial_fork.DialOutcome(dial_fork.DialDisposition.REROUTE),
        )

        result = await dial_fork.DialForkController(
            session,
            (reroute.candidate,),
            step_timeout=15,
        ).run(lambda _candidate, _outcome: True)

        self.assertIsNone(result.winner)
        self.assertIs(
            result.outcome.disposition,
            dial_fork.DialDisposition.REROUTE,
        )

    async def test_control_waiter_does_not_block_sequential_branches(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        events: list[str] = []
        control_gate = asyncio.Event()

        async def dial(candidate_id: str, disposition):
            events.append(candidate_id)
            return dial_fork.DialOutcome(disposition)

        async def wait_control():
            await control_gate.wait()
            return dial_fork.DialOutcome(dial_fork.DialDisposition.SOURCE_CANCELLED)

        async def close(_mode) -> None:
            return None

        candidates = (
            dial_fork.DialCandidate(
                "first",
                lambda: dial("first", dial_fork.DialDisposition.BUSY),
                close,
                order=0,
            ),
            dial_fork.DialCandidate(
                "second",
                lambda: dial("second", dial_fork.DialDisposition.ANSWERED),
                close,
                order=1,
            ),
            dial_fork.DialCandidate(
                "control",
                wait_control,
                close,
                order=-1,
                control=True,
            ),
        )

        result = await dial_fork.DialForkController(
            session,
            candidates,
            strategy=dial_fork.ForkStrategy.SEQUENTIAL,
            step_timeout=15,
        ).run(lambda _candidate, _outcome: True)

        self.assertEqual(events, ["first", "second"])
        self.assertEqual(result.winner.candidate_id, "second")

    async def test_answered_control_wins_over_pending_media_branch(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        branch_started = asyncio.Event()
        keep_branch_pending = asyncio.Event()
        closed: list[tuple[str, object]] = []
        committed: list[str] = []

        async def dial_branch():
            branch_started.set()
            await keep_branch_pending.wait()
            return dial_fork.DialOutcome(dial_fork.DialDisposition.BUSY)

        async def answer_browser():
            await branch_started.wait()
            return dial_fork.DialOutcome(
                dial_fork.DialDisposition.ANSWERED,
            )

        async def close(candidate_id: str, mode) -> None:
            closed.append((candidate_id, mode))

        branch = dial_fork.DialCandidate(
            "sip-branch",
            dial_branch,
            lambda mode: close("sip-branch", mode),
        )
        browser = dial_fork.DialCandidate(
            "browser-control",
            answer_browser,
            lambda mode: close("browser-control", mode),
            order=-1,
            control=True,
        )

        result = await dial_fork.DialForkController(
            session,
            (branch, browser),
            step_timeout=15,
        ).run(lambda candidate, _outcome: not committed.append(candidate.candidate_id))

        self.assertIs(result.winner, browser)
        self.assertEqual(committed, ["browser-control"])
        self.assertIn(
            ("sip-branch", dial_fork.LegCloseMode.CANCEL_OR_BYE),
            closed,
        )
        self.assertNotIn(
            ("browser-control", dial_fork.LegCloseMode.CLOSE),
            closed,
        )

    async def test_route_observers_do_not_keep_an_exhausted_unlimited_offer_open(self) -> None:
        session = endpoint_session.CallSession("exhausted-offer", 1)
        failed = FakeCandidate("failed", dial_fork.DialOutcome(dial_fork.DialDisposition.PROTOCOL_ERROR))
        waiting = asyncio.Event()
        drained = asyncio.Event()
        closed = []

        async def watch_route():
            waiting.set()
            try:
                await asyncio.Future()
            finally:
                drained.set()

        async def close_route(mode):
            closed.append(mode)

        observer = dial_fork.DialCandidate("route-observer", watch_route, close_route,
            control=True, keeps_offer_open=False)
        result = await asyncio.wait_for(dial_fork.DialForkController(session,
            (failed.candidate, observer), overall_timeout=float("inf"), step_timeout=15).run(lambda *_: True), 2)
        self.assertTrue(waiting.is_set())
        self.assertTrue(drained.is_set())
        self.assertIsNone(result.winner)
        self.assertIs(result.outcome.disposition, dial_fork.DialDisposition.PROTOCOL_ERROR)
        self.assertIs(result.outcome, failed.outcome)
        self.assertEqual(closed, [dial_fork.LegCloseMode.CLOSE])

    async def test_failed_media_branches_do_not_cancel_ringing_browser(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        browser_answer = asyncio.Event()

        async def busy_branch():
            return dial_fork.DialOutcome(
                dial_fork.DialDisposition.BUSY,
            )

        async def answer_browser():
            await browser_answer.wait()
            return dial_fork.DialOutcome(
                dial_fork.DialDisposition.ANSWERED,
            )

        async def close(_mode) -> None:
            return None

        branch = dial_fork.DialCandidate(
            "busy-sip-phone",
            busy_branch,
            close,
        )
        browser = dial_fork.DialCandidate(
            "ringing-browser",
            answer_browser,
            close,
            control=True,
        )
        running = asyncio.create_task(
            dial_fork.DialForkController(
                session,
                (branch, browser),
                step_timeout=15,
            ).run(lambda _candidate, _outcome: True)
        )

        await asyncio.sleep(0.01)
        self.assertFalse(running.done())
        browser_answer.set()
        result = await running

        self.assertIs(result.winner, browser)
        self.assertIs(
            result.outcome.disposition,
            dial_fork.DialDisposition.ANSWERED,
        )

    async def test_sequential_source_cancel_arbitrates_before_winner_commit(
        self,
    ) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        gate = asyncio.Event()
        committed: list[str] = []

        async def answer():
            await gate.wait()
            return dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED)

        async def source_cancel():
            await gate.wait()
            return dial_fork.DialOutcome(dial_fork.DialDisposition.SOURCE_CANCELLED)

        closed: list[tuple[str, object]] = []

        async def close(candidate_id: str, mode) -> None:
            closed.append((candidate_id, mode))

        answer_candidate = dial_fork.DialCandidate(
            "answer",
            answer,
            lambda mode: close("answer", mode),
        )
        control_candidate = dial_fork.DialCandidate(
            "control",
            source_cancel,
            lambda mode: close("control", mode),
            control=True,
        )
        running = asyncio.create_task(
            dial_fork.DialForkController(
                session,
                (answer_candidate, control_candidate),
                strategy=dial_fork.ForkStrategy.SEQUENTIAL,
                step_timeout=15,
            ).run(
                lambda candidate, _outcome: not committed.append(candidate.candidate_id)
            )
        )
        await asyncio.sleep(0)
        gate.set()
        result = await running

        self.assertIs(
            result.outcome.disposition,
            dial_fork.DialDisposition.SOURCE_CANCELLED,
        )
        self.assertEqual(committed, [])
        self.assertTrue(
            any(
                candidate_id == "answer"
                and mode
                in {
                    dial_fork.LegCloseMode.BYE,
                    dial_fork.LegCloseMode.CANCEL_OR_BYE,
                }
                for candidate_id, mode in closed
            )
        )

    async def test_source_cancel_during_blocked_loser_cleanup_closes_winner(
        self,
    ) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        answer = dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED)
        busy = dial_fork.DialOutcome(dial_fork.DialDisposition.BUSY)
        release_cleanup = asyncio.Event()
        winner = FakeCandidate("winner", answer, order=0)
        loser = FakeCandidate(
            "loser",
            busy,
            order=1,
            close_gate=release_cleanup,
        )
        committed: list[str] = []
        controller = dial_fork.DialForkController(
            session,
            (winner.candidate, loser.candidate),
            step_timeout=15,
        )
        running = asyncio.create_task(
            controller.run(
                lambda candidate, _outcome: not committed.append(candidate.candidate_id)
            )
        )
        await loser.close_started.wait()

        termination = asyncio.create_task(
            session.terminate(legacy_intent_from(endpoint_session.TerminationIntent, "cancelled"))
        )
        await asyncio.sleep(0)
        release_cleanup.set()
        result = await running
        await termination

        self.assertEqual(
            result.outcome.disposition, dial_fork.DialDisposition.CANCELLED
        )
        self.assertEqual(committed, [])
        self.assertEqual(winner.closes, [dial_fork.LegCloseMode.BYE])

    async def test_lower_priority_tier_starts_only_after_higher_tier_fails(
        self,
    ) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        events: list[str] = []

        async def dial(candidate_id: str, disposition):
            events.append(candidate_id)
            return dial_fork.DialOutcome(disposition)

        async def close(_mode) -> None:
            return None

        high = dial_fork.DialCandidate(
            "high",
            lambda: dial("high", dial_fork.DialDisposition.UNAVAILABLE),
            close,
            tier=0,
        )
        low = dial_fork.DialCandidate(
            "low",
            lambda: dial("low", dial_fork.DialDisposition.ANSWERED),
            close,
            tier=1,
        )

        result = await dial_fork.DialForkController(session, (low, high), step_timeout=15).run(
            lambda _candidate, _outcome: True
        )

        self.assertEqual(events, ["high", "low"])
        self.assertIs(result.winner, low)

    async def test_sequential_strategy_dials_in_order(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        events: list[str] = []

        def candidate(candidate_id: str, disposition, order: int):
            async def dial():
                events.append(candidate_id)
                return dial_fork.DialOutcome(disposition)

            async def close(_mode) -> None:
                return None

            return dial_fork.DialCandidate(
                candidate_id,
                dial,
                close,
                order=order,
            )

        first = candidate("first", dial_fork.DialDisposition.BUSY, 0)
        second = candidate("second", dial_fork.DialDisposition.ANSWERED, 1)

        result = await dial_fork.DialForkController(
            session,
            (second, first),
            strategy=dial_fork.ForkStrategy.SEQUENTIAL,
            step_timeout=15,
        ).run(lambda _candidate, _outcome: True)

        self.assertEqual(events, ["first", "second"])
        self.assertIs(result.winner, second)

    async def test_tier_strategy_overrides_group_default(self) -> None:
        session = endpoint_session.CallSession("call-1", 1)
        events: list[str] = []
        release = asyncio.Event()

        async def high_dial():
            events.append("high")
            return dial_fork.DialOutcome(dial_fork.DialDisposition.UNAVAILABLE)

        async def low_dial(candidate_id: str, disposition):
            events.append(candidate_id)
            await release.wait()
            return dial_fork.DialOutcome(disposition)

        async def close(_mode) -> None:
            return None

        candidates = (
            dial_fork.DialCandidate("high", high_dial, close, tier=0),
            dial_fork.DialCandidate(
                "low-a",
                lambda: low_dial("low-a", dial_fork.DialDisposition.ANSWERED),
                close,
                tier=1,
                order=0,
            ),
            dial_fork.DialCandidate(
                "low-b",
                lambda: low_dial("low-b", dial_fork.DialDisposition.BUSY),
                close,
                tier=1,
                order=1,
            ),
        )
        running = asyncio.create_task(
            dial_fork.DialForkController(
                session,
                candidates,
                strategy=dial_fork.ForkStrategy.SEQUENTIAL,
                tier_strategies={1: dial_fork.ForkStrategy.PARALLEL},
                step_timeout=15,
            ).run(lambda _candidate, _outcome: True)
        )
        while len(events) < 3:
            await asyncio.sleep(0)

        self.assertEqual(events, ["high", "low-a", "low-b"])
        release.set()
        result = await running
        self.assertEqual(result.winner.candidate_id, "low-a")

    async def test_single_failed_branch_preserves_its_actual_sip_outcome(self) -> None:
        for status in (403, 480, 486, 488, 503, 603):
            outcome = sip_results.ReceivedFinalResponse(
                dial_fork.DialDisposition.UNAVAILABLE, status=status, response_reason="Remote failure")
            self.assertIs(dial_fork.reduce_dial_failures([outcome]), outcome)
            aggregate = dial_fork.reduce_dial_failures([outcome, outcome])
            self.assertIs(aggregate.disposition, dial_fork.DialDisposition.UNAVAILABLE)
            self.assertIsNone(sip_results.dial_response(aggregate), "An aggregate cannot invent a remote response")

    async def test_failure_reducer_preserves_group_semantics(self) -> None:
        cases = (
            ([], dial_fork.DialDisposition.UNAVAILABLE, 480),
            ([dial_fork.DialDisposition.BUSY, dial_fork.DialDisposition.DND], dial_fork.DialDisposition.BUSY, 486),
            # Approved contract: an expired ringing leg is no-answer even
            # when another candidate was busy or explicitly declined.
            ([dial_fork.DialDisposition.TIMEOUT, dial_fork.DialDisposition.BUSY], dial_fork.DialDisposition.TIMEOUT, 408),
            ([dial_fork.DialDisposition.TIMEOUT, dial_fork.DialDisposition.DECLINED], dial_fork.DialDisposition.TIMEOUT, 408),
            (
                [dial_fork.DialDisposition.DECLINED] * 2,
                dial_fork.DialDisposition.DECLINED,
                603,
            ),
            (
                [dial_fork.DialDisposition.DECLINED, dial_fork.DialDisposition.DND],
                dial_fork.DialDisposition.DND,
                486,
            ),
            (
                [dial_fork.DialDisposition.MEDIA_INCOMPATIBLE] * 2,
                dial_fork.DialDisposition.MEDIA_INCOMPATIBLE,
                488,
            ),
            (
                [dial_fork.DialDisposition.TIMEOUT] * 2,
                dial_fork.DialDisposition.TIMEOUT,
                408,
            ),
        )
        for dispositions, expected, status in cases:
            with self.subTest(dispositions=dispositions):
                outcome = dial_fork.reduce_dial_failures(
                    [dial_fork.DialOutcome(item) for item in dispositions]
                )
                self.assertEqual(outcome.disposition, expected)
                from custom_components.voip_stack.drivers.sip.outcomes import forward_failure_response
                from custom_components.voip_stack.pbx.call.termination import TerminationIntent
                self.assertIsNone(sip_results.dial_response(outcome))
                self.assertEqual(forward_failure_response(
                    TerminationIntent(outcome.terminal_reason), outcome).status, status)


if __name__ == "__main__":
    unittest.main()


class ExplicitForkPolicyTest(unittest.IsolatedAsyncioTestCase):
    async def test_sequential_and_tiered_forks_reject_an_absent_step_policy(self):
        session = endpoint_session.CallSession("configured-policy", 1)
        first = FakeCandidate("first", dial_fork.DialOutcome(dial_fork.DialDisposition.BUSY))
        second = FakeCandidate("second", dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED), tier=1)
        with self.assertRaisesRegex(ValueError, "explicit step_timeout"):
            dial_fork.DialForkController(session, (first.candidate,), strategy=dial_fork.ForkStrategy.SEQUENTIAL)
        with self.assertRaisesRegex(ValueError, "explicit step_timeout"):
            dial_fork.DialForkController(session, (first.candidate, second.candidate))
        # A single parallel tier never consults a step timer.
        controller = dial_fork.DialForkController(session, (first.candidate,))
        self.assertIsNone(controller.step_timeout)


def test_dial_diagnostic_cannot_change_its_typed_cause():
    cause = dial_fork.TerminalReason.FORBIDDEN
    first = dial_fork.DialOutcome(dial_fork.DialDisposition.UNAVAILABLE,
        reason="busy", cause=cause)
    second = sip_results.ReceivedFinalResponse(dial_fork.DialDisposition.UNAVAILABLE,
        reason="sip_486", status=486, response_reason="Busy Here", cause=cause)
    assert first.terminal_reason is second.terminal_reason is cause
    assert first.detail == "busy" and second.detail == "sip_486"


def test_dial_rejects_an_untyped_cause_and_success_with_failure():
    import pytest
    with pytest.raises(TypeError):
        dial_fork.DialOutcome(dial_fork.DialDisposition.UNAVAILABLE, cause="busy")
    with pytest.raises(ValueError):
        dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED,
            cause=dial_fork.TerminalReason.BUSY)


def test_one_account_cancel_keeps_its_intent_when_several_documents_decline():
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent, TerminationInitiator

    terminal = TerminationIntent(dial_fork.TerminalReason.LOCAL_HANGUP,
        initiator=TerminationInitiator.LOCAL_USER, actor_endpoint_id="kitchen")
    outcomes = [dial_fork.DialOutcome(dial_fork.DialDisposition.DECLINED,
        reason="local_hangup", termination_intent=terminal) for _ in range(2)]
    result = dial_fork.reduce_dial_failures(outcomes)
    assert result.termination_intent is terminal
    assert result.terminal_reason is dial_fork.TerminalReason.LOCAL_HANGUP
    assert result.detail == ""


def test_dial_outcome_cannot_replace_the_cause_of_an_admitted_local_decision():
    import pytest
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    terminal = TerminationIntent(dial_fork.TerminalReason.LOCAL_HANGUP)
    with pytest.raises(ValueError, match="cannot change its terminal decision"):
        dial_fork.DialOutcome(dial_fork.DialDisposition.DECLINED,
            cause=dial_fork.TerminalReason.DECLINED, termination_intent=terminal)
    with pytest.raises(ValueError, match="no failure cause"):
        dial_fork.DialOutcome(dial_fork.DialDisposition.ANSWERED, termination_intent=terminal)


def test_requested_and_received_final_responses_retain_different_evidence():
    from custom_components.voip_stack.drivers.sip.outcomes import dial_outcome, forward_failure_response
    from custom_components.voip_stack.pbx.call.route_selection import RouteChoice
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.pbx.dial.offers import CommandDialOutcome

    session = endpoint_session.CallSession("response-evidence", 1)
    choice = RouteChoice(action="decline", status=600)
    document = CommandDialOutcome(dial_fork.DialDisposition.DECLINED, choice=choice)
    local_redirect = sip_results.RedirectRefusal.LOOP.outcome()
    received = dial_outcome("sip_503", sip_status=503, response_reason="Carrier maintenance")
    for outcome, status, phrase in ((document, 600, ""), (local_redirect, 482, "Loop Detected"),
                                    (received, 503, "Carrier maintenance")):
        forwarded = forward_failure_response(TerminationIntent(outcome.terminal_reason), outcome)
        assert (forwarded.status, forwarded.phrase) == (status, phrase)
    assert document.prepare_observation(session) is None
    assert local_redirect.prepare_observation(session) is None
    observation, = received.prepare_observation(session).received
    assert observation.status == 503 and observation.phrase == "Carrier maintenance"
