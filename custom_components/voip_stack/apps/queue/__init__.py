"""Waiting, retry and fallback policy over a Call and one queue ticket port."""

import asyncio
from dataclasses import dataclass
from typing import Protocol

from ...pbx.application import ApplicationCall, ApplicationPlayback
from ...pbx.call.application import AudioStream
from ...pbx.call.causes import TerminalReason
from ...pbx.call.observations import CallState
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.operations import OperationRevoked
from .policy import QueuePolicy


from .ticket import QueueSnapshot


class QueueServices(Protocol):
    """Content, ticket observations and one existing routing capability."""

    def snapshot(self) -> QueueSnapshot:
        """Capture current declarations, availability and the admitted deadline."""
        ...

    def audio(self, reference: str) -> AudioStream:
        """Resolve configured hold content without managing the participation."""
        ...

    def audio_unavailable(self, error: Exception) -> None:
        """Observe an unavailable content source while retaining the caller."""
        ...

    def claim_turn(self) -> tuple[str, ...]:
        """Reserve agents through the single shared queue coordinator."""
        ...

    async def ring(self, members: tuple[str, ...], *, remaining: float | None, ring_timeout: float | None) -> None:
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
    playback: ApplicationPlayback | None = None
    detached: bool = False
    closing_reason: str = ""

    def start_music(self) -> None:
        """Start at most one owned hold-content producer."""
        policy = self.services.snapshot().policy
        if (not policy.hold_media or not self.call.has_media
                or self.playback is not None and self.playback.current):
            return
        self.playback = self.call.repeat(lambda: self.services.audio(policy.hold_media),
            on_error=self.services.audio_unavailable, name="queue-hold-media")

    async def stop_music(self) -> None:
        """Drain only the captured playback lease."""
        playback, self.playback = self.playback, None
        if playback is not None:
            await playback.stop()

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
        await self.stop_music()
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
        self.services.record_exit(reason, destination)
        if destination:
            task = await self.call.forward(destination, on_failure="terminate")
            if task is not None:
                await asyncio.shield(task)
        else:
            cause = (TerminalReason.TIMEOUT if reason == "queue_timeout" else
                TerminalReason.UNAVAILABLE if reason in {
                    "queue_no_agents", "queue_disabled", "queue_removed", "queue_full"}
                else TerminalReason.PROTOCOL_ERROR)
            await self.call.terminate(TerminationIntent(cause, detail=reason))

    async def run(self) -> None:
        """Apply waiting, retry and no-agent policy over the admitted ticket."""
        no_agent_since = None
        try:
            await self.call.answer()
            self.start_music()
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
                    await self.fallback(policy, "queue_disabled" if not policy.enabled else "queue_timeout")
                    return
                if state.online_agents:
                    no_agent_since = None
                elif no_agent_since is None:
                    no_agent_since = state.now
                if no_agent_since is not None and state.now - no_agent_since >= policy.no_agent_wait:
                    await self.fallback(policy, "queue_no_agents")
                    return
                members = self.services.claim_turn()
                if members:
                    try:
                        await self.services.ring(members,
                            remaining=state.deadline - state.now if state.deadline is not None else None,
                            ring_timeout=policy.ring_timeout)
                    finally:
                        self.services.release_attempt()
                    if self.detached:
                        return
                    await self.call.wait_current()
                state = self.services.snapshot()
                remaining = state.deadline - state.now if state.deadline is not None else policy.retry_delay
                if no_agent_since is not None:
                    remaining = min(remaining, policy.no_agent_wait - (state.now - no_agent_since))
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
            # A transfer may already own this call while the ticket is still
            # attached. Its departure must be published by the committed close.
            if not self.detached and self.call.current:
                self.services.finish()


@dataclass(slots=True)
class QueueFallback:
    call: ApplicationCall
    destination: str

    async def run(self) -> None:
        """Submit the configured rejected-admission continuation."""
        try:
            task = await self.call.forward(self.destination, on_failure="terminate")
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
