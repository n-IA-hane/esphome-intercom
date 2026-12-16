# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Bind a restricted policy to the existing application owner and installer."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ...drivers.ws.browser_application_source import BrowserApplicationSource
    from ..media.local_call_media import LocalCallMedia
    from ...core.media.application_source import ApplicationCallSource
    from ...drivers.sip.sip_listener import SipInvite
    from ...pbx.bridge.membership import MembershipChange
    from ...pbx.plan.roster import RosterEntry
    from ...pbx.call.session import CallSession
    from ...pbx.call.application import ApplicationDriver
from dataclasses import dataclass

from ...core.task_cleanup import async_wait_for_cleanup
from .local_application import attach_local_application
from ..media.local_application import LocalCallApplication, rollback_application_preparation
from ...pbx.application import ApplicationCall, ApplicationPolicy, bind_application_policy
from ...pbx.call.activity import CallActivityKind
from ...pbx.call.application_receipt import ApplicationCommitReceipt
from ...pbx.call.causes import TerminalReason
from ...pbx.call.session import CleanupStage
from ...pbx.call.termination import TerminationIntent
from ...pbx.call.dtmf import DtmfSource


@dataclass(slots=True)
class HostedApplication(LocalCallApplication):
    kind: str = ""
    stage: CleanupStage = CleanupStage.MEDIA
    private_dtmf: bool = False
    policy: ApplicationPolicy | None = None
    _close_task: asyncio.Task[None] | None = None
    _run_task: asyncio.Task[None] | None = None
    _answer_ready: asyncio.Future[None] | None = None

    @property
    def call(self) -> ApplicationCall | None:
        """Read the revocable capability that belongs to the installed policy."""
        return self.policy.call if self.policy is not None else None

    @property
    def owner(self) -> str:
        return self.kind

    @property
    def cleanup_stage(self) -> CleanupStage:
        return self.stage

    def start(self, name: str) -> asyncio.Task[None]:
        if self.call is None or self.policy is None:
            raise RuntimeError("The application policy has not been installed")
        self.call.require_current()
        if self._run_task is not None:
            raise RuntimeError("The application already has a runner")
        self._run_task = self.session.create_task(self.policy.run(), name=name)
        return self._run_task

    def _answer_signal(self) -> asyncio.Future[None]:
        if self._answer_ready is None:
            self._answer_ready = asyncio.get_running_loop().create_future()
        return self._answer_ready

    async def answer(self) -> None:
        await LocalCallApplication.answer(self)
        ready = self._answer_signal()
        if not ready.done():
            ready.set_result(None)

    async def wait_answered(self) -> ApplicationCommitReceipt:
        """Return the media receipt, without waiting for the policy's lifetime."""
        running, call = self._run_task, self.call
        if running is None or call is None:
            raise RuntimeError("The application policy has not started")
        # Caller cancellation withdraws only this wait. The host publishes the
        # same media receipt to all concurrent routing and service observers.
        await asyncio.wait((self._answer_signal(), running), return_when=asyncio.FIRST_COMPLETED)
        call.require_current()
        if not self.answered:
            await running
            raise RuntimeError("The application ended before answering")
        receipt = self.commit_receipt
        if receipt is None:
            raise RuntimeError("The answered application has no committed attachment")
        return receipt

    async def close(self, reason: str) -> None:
        policy = self.policy
        if policy is None:
            return
        policy.stopping(reason)
        if self._close_task is None:
            running = self._run_task
            async def close() -> None:
                if running is not None and running is not asyncio.current_task():
                    running.cancel()
                    await asyncio.gather(running, return_exceptions=True)
                await policy.close()
            self._close_task = self.session.create_cleanup_task(close(),
                name=f"application-close:{id(self):x}")
        await async_wait_for_cleanup(self._close_task)

    def handle_dtmf(self, side: str, digit: str, transport: str) -> None:
        if not self.private_dtmf:
            return LocalCallApplication.handle_dtmf(self, side, digit, transport)
        if (side != "left" or self.call is None or not self.call.current
                or self.media is None or self.media.application is not self):
            return
        self.session.dtmf_input.acquire(self, source=DtmfSource.CALLER)
        if not self.session.dtmf_input.feed(digit, source=DtmfSource.CALLER, application=self):
            self.call.finish(TerminationIntent(TerminalReason.INVALID_INPUT, detail="invalid_dtmf"))


def attach_application_policy(kind: str, factory: Callable[[ApplicationCall], ApplicationPolicy],
                              hass: HomeAssistant, session: CallSession,
                              invite: ApplicationCallSource | SipInvite | None, contact: RosterEntry,
                              local_ip: str, *, events: Iterable[CallActivityKind] = (),
                              previous: LocalCallApplication | None = None,
                              local_source: BrowserApplicationSource | None = None,
                              source_driver: ApplicationDriver[LocalCallMedia] | None = None,
                              membership_change: MembershipChange | None = None,
                              private_dtmf: bool = False,
                              stage: CleanupStage = CleanupStage.MEDIA) -> HostedApplication:
    """Compose one real host and policy using explicit accepted input ports."""
    host: HostedApplication = attach_local_application(HostedApplication, hass, session, invite, contact,
        local_ip, kind=kind, previous=previous, local_source=local_source,
        source_driver=source_driver, membership_change=membership_change,
        private_dtmf=private_dtmf, stage=stage)
    try:
        bind_application_policy(host, factory, events=events)
        return host
    except BaseException:
        rollback_application_preparation(host)
        raise
