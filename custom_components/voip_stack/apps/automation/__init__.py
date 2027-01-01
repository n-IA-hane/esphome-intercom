# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Serialized automation policy over one revocable Call capability."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Coroutine, Mapping
from typing import Literal, Protocol, TypeVar, TypedDict
from contextlib import aclosing
from dataclasses import dataclass, field

from ...pbx.application import ApplicationCall, ApplicationRejected, ApplicationDeadline, SentDigits
from ...pbx.call.application import AudioStream
from ...pbx.call.dtmf import DigitCollection, DigitPolicy
from ...pbx.call.route_selection import DestinationSelection
from ...pbx.call.route_receipt import TransferResult
from ...pbx.call.causes import TerminalReason
from ...pbx.call.termination import TerminationIntent, TerminationInitiator
from ...pbx.call.operations import OperationRevoked


_T = TypeVar("_T")


class AutomationServices(Protocol):
    """Existing execution ownership and closeable host content providers."""

    def execution_controls(self, controller: str) -> bool: ...
    def execution_finished(self, controller: str) -> bool: ...
    def audio(self, reference: str) -> AudioStream: ...
    def speech(self, message: str, entity_id: str, language: str | None = None,
               options: Mapping[str, object] | None = None) -> AudioStream: ...


class CollectedDigits(TypedDict):
    status: Literal["received", "timeout"]
    digits: str


@dataclass(frozen=True, slots=True)
class AutomationAction:
    name: str
    controller: str
    generation: int


@dataclass(frozen=True, slots=True)
class AutomationSettings:
    idle_timeout: float
    fallback: str = ""


@dataclass(slots=True)
class Automation:
    call: ApplicationCall
    services: AutomationServices
    settings: AutomationSettings
    controller: str = ""
    pending_handlers: int = 0
    deadline: ApplicationDeadline | None = None
    operation: asyncio.Task[object] | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _resume_route: asyncio.Task[TransferResult | None] | None = field(default=None, init=False, repr=False)

    def require_current(self) -> None:
        """Reject obsolete control and cancel the action when its Call is ending."""
        if self.operation is asyncio.current_task() and self.call.ending:
            raise asyncio.CancelledError
        self.call.require_current()

    @property
    def output_only(self) -> bool:
        """A local mailbox accepts announcements without opening a caller media path."""
        return self.call.outgoing and self.call.answered and not self.call.has_media

    def claim(self, action: AutomationAction) -> None:
        """Bind one controller to this exact generation before admitting an action."""
        self.require_current()
        if action.generation != self.call.facts.generation:
            raise ApplicationRejected("This call has ended or changed owner")
        if self.controller and self.controller != action.controller:
            raise ApplicationRejected("Another automation already controls this call")
        self.controller = action.controller

    def cancel_deadline(self) -> None:
        """Disarm only the idle timer acquired by this policy."""
        deadline, self.deadline = self.deadline, None
        if deadline is not None:
            deadline.cancel()

    def arm_deadline(self, *, immediate: bool = False) -> None:
        """Time idle custody only while no active execution controls the Call."""
        self.cancel_deadline()
        if not self.call.current or self.services.execution_controls(self.controller):
            return
        self.deadline = self.call.deadline("idle", 0 if immediate else self.settings.idle_timeout,
            lambda: self.call.spawn(self.expire(), name="automation-timeout"))

    async def expire(self) -> None:
        """Route an idle incoming Call to its fallback or request terminal timeout."""
        self.cancel_deadline()
        self.require_current()
        if self.settings.fallback and not self.call.outgoing:
            try:
                await self.forward(self.settings.fallback, on_failure="terminate")
            except Exception:
                self.cancel_deadline()
                self.call.finish(TerminationIntent(TerminalReason.ROUTE_FAILED, detail="fallback_failed"))
        else:
            self.call.finish(TerminationIntent(TerminalReason.TIMEOUT,
                initiator=TerminationInitiator.TIMEOUT))

    async def close(self) -> None:
        """Disarm idle expiry and drain the policy's unfinished action."""
        self._resume_route = None
        self.cancel_deadline()
        task = self.operation
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def stopping(self, _reason: str) -> None:
        """Withdraw idle expiry as soon as the host starts stopping."""
        self.cancel_deadline()

    async def run_operation(self, action: AutomationAction, operation: Callable[[], Coroutine[object, object, _T]],
                            *, timeout: float | None) -> _T:
        """Serialize an admitted action and keep its worker under Call supervision."""
        self.claim(action)
        if self.lock.locked():
            raise ApplicationRejected("An action is already running on this call")
        async with self.lock:
            self._resume_route = None
            self.cancel_deadline()
            outgoing = self.call.outgoing
            owned = self.call.spawn(operation(), name=f"automation-{action.name}")
            self.operation = owned
            try:
                return await self.call.wait_operation(owned, timeout=timeout)
            except OperationRevoked:
                if self.call.ending:
                    raise asyncio.CancelledError from None
                raise
            except BaseException:
                if outgoing:
                    await self.call.terminate(TerminationIntent(TerminalReason.APPLICATION_FAILED,
                        detail="automation_action_failed"))
                raise
            finally:
                self.operation = None
                self.call.discard_output()
                self.arm_deadline()

    async def announce(self, stream_factory: Callable[[], AudioStream]) -> None:
        """Play a finite stream inside an admitted automation operation."""
        await self.call.answer()
        self.require_current()
        await self.call.wait_ready()
        if not self.call.can_send:
            raise ApplicationRejected("This caller cannot receive announcement audio")
        async with aclosing(stream_factory()) as chunks:
            await self.call.play(chunks, require_delivery=self.call.outgoing)
        self.require_current()

    async def play(self, action: AutomationAction, stream_factory: Callable[[], AudioStream],
                   *, timeout: float | None) -> None:
        await self.run_operation(action, lambda: self.announce(stream_factory), timeout=timeout)

    async def wait_unanswered(self, action: AutomationAction, duration: float) -> None:
        """Wait on the Call clock while withholding its final answer."""
        if self.call.answered or not self.call.ringing:
            raise ApplicationRejected("Wait without answering requires an unanswered automation call")
        async def wait() -> None:
            self.require_current()
            await self.call.delay(duration)
            self.require_current()
        await self.run_operation(action, wait, timeout=None)

    async def _collect_with_prompt(self, policy: DigitPolicy,
                                   prompt: Callable[[], AudioStream]) -> DigitCollection:
        async def chunks() -> AsyncGenerator[bytes]:
            # Keep preparation inside the interruptible playback lease.
            await self.call.wait_ready()
            if not self.call.can_send:
                raise ApplicationRejected("This caller cannot receive announcement audio")
            async with aclosing(prompt()) as stream:
                async for chunk in stream:
                    yield chunk

        menu = self.call.menu()
        try:
            await self.call.answer()
            self.require_current()
            if menu.has_digits:
                return await menu.collect_digits(policy)
            keys = self.call.spawn(menu.collect_digits(policy), name="automation-prompt-input")
            try:
                await menu.play(chunks(), until=keys)
                return await keys
            finally:
                if not keys.done():
                    keys.cancel()
                await asyncio.gather(keys, return_exceptions=True)
        finally:
            await menu.close()

    async def collect(self, action: AutomationAction, policy: DigitPolicy, *,
                      prompt: Callable[[], AudioStream] | None = None) -> CollectedDigits:
        """Acquire keypad input before answer so an immediate digit is retained."""
        async def collect() -> CollectedDigits:
            if self.output_only:
                return {"status": "timeout", "digits": ""}
            if prompt is not None:
                result = await self._collect_with_prompt(policy, prompt)
            else:
                acquisition = self.call.digits()
                try:
                    await self.call.answer()
                    result = await acquisition.collect(policy)
                finally:
                    acquisition.close()
            self.require_current()
            return {"status": "received" if result.received else "timeout", "digits": result.digits}
        return await self.run_operation(action, collect, timeout=None)

    async def send_digits(self, action: AutomationAction, digits: str, *, duration_ms: int, gap_ms: int) -> SentDigits:
        """Answer and deliver the sequence through the current media attachment."""
        async def send() -> SentDigits:
            await self.call.answer()
            self.require_current()
            return await self.call.send_digits(digits, duration_ms=duration_ms, gap_ms=gap_ms)
        return await self.run_operation(action, send, timeout=None)

    async def forward(self, destination: str, *, on_failure: str = "resume", trunk_id: str = "",
                      ringing_timeout: float | None = None, selection: DestinationSelection | None = None) -> None:
        """Admit incoming routing after active announcements have finished."""
        self.require_current()
        if self.call.outgoing:
            raise ApplicationRejected("Forward is supported for incoming automation calls")
        if self.lock.locked():
            raise ApplicationRejected("Wait for the current announcement before forwarding")
        self._resume_route = None
        self.cancel_deadline()
        try:
            route = await self.call.forward(destination, on_failure=on_failure, trunk_id=trunk_id,
                ringing_timeout=ringing_timeout, selection=selection)
        except BaseException:
            self.arm_deadline()
            raise

        if on_failure == "resume":
            self._resume_route = route
            route.add_done_callback(self._forward_finished)

    def resume_after_forward(self) -> bool:
        """Release a finished script to its last route or the contact's idle timer."""
        route = self._resume_route
        if route is not None and route.done():
            # An immediate refusal can complete while the script still owns
            # the call, when arming its idle deadline is deliberately deferred.
            self._forward_finished(route)
        return self._resume_route is not None

    def _forward_finished(self, route: asyncio.Task[TransferResult | None]) -> None:
        """Restore idle expiry only if the failed route retained this exact contact."""
        if route is not self._resume_route:
            return
        result = route.result() if not route.cancelled() and route.exception() is None else None
        if result is not None and result.continuation is not None:
            self._resume_route = result.continuation
            result.continuation.add_done_callback(self._forward_finished)
            return
        if result is None or result.status != "failed_resumed":
            self._resume_route = None
        # A late refusal can return the contact after its own script has ended.
        # Retain ordinary custody for manual actions and a script that can still retry.
        if self.deadline is None and not self.lock.locked():
            finished = (self._resume_route is route and bool(self.settings.fallback)
                        and not self.call.outgoing and self.services.execution_finished(self.controller))
            self.arm_deadline(immediate=finished)

    async def resume(self) -> None:
        """Restore required media and idle expiry on the retained attachment."""
        if self.call.answered and not self.call.has_media:
            await self.call.answer()
        self.arm_deadline()
