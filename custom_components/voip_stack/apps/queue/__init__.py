# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Waiting, retry and fallback policy over a Call and one queue ticket port."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from ...pbx.application import ApplicationCall
from ...pbx.call.application import AudioStream
from ...pbx.call.causes import TerminalReason
from ...pbx.call.observations import CallState
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.operations import OperationRevoked
from ...pbx.call.dtmf import DigitPolicy, DtmfInputClosed
from ...pbx.call.route_selection import DestinationSelection
from .policy import QueuePolicy


from .ticket import QueuePresence, QueueSnapshot


class QueueServices(Protocol):
    """Content, ticket observations and one existing routing capability."""

    def snapshot(self) -> QueueSnapshot:
        """Capture current declarations, availability and the admitted deadline."""
        ...

    def audio(self, state: QueueSnapshot) -> AudioStream:
        """Resolve configured hold content without managing the participation."""
        ...

    def audio_unavailable(self, error: Exception) -> None:
        """Observe an unavailable content source while retaining the caller."""
        ...

    async def announce(self, event: str, *, remaining: float | None = None) -> None:
        """Speak or play a configured prompt on the existing attachment."""
        ...

    def claim_turn(self) -> tuple[str, ...]:
        """Reserve agents through the single shared queue coordinator."""
        ...

    async def ring(self, members: tuple[str, ...], *, remaining: float | None, ring_timeout: float | None,
                   presence: QueuePresence, interrupt: asyncio.Task[bool] | None = None) -> bool:
        """Submit and await the exact accepted common route for these agents."""
        ...

    def release_attempt(self) -> None:
        """Release only this ticket's offer reservations."""
        ...

    def notify(self) -> None:
        """Wake this exact waiting ticket after an application change."""
        ...

    async def wait_changed(self, timeout: float) -> None:
        """Wait for a ticket change or a deadline on the Call clock."""
        ...

    def record_exit(self, reason: str, destination: str) -> None:
        """Record the selected fallback independently of its eventual outcome."""
        ...

    def finish(self, reason: str | None = None) -> None:
        """Finish this admission exactly once."""
        ...

    def capture_departure(self) -> None:
        """Capture the exact control and winner before retirement suspends."""
        ...

    def settle_departure(self) -> None:
        """Consume the captured queue handoff and publish its result once."""
        ...


@dataclass(slots=True)
class Queue:
    call: ApplicationCall
    services: QueueServices
    detached: bool = False
    closing_reason: str = ""
    _key: asyncio.Task[bool] | None = None

    def start_music(self) -> None:
        """Start at most one owned hold-content producer."""
        state = self.services.snapshot()
        if not (state.policy.hold_media or state.policy.use_waiting_tone or state.policy.has_waiting_prompts):
            return
        self.call.start_hold_music(state.queue_id, lambda _queue: self.services.audio(state),
            on_error=self.services.audio_unavailable, name="queue-hold-media")

    async def _listen(self, key: str) -> bool:
        """Only DTMF admitted on the original caller side can request an exit."""
        digits = self.call.digits()
        try:
            while True:
                choice = await digits.collect(DigitPolicy(maximum=1))
                if choice.digits == key:
                    self.services.notify()
                    return True
        except DtmfInputClosed:
            return False
        finally:
            digits.close()

    def _exit_requested(self) -> bool:
        return bool(self._key and self._key.done() and not self._key.cancelled() and self._key.result())

    async def _stop_input(self) -> None:
        key, self._key = self._key, None
        if key is not None:
            if not key.done():
                key.cancel()
            await asyncio.gather(key, return_exceptions=True)

    async def _welcome(self, state: QueueSnapshot, presence: QueuePresence) -> None:
        """Finish the greeting while the time without operators already counts."""
        remaining = state.deadline - state.now if state.deadline is not None else None
        if state.policy.prompt("welcome") is None or remaining is not None and remaining <= 0:
            return
        prompt = self.call.spawn(self.services.announce("welcome", remaining=remaining), name="queue-welcome")
        prompt.add_done_callback(lambda _done: self.services.notify())
        try:
            while not prompt.done():
                presence.deadline(self.services.snapshot())
                await self.services.wait_changed(state.policy.retry_delay)
                if self._exit_requested():
                    return
            await prompt
        finally:
            if not prompt.done():
                prompt.cancel()
            await asyncio.gather(prompt, return_exceptions=True)

    async def resume(self) -> None:
        """Resume the retained waiting application after an uncommitted route."""
        if not self.call.current or self.detached:
            return
        if self.call.answered and not self.call.has_media:
            await self.call.answer()
        self.start_music()
        self.services.notify()

    def stopping(self, reason: str) -> None:
        """Capture departure authority before asynchronous cleanup begins."""
        self.closing_reason = reason
        if reason == "forwarded":
            self.detached = True
            self.services.capture_departure()

    async def close(self) -> None:
        """Release policy resources and observe the captured departure once."""
        await self._stop_input()
        await self.call.stop_hold_music()
        reason = self.closing_reason
        if reason == "forwarded":
            self.detached = True
            self.services.settle_departure()
            self.services.notify()
        else:
            self.services.finish(reason)

    async def fallback(self, policy: QueuePolicy, reason: str) -> None:
        """Submit the configured fallback through the common Call route."""
        if not self.call.current:
            return
        destination = policy.fallback_for(reason)
        queue_id = self.services.snapshot().queue_id
        await self._stop_input()
        await self.call.stop_hold_music()
        if policy.prompt(reason.removeprefix("queue_")) is not None:
            await self.services.announce(reason.removeprefix("queue_"))
        # Keep the turn until the fallback starts. It may ring the same operators.
        self.services.record_exit(reason, destination)
        if destination:
            task = await self.call.forward(destination, on_failure="terminate",
                selection=DestinationSelection.configured(destination, queue_id=queue_id, queue_exit_reason=reason))
            if task is not None:
                await asyncio.shield(task)
        else:
            cause = (TerminalReason.TIMEOUT if reason == "queue_timeout" else
                TerminalReason.UNAVAILABLE if reason in {
                    "queue_no_agents", "queue_disabled", "queue_removed", "queue_full", "queue_join_empty"}
                else TerminalReason.COMPLETED if reason == "queue_key"
                else TerminalReason.PROTOCOL_ERROR)
            await self.call.terminate(TerminationIntent(cause, detail=reason))

    async def run(self) -> None:
        """Apply waiting, retry and no-agent policy over the admitted ticket."""
        presence = QueuePresence()
        joined = False
        try:
            entry_policy = self.services.snapshot().policy
            if entry_policy.exit_key:
                self._key = self.call.spawn(self._listen(entry_policy.exit_key), name="queue-exit-input")
            await self.call.answer()
            while not self.detached:
                await self.call.wait_current()
                state = self.services.snapshot()
                policy = state.policy
                if state.closed:
                    await self.call.terminate(TerminationIntent(TerminalReason.RUNTIME_SHUTDOWN,
                        observation=CallState.IDLE))
                    return
                if not state.exists:
                    await self.fallback(policy, "queue_removed")
                    return
                if not policy.enabled or state.deadline is not None and state.now >= state.deadline:
                    await self.fallback(policy, "queue_disabled" if not policy.enabled else
                                        "queue_no_agents" if presence.ran_out_first(state) else "queue_timeout")
                    return
                if self._exit_requested():
                    await self.fallback(entry_policy, "queue_key")
                    return
                if not joined and not state.join_allowed:
                    if state.join_deadline is None or state.now >= state.join_deadline:
                        await self.fallback(policy, "queue_join_empty")
                        return
                    self.start_music()
                    end = min(state.join_deadline, state.deadline) if state.deadline is not None else state.join_deadline
                    await self.services.wait_changed(min(policy.retry_delay, end - state.now))
                    continue
                if not joined:
                    joined = True
                    if policy.prompt("welcome") is not None:
                        await self.call.stop_hold_music()
                        await self._welcome(state, presence)
                        self.start_music()
                        continue
                    self.start_music()
                leave_at = presence.deadline(state)
                if leave_at is not None and state.now >= leave_at:
                    await self.fallback(policy, "queue_no_agents")
                    return
                members = self.services.claim_turn()
                if members:
                    state = self.services.snapshot()
                    limits = [t for t in (state.deadline, state.next_escalation) if t is not None]
                    try:
                        interrupted = await self.services.ring(members,
                            remaining=max(0.001, min(limits) - state.now) if limits else None,
                            ring_timeout=policy.ring_timeout, presence=presence, interrupt=self._key)
                    finally:
                        self.services.release_attempt()
                    if self.detached:
                        return
                    await self.call.wait_current()
                    if (interrupted or self._exit_requested()
                            or state.next_escalation is not None and self.call.time() >= state.next_escalation):
                        continue
                state = self.services.snapshot()
                remaining = state.deadline - state.now if state.deadline is not None else policy.retry_delay
                if state.next_escalation is not None:
                    remaining = min(remaining, state.next_escalation - state.now)
                leave_at = presence.deadline(state)
                if leave_at is not None:
                    remaining = min(remaining, leave_at - state.now)
                await self.services.wait_changed(max(0.01, min(policy.retry_delay, remaining)))
        except OperationRevoked:
            return
        except asyncio.CancelledError:
            raise
        except Exception:
            if self.call.current:
                await self.call.terminate(TerminationIntent(TerminalReason.APPLICATION_FAILED,
                    detail="queue_failed"))
            raise
        finally:
            await self._stop_input()
            # A transfer may already own this call while the ticket is still
            # attached. Its departure must be published by the committed close.
            if not self.detached and self.call.current:
                self.services.finish()


@dataclass(slots=True)
class QueueFallback:
    call: ApplicationCall
    destination: str
    queue_id: str = ""
    reason: str = ""
    announcement: Callable[[], Awaitable[None]] | None = None

    async def run(self) -> None:
        """Submit the configured rejected-admission continuation."""
        try:
            if self.announcement is not None:
                await self.call.answer()
                await self.announcement()
            if not self.destination:
                self.call.finish(TerminationIntent(TerminalReason.UNAVAILABLE, detail=self.reason))
                return
            task = await self.call.forward(self.destination, on_failure="terminate",
                selection=DestinationSelection.configured(self.destination, queue_id=self.queue_id,
                                                          queue_exit_reason=self.reason))
            if task is not None:
                await asyncio.shield(task)
        except Exception:
            if self.call.current:
                raise

    def stopping(self, _reason: str) -> None:
        """Leave physical teardown to the common host."""
        pass

    async def close(self) -> None:
        """This continuation owns no additional policy resources."""
        pass
