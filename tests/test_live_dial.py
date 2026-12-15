"""Dynamic branches share their original first-answer Dial and step deadline."""

import asyncio
from dataclasses import replace
import unittest

from .support.virtual_clock import VirtualClock
from .test_dial_fork import dial_fork, endpoint_session
from custom_components.voip_stack.pbx.dial.live import LiveAddition


Disposition = dial_fork.DialDisposition


class Contact:
    def __init__(self, identity, endpoint="A", *, tier=0, control=False):
        self.started = asyncio.Event()
        self.closed = asyncio.Event()
        self.answer = asyncio.get_running_loop().create_future()
        self.closes = []
        self.close_gate = None
        self.candidate = dial_fork.DialCandidate(identity, self.dial, self.close,
            endpoint_id=endpoint, tier=tier, order=int(endpoint == "B"), control=control, keeps_offer_open=not control)

    async def dial(self):
        self.started.set()
        return dial_fork.DialOutcome(await self.answer)

    async def close(self, mode):
        self.closes.append(mode)
        self.closed.set()
        if self.close_gate is not None:
            await self.close_gate.wait()


class Updates:
    def __init__(self):
        self.subscribers = set()
        self.snapshots = asyncio.Queue()
        self.next = []

    def stale(self, candidate):
        return False

    def subscribe(self, wake):
        self.subscribers.add(wake)
        return lambda: self.subscribers.remove(wake)

    def publish(self, target, *prior, admit=None):
        self.next.append(LiveAddition(target.candidate, prior, admit=admit))
        for wake in self.subscribers:
            wake()

    async def refresh(self, active):
        self.snapshots.put_nowait(tuple(c.candidate_id for c in active))
        ready, self.next = self.next, []
        return ready


class TestLiveDial(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.live = Updates()
        self.clock = VirtualClock()
        self.old = Contact("old")
        self.mobile = Contact("mobile")
        self.commits = []

    async def asyncTearDown(self):
        self.assertFalse(self.live.subscribers)
        self.assertFalse(self.clock.pending)

    def start(self, *others, sequential=False, timeout=60):
        controller = dial_fork.DialForkController(endpoint_session.CallSession("call", 1),
            [c.candidate for c in (self.old, *others)], live=self.live, clock=self.clock,
            strategy="sequential" if sequential else "parallel", step_timeout=15, overall_timeout=timeout)

        def commit(candidate, outcome):
            self.commits.append(candidate.candidate_id)
            return True

        return asyncio.create_task(controller.run(commit))

    async def test_contact_outlives_original_without_a_document(self):
        async with asyncio.timeout(2):
            call = self.start()
            self.assertEqual(await self.live.snapshots.get(), ("old",))
            self.live.publish(self.mobile)
            await self.mobile.started.wait()
            self.assertEqual(await self.live.snapshots.get(), ("old",))
            self.old.answer.set_result(Disposition.TIMEOUT)
            for wake in self.live.subscribers:
                wake()
            self.assertEqual(await self.live.snapshots.get(), ("mobile",))
            self.mobile.answer.set_result(Disposition.ANSWERED)
            result = await call
            self.assertIs(result.winner, self.mobile.candidate)
            self.assertIn("mobile", result.attempted)
            self.assertEqual(self.commits, ["mobile"])
            self.assertEqual(len(self.old.closes), 1)
            self.assertFalse(self.mobile.closes)

    async def test_competing_answers_commit_once(self):
        async with asyncio.timeout(2):
            self.live.publish(self.mobile)
            call = self.start()
            await self.mobile.started.wait()
            self.mobile.answer.set_result(Disposition.ANSWERED)
            self.old.answer.set_result(Disposition.ANSWERED)
            result = await call
            self.assertEqual(self.commits, [result.winner.candidate_id])
            for contact in (self.old, self.mobile):
                if contact.candidate is result.winner:
                    self.assertFalse(contact.closes)
                else:
                    self.assertEqual(contact.closes, [dial_fork.LegCloseMode.ANSWERED_ELSEWHERE])

    async def test_contact_moves_again_before_replacement_can_dial(self):
        async with asyncio.timeout(2):
            latest = Contact("latest")
            latest.answer.set_result(Disposition.ANSWERED)

            def admit():
                # The second REGISTER invalidates the first replacement before it starts.
                asyncio.get_running_loop().call_soon(self.live.publish, latest, "mobile")
                return True

            call = self.start()
            await self.live.snapshots.get()
            self.mobile.answer.set_result(Disposition.CANCELLED)
            self.live.publish(self.mobile, "old", admit=admit)
            result = await call
            self.assertIs(result.winner, latest.candidate)
            self.assertEqual(self.commits, ["latest"])
            self.assertEqual(len(self.old.closes), 1)
            self.assertEqual(len(self.mobile.closes), 1)

    async def test_superseded_attempt_retires_only_in_same_account(self):
        async with asyncio.timeout(2):
            sibling = Contact("sibling", "B")
            call = self.start(sibling)
            await self.live.snapshots.get()
            self.live.publish(self.mobile, "old", "sibling")
            await self.old.closed.wait()
            self.assertFalse(sibling.closed.is_set())
            self.mobile.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, self.mobile.candidate)
            self.assertEqual(len(self.old.closes), 1)
            self.assertEqual(len(sibling.closes), 1)

    async def test_sequential_contact_can_win_before_next_subscriber(self):
        async with asyncio.timeout(2):
            other = Contact("next", "B")
            call = self.start(other, sequential=True)
            await self.live.snapshots.get()
            self.clock.advance(10)
            self.live.publish(self.mobile)
            await self.mobile.started.wait()
            self.old.answer.set_result(Disposition.BUSY)
            self.mobile.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, self.mobile.candidate)
            self.assertFalse(other.started.is_set())

    async def test_sequential_step_keeps_deadline_and_cannot_recall_previous_member(self):
        async with asyncio.timeout(2):
            other = Contact("next", "B")
            call = self.start(other, sequential=True)
            self.assertEqual(await self.live.snapshots.get(), ("old",))
            self.clock.advance(10)
            self.live.publish(self.mobile)
            await self.mobile.started.wait()
            self.assertEqual(await self.live.snapshots.get(), ("old",))
            self.clock.advance(4)
            self.assertFalse(other.started.is_set())
            self.clock.advance(1)
            self.assertEqual(await self.live.snapshots.get(), ("next",))
            self.assertTrue(self.mobile.closed.is_set())
            stale = Contact("stale")
            self.live.publish(stale)
            self.assertEqual(await self.live.snapshots.get(), ("next",))
            other.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, other.candidate)
            self.assertFalse(stale.started.is_set())
            self.assertEqual(len(stale.closes), 1)
            self.assertEqual(len(self.mobile.closes), 1)

    async def test_old_transport_drain_does_not_spend_the_next_tier_budget(self):
        async with asyncio.timeout(2):
            backup = Contact("next", "B", tier=1)
            adopted = asyncio.Event()

            async def accept():
                adopted.set()
                return True

            backup.candidate = replace(backup.candidate, adopt=accept)
            self.old.close_gate = asyncio.Event()
            call = self.start(backup, timeout=25)
            try:
                await self.live.snapshots.get()
                self.clock.advance(15)
                await self.old.closed.wait()
                await backup.started.wait()
                self.assertTrue(self.old.answer.cancelled())
                backup.answer.set_result(Disposition.ANSWERED)
                await adopted.wait()
                self.clock.advance(11)
                self.assertFalse(call.done())
            finally:
                if not adopted.is_set():
                    call.cancel()
                self.old.close_gate.set()
                result = await call
            self.assertIs(result.winner, backup.candidate)
            self.assertEqual(self.old.closes, [dial_fork.LegCloseMode.CANCEL_OR_BYE])
            self.assertEqual(self.commits, ["next"])

    async def test_expired_redirect_drains_its_child_without_consuming_the_next_tier(self):
        from .test_dial_attempt import DialFixture, OfferedPhone

        async with asyncio.timeout(3):
            fixture = DialFixture(clock=self.clock)
            child = Contact("redirect", "C")
            child.close_gate = asyncio.Event()
            child_updates = Updates()
            backup = Contact("next", "B", tier=1)
            adopted = asyncio.Event()

            async def accept():
                adopted.set()
                return True

            async def redirect():
                result = await fixture.dial.extend(
                    [child.candidate], {"redirect": OfferedPhone("redirect", "C")},
                    clock=self.clock, live=child_updates, overall_timeout=60)
                return result.outcome

            controller = dial_fork.DialForkController(fixture.session, [
                replace(self.old.candidate, dial=redirect), replace(backup.candidate, adopt=accept)],
                live=self.live, clock=self.clock, step_timeout=15, overall_timeout=25)
            call = asyncio.create_task(controller.run(lambda winner, outcome: True))
            try:
                await child.started.wait()
                self.clock.advance(15)
                await child.closed.wait()
                await backup.started.wait()
                self.assertTrue(child.answer.cancelled())
                self.assertFalse(child_updates.subscribers)
                self.assertFalse(self.old.closed.is_set())
                late = Contact("late", "C")
                child_updates.publish(late)
                backup.answer.set_result(Disposition.ANSWERED)
                await adopted.wait()
                self.clock.advance(11)
                self.assertFalse(call.done())
            finally:
                child.close_gate.set()
                if not adopted.is_set():
                    call.cancel()
                result = await call
            self.assertEqual(result.winner.candidate_id, "next")
            self.assertFalse(late.started.is_set())
            self.assertTrue(fixture.dial.pending.empty())
            self.assertFalse(fixture.session.cleanup_tasks)
            self.assertEqual(self.old.closes, [dial_fork.LegCloseMode.CANCEL_OR_BYE])
            await fixture.close()

    async def test_retired_redirect_answer_cannot_be_selected_during_cleanup(self):
        from .test_dial_attempt import DialFixture, OfferedPhone

        async with asyncio.timeout(3):
            fixture = DialFixture(clock=self.clock)
            child = Contact("redirect", "C")
            child.answer.set_result(Disposition.ANSWERED)
            held = asyncio.Event()
            entered = asyncio.Event()
            retire = fixture.dial._retire_offer

            async def delay(*args):
                entered.set()
                await held.wait()
                await retire(*args)

            fixture.dial._retire_offer = delay
            call = asyncio.create_task(fixture.dial.offer(child.candidate, OfferedPhone("redirect", "C")))
            try:
                await fixture.dial.dial()
                call.cancel()
                await entered.wait()
                self.assertFalse(await fixture.dial.confirm())
            finally:
                held.set()
                await asyncio.gather(call, return_exceptions=True)
                await fixture.close()
            self.assertTrue(child.closed.is_set())

    async def test_superseded_transport_drains_across_sequential_steps_and_source_cancel(self):
        async with asyncio.timeout(2):
            backup = Contact("next", "B")
            self.old.close_gate = asyncio.Event()
            call = self.start(backup, sequential=True, timeout=25)
            try:
                await self.live.snapshots.get()
                self.live.publish(self.mobile, "old")
                await self.old.closed.wait()
                await self.mobile.started.wait()
                self.clock.advance(15)
                await backup.started.wait()
                self.assertTrue(self.mobile.answer.cancelled())
                call.cancel()
                await backup.closed.wait()
                self.assertFalse(call.done())
            finally:
                self.old.close_gate.set()
                with self.assertRaises(asyncio.CancelledError):
                    await call
            self.assertEqual(self.commits, [])
            for contact in (self.old, self.mobile, backup):
                self.assertEqual(contact.closes, [dial_fork.LegCloseMode.CANCEL_OR_BYE])

    async def test_redirect_owner_survives_replacement_at_admission(self):
        async with asyncio.timeout(2):
            self.live.next.append(LiveAddition(self.mobile.candidate, ("old",),
                                               try_retire=lambda key: key != "old"))
            call = self.start()
            await self.mobile.started.wait()
            self.assertFalse(self.old.answer.done())
            self.old.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, self.old.candidate)
            self.assertEqual(self.commits, ["old"])
            self.assertEqual(self.mobile.closes, [dial_fork.LegCloseMode.ANSWERED_ELSEWHERE])

    async def test_outer_deadline_is_not_extended(self):
        async with asyncio.timeout(2):
            call = self.start(timeout=10)
            await self.live.snapshots.get()
            self.clock.advance(9)
            self.live.publish(self.mobile)
            await self.mobile.started.wait()
            self.clock.advance(1)
            self.assertEqual((await call).outcome.disposition, Disposition.TIMEOUT)
            self.assertEqual(len(self.mobile.closes), 1)

    async def test_no_wait_for_offline_contact(self):
        async with asyncio.timeout(2):
            call = self.start(timeout=float("inf"))
            await self.live.snapshots.get()
            self.old.answer.set_result(Disposition.BUSY)
            self.assertEqual((await call).outcome.disposition, Disposition.BUSY)

    async def test_cancelled_replacement_cannot_wait_for_another_registration(self):
        async with asyncio.timeout(2):
            call = self.start(timeout=float("inf"))
            await self.live.snapshots.get()
            self.live.publish(self.mobile, "old")
            await self.mobile.started.wait()
            self.mobile.answer.set_result(Disposition.CANCELLED)
            self.assertIsNone((await call).winner)
            self.assertEqual(len(self.mobile.closes), 1)

    async def test_caller_controls_cancel_new_and_initial_legs(self):
        for result in (Disposition.SOURCE_CANCELLED, Disposition.REROUTE):
            async with asyncio.timeout(2):
                self.old, self.mobile = Contact("old"), Contact("mobile")
                route = Contact("route", "", control=True)
                self.live.publish(self.mobile)
                call = self.start(route)
                await self.mobile.started.wait()
                route.answer.set_result(result)
                self.assertEqual((await call).outcome.disposition, result)
                self.assertEqual(len(self.old.closes), 1)
                self.assertEqual(len(self.mobile.closes), 1)
                self.assertFalse(self.live.subscribers)

    async def test_slow_stale_contact_refresh_cannot_delay_sibling_answer(self):
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def block(active):
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        self.live.refresh = block
        self.live.stale = lambda candidate: candidate is self.old.candidate
        other = Contact("other", "B")
        async with asyncio.timeout(2):
            call = self.start(other)
            await entered.wait()
            await other.started.wait()
            other.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, other.candidate)
        self.assertTrue(cancelled.is_set())
        self.assertFalse(self.old.started.is_set())
        self.assertEqual(len(self.old.closes), 1)

    async def test_future_tier_and_duplicate_id_cannot_start(self):
        async with asyncio.timeout(2):
            future = Contact("future", tier=1)
            collision = Contact("old")
            self.live.publish(future)
            self.live.publish(collision)
            call = self.start()
            await future.closed.wait()
            await collision.closed.wait()
            self.assertFalse(future.started.is_set())
            self.assertFalse(collision.started.is_set())
            self.old.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, self.old.candidate)
            self.assertEqual(len(future.closes), 1)
            self.assertEqual(len(collision.closes), 1)

    async def test_refresh_failure_does_not_remove_existing_offers(self):
        async with asyncio.timeout(2):
            refresh = self.live.refresh

            async def fail_once(active):
                self.live.refresh = refresh
                raise RuntimeError("contact preparation failed")

            self.live.refresh = fail_once
            call = self.start()
            await self.old.started.wait()
            self.live.publish(self.mobile)
            await self.mobile.started.wait()
            self.old.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, self.old.candidate)
            self.assertEqual(len(self.mobile.closes), 1)

    async def test_stepping_to_lower_priority_refreshes_only_the_new_tier(self):
        async with asyncio.timeout(2):
            low = Contact("backup", "B", tier=1)
            added = Contact("additional", "B", tier=1)
            call = self.start(low)
            self.assertEqual(await self.live.snapshots.get(), ("old",))
            self.clock.advance(15)
            self.assertEqual(await self.live.snapshots.get(), ("backup",))
            self.live.publish(added)
            await added.started.wait()
            added.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, added.candidate)
            self.assertEqual(len(low.closes), 1)

    async def test_stale_replacement_leaves_original_until_valid_admission(self):
        async with asyncio.timeout(2):
            call = self.start()
            await self.live.snapshots.get()
            checked = []
            unrelated = Contact("unrelated", "B")
            self.live.publish(unrelated, "old", admit=lambda: checked.append("unrelated") or True)
            await unrelated.closed.wait()
            self.assertFalse(unrelated.started.is_set())
            stale = Contact("mobile")
            self.live.publish(stale, "old", admit=lambda: checked.append("stale") or False)
            await stale.closed.wait()
            self.assertFalse(stale.started.is_set())
            self.assertFalse(self.old.closed.is_set())
            self.assertFalse(self.old.answer.done())
            self.live.publish(self.mobile, "old", admit=lambda: checked.append("valid") or True)
            await self.mobile.started.wait()
            await self.old.closed.wait()
            self.mobile.answer.set_result(Disposition.ANSWERED)
            result = await call
            self.assertIs(result.winner, self.mobile.candidate)
            self.assertEqual(result.attempted, ("old", "mobile"))
            self.assertEqual(checked, ["stale", "valid"])
            self.assertEqual(len(stale.closes), 1)
            self.assertEqual(len(self.old.closes), 1)

    async def test_admission_error_does_not_restart_the_step_clock(self):
        async with asyncio.timeout(2):
            def fail():
                raise RuntimeError("reservation lost")

            other = Contact("next", "B")
            call = self.start(other, sequential=True)
            await self.live.snapshots.get()
            self.clock.advance(10)
            self.live.publish(self.mobile, "old", admit=fail)
            await self.mobile.closed.wait()
            self.assertFalse(self.old.closed.is_set())
            self.assertFalse(self.mobile.started.is_set())
            self.clock.advance(5)
            await other.started.wait()
            other.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, other.candidate)
            self.assertEqual(len(self.mobile.closes), 1)

    async def test_changed_destination_before_sequential_step_never_dials_stale_uri(self):
        async with asyncio.timeout(2):
            next_old = Contact("next", "B")
            next_live = Contact("new", "B")
            moved = set()
            self.live.stale = lambda candidate: candidate.candidate_id in moved
            call = self.start(next_old, sequential=True)
            self.assertEqual(await self.live.snapshots.get(), ("old",))
            moved.add("next")
            self.live.next.append(LiveAddition(next_live.candidate, ("next",)))
            self.old.answer.set_result(Disposition.BUSY)
            self.assertEqual(await self.live.snapshots.get(), ("next",))
            await next_live.started.wait()
            self.assertFalse(next_old.started.is_set())
            next_live.answer.set_result(Disposition.ANSWERED)
            self.assertIs((await call).winner, next_live.candidate)
            self.assertEqual(len(next_old.closes), 1)

    async def test_uncalled_stale_contact_does_not_change_replacement_failure(self):
        async with asyncio.timeout(2):
            self.live.stale = lambda candidate: candidate is self.old.candidate
            for failure in (Disposition.DECLINED, Disposition.MEDIA_INCOMPATIBLE):
                with self.subTest(failure=failure):
                    self.old, mobile = Contact("old"), Contact("mobile")
                    self.live.publish(mobile)
                    mobile.answer.set_result(failure)
                    result = await self.start()
                    self.assertFalse(self.old.started.is_set())
                    self.assertTrue(mobile.started.is_set())
                    self.assertEqual(result.outcome.disposition, failure)

    async def test_stale_contact_without_replacement_never_waits_for_registration(self):
        async with asyncio.timeout(2):
            self.live.stale = lambda candidate: True
            call = self.start(timeout=float("inf"))
            self.assertEqual((await call).outcome.disposition, Disposition.UNAVAILABLE)
            self.assertFalse(self.old.started.is_set())
            self.assertEqual(len(self.old.closes), 1)
