# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Revocable application operations on the one authoritative Call attachment."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass
from typing import Protocol, TypeVar, TypedDict, TYPE_CHECKING, Unpack

if TYPE_CHECKING:
    from .call.session import CallSession
    from .call.registry import CallRegistryOperations

from ..core.audio_format import AudioFormat
from ..core.clock import result_until, sleep_until
from .input.call_ivr import CallIVR
from .call.application import (ApplicationHost, ApplicationMedia, ApplicationDriver,
    ApplicationInstallerHost, ApplicationConnectionPublisher, ApplicationMembership,
    PreparedApplication, PlaybackHandle, AudioStream, ApplicationRoutePort)
from .call.activity import CallActivityFacts, CallActivityKind
from .call.dtmf import DtmfAcquisition, DigitPolicy, DigitCollection, DtmfSource
from .input.output import send_dtmf_sequence
from .operations.deadline import CallDeadline
from .call.route_selection import DestinationSelection
from .call.route_receipt import TransferResult

from .call.application_receipt import ApplicationCommitReceipt
from .call.operations import OperationRevoked
from .call.session import SessionHandoff
from .call.termination import TerminationIntent
from .call.causes import TerminalReason
from .call.phases import SessionPhase
from ..core.task_cleanup import async_wait_for_cleanup, async_wait_for_owned_task


_T = TypeVar("_T")
_Media = TypeVar("_Media", bound=ApplicationMedia)


class SentDigits(TypedDict):
    call_id: str
    generation: int
    digits: str
    sent: int

def _runtime(session: CallSession) -> CallRegistryOperations:
    registry = session.state_runtime
    if registry is None:
        raise OperationRevoked("The application Call has no attached runtime")
    return registry


@dataclass(frozen=True, slots=True)
class ApplicationFacts:
    call_id: str
    generation: int
    caller: str
    source_endpoint_id: str


class ApplicationRejected(RuntimeError):
    """An otherwise current policy requested an unavailable operation."""


class ApplicationDigits:
    """The application's exact acquisition, with no mutable owner access."""

    __slots__ = ("__acquisition",)

    def __init__(self, acquisition: DtmfAcquisition) -> None:
        self.__acquisition = acquisition

    async def collect(self, policy: DigitPolicy) -> DigitCollection:
        return await self.__acquisition.collect(policy)

    def close(self) -> None:
        self.__acquisition.close()


class ApplicationDeadline:
    __slots__ = ("__deadline",)

    def __init__(self, deadline: CallDeadline) -> None:
        self.__deadline = deadline

    @property
    def closed(self) -> bool:
        return self.__deadline.closed

    def cancel(self) -> None:
        self.__deadline.cancel()


class ApplicationCall:
    """The policy cannot obtain the host, registry, driver or mutable Call.

    Before answer, the exact provisional receipt authorizes completion. Answer
    may replace that receipt with a media receipt under the same application
    and control; no new application, generation or control can renew this lease.
    """

    __slots__ = ("__host", "__control", "__route", "__events", "__facts", "__routing", "__hold_music")

    def __init__(self, host: ApplicationHost, *, events: Iterable[CallActivityKind] = (),
                 routing: ApplicationRoutePort | None = None) -> None:
        receipt = host.commit_receipt
        if receipt is None:
            raise OperationRevoked("The application has no committed attachment")
        receipt.require_current()
        self.__host, self.__control = host, receipt.control
        self.__route = receipt.route_token
        self.__routing = routing
        self.__hold_music: PlaybackHandle | None = None
        self.__events = frozenset(events)
        session = receipt.session
        self.__facts = ApplicationFacts(session.call_id, session.generation,
            session.caller, session.participants.source_endpoint_id)

    @property
    def facts(self) -> ApplicationFacts:
        return self.__facts

    def __identity(self) -> ApplicationCommitReceipt:
        receipt = self.__host.commit_receipt
        if (receipt is None or receipt.application is not self.__host
                or receipt.control is not self.__control or receipt.route_token is not self.__route):
            raise OperationRevoked("The application capability was superseded")
        return receipt

    def __receipt(self) -> ApplicationCommitReceipt:
        receipt = self.__identity()
        receipt.require_current()
        return receipt

    def __media(self, receipt: ApplicationCommitReceipt) -> ApplicationMedia | None:
        media = self.__host.application_media
        if media is not None and media is not receipt.media:
            raise OperationRevoked("The policy PCM consumer changed after its receipt")
        return media

    @property
    def current(self) -> bool:
        try:
            self.__receipt()
        except OperationRevoked:
            return False
        return True

    @property
    def ending(self) -> bool:
        return self.__host.session.termination_started.is_set()

    def require_current(self) -> None:
        self.__receipt()

    async def wait_current(self) -> None:
        """Suspend behind admitted routing, without acquiring successor rights.

        A failed route may retain this exact attachment. Its existing consumer
        waits for that worker; replacing the application, control or route
        receipt permanently revokes this capability, even within a generation.
        """
        while True:
            receipt = self.__identity()
            if receipt.current:
                return
            session = receipt.session
            receipt.require_retained_for(session.artifacts.route_token)
            task = receipt.control.routing_task()
            if task is None or task is asyncio.current_task():
                raise OperationRevoked("The retained application has no routing barrier")
            try:
                await async_wait_for_owned_task(task)
            except asyncio.CancelledError:
                waiter = asyncio.current_task()
                if not task.cancelled() or (waiter is not None and waiter.cancelling()):
                    raise

    @property
    def answered(self) -> bool:
        self.__receipt()
        return self.__host.answered

    @property
    def outgoing(self) -> bool:
        self.__receipt()
        return self.__host.outgoing

    @property
    def has_media(self) -> bool:
        return self.__receipt().media is not None

    @property
    def ringing(self) -> bool:
        return self.__receipt().session.phase is SessionPhase.RINGING

    def spawn(self, coroutine: Coroutine[object, object, _T], *, name: str) -> asyncio.Task[_T]:
        try:
            receipt = self.__receipt()
        except BaseException:
            coroutine.close()
            raise
        return receipt.session.create_task(coroutine, name=name)

    def time(self) -> float:
        """Read the monotonic clock of this exact application attachment."""
        return _runtime(self.__receipt().session).clock.time()

    async def delay(self, duration: float) -> None:
        receipt = self.__receipt()
        clock = _runtime(receipt.session).clock
        await sleep_until(clock.time() + duration, clock=clock)
        self.require_current()

    async def wait_operation(self, task: asyncio.Future[_T], *, timeout: float | None) -> _T:
        if timeout is None:
            return await task
        clock = _runtime(self.__receipt().session).clock
        return await result_until(task, clock.time() + timeout, clock=clock)

    def deadline(self, name: str, delay: float, callback: Callable[[], object]) -> ApplicationDeadline:
        receipt = self.__receipt()
        session = receipt.session
        def expired() -> None:
            if receipt.current:
                callback()
        resource = f"deadline:{self.__host.owner}:{id(self.__host):x}:{name}:{session.call_id}"
        registry = _runtime(session)
        deadline = CallDeadline(registry, session, resource, expired)
        deadline.arm(registry.clock, delay)
        return ApplicationDeadline(deadline)

    async def answer(self) -> None:
        self.require_current()
        await self.__host.answer()
        self.require_current()

    async def wait_ready(self) -> None:
        receipt = self.__receipt()
        playback = self.__host.playback
        if playback is not None:
            await playback.wait_ready()
            receipt.require_current()
            if self.__host.playback is not playback:
                raise OperationRevoked("The document playback owner changed during preparation")

    @property
    def can_receive(self) -> bool:
        media = self.__media(self.__receipt())
        return media is not None and media.can_receive

    @property
    def can_send(self) -> bool:
        media = self.__media(self.__receipt())
        return bool(media is not None and media.can_send)

    def __committed_media(self) -> ApplicationMedia:
        media = self.__media(self.__receipt())
        if media is None:
            raise ApplicationRejected("The application has no committed media")
        return media

    def __start_playback(self, chunks: AudioStream, *, source_format: AudioFormat | None = None) -> PlaybackHandle:
        return self.__committed_media().output_playback.start(self.__host, lambda: chunks,
            source_format=source_format, name="application-playback")

    async def play(self, chunks: AudioStream, *, source_format: AudioFormat | None = None,
                   require_delivery: bool = False) -> None:
        media = self.__committed_media()
        counters = media.counters
        errors = tuple(counters.get(key, 0) for key in ("tx_error", "tx_suppressed"))
        playback = self.__start_playback(chunks, source_format=source_format)
        try:
            if playback.task is None:
                raise RuntimeError("The playback owner did not admit its producer")
            await playback.task
            if self.__committed_media() is not media:
                raise OperationRevoked("The playback media changed before completion")
            if require_delivery and errors != tuple(
                    counters.get(key, 0) for key in ("tx_error", "tx_suppressed")):
                raise ApplicationRejected("Announcement audio could not be transmitted")
        finally:
            await playback.stop()

    def start_hold_music(
        self, reference: str, audio: Callable[[str], AudioStream], *,
        on_error: Callable[[Exception], None], name: str,
    ) -> None:
        if not reference or not self.has_media or (self.__hold_music is not None and self.__hold_music.current):
            return
        self.__hold_music = self.__committed_media().output_playback.start(
            self.__host, lambda: audio(reference), repeat=True, on_error=on_error, name=name
        )

    async def stop_hold_music(self) -> None:
        """Drain the original lease even if a successor starts during the wait."""
        playback, self.__hold_music = self.__hold_music, None
        if playback is not None:
            await playback.stop()

    def discard_output(self) -> None:
        # A cancelled action is not allowed to clear a successor's output.
        if self.current and (media := self.__media(self.__receipt())) is not None:
            media.discard_output()

    def __acquire_digits(self, source: DtmfSource) -> DtmfAcquisition:
        receipt = self.__receipt()
        return receipt.session.dtmf_input.acquire(self.__host, source=source)

    def digits(self) -> ApplicationDigits:
        source = DtmfSource.CALLEE if self.__host.outgoing else DtmfSource.CALLER
        return ApplicationDigits(self.__acquire_digits(source))

    async def send_digits(self, digits: str, *, duration_ms: int, gap_ms: int) -> SentDigits:
        receipt = self.__receipt()
        media = self.__media(receipt)
        def require_media() -> None:
            current = self.__receipt()
            if current.media is not media or not self.answered:
                raise OperationRevoked("The application's media owner changed")
        if media is None or not await send_dtmf_sequence(digits,
                duration_ms=duration_ms, gap_ms=gap_ms, schedule=media.schedule_dtmf,
                require_current=require_media, clock=_runtime(receipt.session).clock):
            raise ApplicationRejected("The negotiated media owner could not send keypad input")
        return {"call_id": self.facts.call_id, "generation": self.facts.generation,
            "digits": digits, "sent": len(digits)}

    async def forward(self, destination: str, *, on_failure: str = "resume", trunk_id: str = "",
                      ringing_timeout: float | None = None,
                      selection: DestinationSelection | None = None) -> asyncio.Task[TransferResult]:
        receipt = self.__receipt()
        if self.outgoing:
            raise ApplicationRejected("Forward is supported for incoming automation calls")
        routing = self.__routing
        if routing is None:
            raise ApplicationRejected("The call routing runtime is unavailable")
        # A successful forward deliberately supersedes this capability. The
        # common route owns admission and its accepted work after this await.
        admitted = await routing.forward(receipt,
            selection.require_destination(destination) if selection is not None else DestinationSelection(destination),
            on_failure=on_failure, trunk_id=trunk_id, ringing_timeout=ringing_timeout)
        return admitted.task

    def capture(self, callback: Callable[[bytes, AudioFormat], None]) -> Callable[[], None]:
        receipt = self.__receipt()
        def receive(pcm: bytes, format: AudioFormat) -> None:
            if receipt.current:
                callback(pcm, format)
        media = self.__media(receipt)
        if media is None:
            raise ApplicationRejected("The application has no committed media")
        return media.observe_pcm(receive)

    def menu(self) -> CallIVR:
        return CallIVR(self.__start_playback, self.__acquire_digits(DtmfSource.CALLER))

    def record(self, kind: CallActivityKind, **facts: Unpack[CallActivityFacts]) -> None:
        receipt = self.__receipt()
        if kind not in self.__events:
            raise ValueError("The application cannot publish this activity")
        receipt.session.record_activity(kind, **facts)

    def finish(self, intent: TerminationIntent) -> bool:
        if not isinstance(intent, TerminationIntent):
            raise TypeError("Application completion requires a canonical intention")
        try:
            receipt = self.__receipt()
        except OperationRevoked:
            return False
        return receipt.terminate_if_current(intent) is not None

    async def terminate(self, intent: TerminationIntent) -> bool:
        if not isinstance(intent, TerminationIntent):
            raise TypeError("Application completion requires a canonical intention")
        if not self.current:
            return False
        task = self.__receipt().terminate_if_current(intent)
        if task is None:
            return False
        await async_wait_for_cleanup(task)
        return True


class ApplicationPolicy(Protocol):
    """The lifecycle run and drained by one host, without owning that host."""

    @property
    def call(self) -> ApplicationCall: ...
    async def run(self) -> None: ...
    def stopping(self, reason: str) -> None: ...
    async def close(self) -> None: ...


async def install_application(application: ApplicationInstallerHost[_Media], driver: ApplicationDriver[_Media], *,
                              destination_id: str, publish_connection: ApplicationConnectionPublisher[_Media],
                              membership_change: ApplicationMembership[_Media] | None = None) -> _Media:
    session = application.session
    registry = _runtime(session)
    application.require_current()
    driver.require_current()
    operation = session.executor.admit("application_media", scope="application_media", replace=True)
    previous_connection = registry.resource_for(session.call_id, "relay")
    previous_dial = session.artifacts.dial_attempt
    prepared: PreparedApplication[_Media] | None = None
    receipt: ApplicationCommitReceipt | None = None
    retirement: asyncio.Task[None] | None = None

    def validate() -> None:
        operation.require_current()
        application.require_current()
        driver.require_current()
        if membership_change is not None:
            membership_change.validate()

    async def complete(intent: TerminationIntent) -> None:
        if not isinstance(intent, TerminationIntent):
            raise TypeError("An application completion requires TerminationIntent")
        if receipt is not None:
            receipt.terminate_if_current(intent)

    try:
        candidate = await driver.prepare_application(complete, validate_source=validate)
        prepared = candidate
        validate()

        def publish(media: _Media) -> None:
            nonlocal receipt, retirement
            validate()
            if membership_change is not None:
                membership_change.publish(media)
            application.publish_media(media)
            retirement = publish_connection(session, media,
                previous_connection=previous_connection)
            receipt = ApplicationCommitReceipt.capture(session, application, media=media)
            application.commit_receipt = receipt
            previous_control = application.prepared_control
            if previous_dial is not None and previous_control is not None:
                previous_dial.retire_for_application(receipt, previous_control, destination_id)

        with SessionHandoff(registry, session) as handoff:
            handoff.preserve(application, "media", "invite", "answered", "commit_receipt")
            if membership_change is not None:
                membership_change.preserve(handoff)
            operation.commit(lambda: candidate.commit(publish=publish))

        committed_receipt = receipt
        if committed_receipt is None:
            raise RuntimeError("Application publication did not capture its attachment")
        committed_media = prepared.media

        async def finish_accepted() -> _Media:
            try:
                committed_receipt.require_current()
                await driver.answer(connected_party=application.connected_party,
                    route_kind=application.owner, media=committed_media)
                committed_receipt.require_current()
                application.answered = True
                driver.activate_membership()
                if membership_change is not None:
                    await membership_change.retire(committed_media, application.connected_party,
                        connection_retirement=retirement)
                elif retirement is not None:
                    await async_wait_for_cleanup(retirement)
                return committed_media
            except BaseException:
                committed_receipt.terminate_if_current(TerminationIntent(TerminalReason.MEDIA_ERROR,
                    detail="application_connection_failed"))
                raise

        accepted = session.create_task(finish_accepted(),
            name=f"application-accepted:{operation.operation_id}")
        return await async_wait_for_owned_task(accepted)
    except BaseException:
        if prepared is not None and not prepared.committed:
            rollback = session.create_cleanup_task(prepared.rollback(),
                name=f"application-rollback:{operation.operation_id}")
            await async_wait_for_cleanup(rollback)
        raise
    finally:
        operation.finish()


_Policy = TypeVar("_Policy")


class PolicyHost(ApplicationHost, Protocol[_Policy]):
    """The concrete host's policy slot; publication does not create an owner."""

    policy: _Policy | None


def bind_application_policy(host: PolicyHost[_Policy], factory: Callable[[ApplicationCall], _Policy], *,
                            events: Iterable[CallActivityKind] = (),
                            routing: ApplicationRoutePort | None = None) -> _Policy:
    """Compose a policy once while its exact attachment is being published."""
    call = ApplicationCall(host, events=events, routing=routing)
    policy = factory(call)
    host.policy = policy
    return policy
