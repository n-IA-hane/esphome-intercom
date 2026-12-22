# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Queue waiting policy attached to the shared call/media/forward owners."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import ClassVar, TYPE_CHECKING, TypedDict

from ....core.task_cleanup import async_wait_for_cleanup
from ....pbx.plan.directory import DirectoryService
from ....apps.queue import Queue, QueueFallback
from ....apps.queue.entry import QueueEntry
from ....apps.queue.coordinator import QueueAdmissionRefused, QueueCoordinator, QueueTicket
from ...runtime.entry import get_queue_manager
from ...runtime.entry import call_runtime_artifacts as call_registry, require_runtime_data
from ....pbx.call.causes import TerminalReason
from ....pbx.call.session import CleanupStage, SessionHandoff
from ..local_application import attach_local_application
from ...media.local_application import LocalCallApplication, ApplicationRef
from ....pbx.plan.routing import RouteAction
from ....pbx.call.route_receipt import TransferResult
from ....core.trace import trace_call
from ...runtime.queues import QueueRouting
from .queue_services import queue_cause_text

if TYPE_CHECKING:
    from ....pbx.call.session import CallSession


_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class QueueCall(LocalCallApplication):
    """HA ticket/participation adapter; the waiting policy owns no host objects."""

    owner: ClassVar[str] = "queue"
    ticket: QueueTicket = field(kw_only=True)
    manager: QueueCoordinator = field(kw_only=True)
    routing: QueueRouting = field(kw_only=True)
    waiter: asyncio.Task[None] | None = None
    _close_task: asyncio.Task[None] | None = None
    policy: Queue | None = None
    ringing_timeout: float | None = None
    entry_task: asyncio.Task[TransferResult] | None = None

    @property
    def detached(self):
        return self.policy is not None and self.policy.detached

    @detached.setter
    def detached(self, value):
        self.policy.detached = bool(value)

    def route_resolved(self, destination):
        self.ticket.continue_to(destination)

    async def reenter_route(self, decision, invite, local_ip):
        if decision.action is not RouteAction.QUEUE:
            return None
        return await transfer_queue_application(self.hass, self.session, invite,
            decision.entry, local_ip, self)

    async def stop_music(self):
        if self.policy is not None:
            await self.policy.call.stop_hold_music()

    def start_music(self):
        self.policy.start_music()

    async def release_media_for_forward(self):
        await self.stop_music()
        await super().release_media_for_forward()

    async def resume(self):
        await self.policy.resume()

    async def close(self, reason: str) -> None:
        """Join the same physical retirement for hangup and concurrent handoff."""
        policy = self.policy
        if policy is None:
            self.manager.finish(self.ticket, reason=reason)
            return
        if self._close_task is None:
            policy.stopping(reason)
            self._close_task = self.session.create_cleanup_task(policy.close(),
                name=f"queue-retire:{self.ticket.entry_id}")
        await async_wait_for_cleanup(self._close_task)

    async def run(self) -> None:
        """Start policy only after the captured installing route has finished."""
        if self.entry_task is not None:
            await asyncio.shield(self.entry_task)
        await self.policy.run()


def _bind_queue_policy(application: QueueCall) -> None:
    from ..application_host import bind_application_policy
    from .queue_services import QueueServices
    bind_application_policy(application, lambda call: Queue(call, QueueServices(call,
        application.hass, application.session, application.manager, application.ticket,
        application.routing, application.ringing_timeout)),
        routing=require_runtime_data(application.hass).application_route)


def _start_queue_runner(application: QueueCall) -> None:
    ticket = application.ticket
    application.waiter = application.session.create_task(application.run(),
        name=f"queue-waiter:{ticket.queue_id}:{ticket.entry_id}")


async def enter_queue_application(hass, request, local_ip):
    """Own queue admission and its fallback independently of source transport."""
    from ....pbx.plan.plan import ApplicationResult

    registry = call_registry(hass)
    session, decision, previous = request.session, request.decision, request.previous
    manager = get_queue_manager(hass)
    entry = QueueEntry.resolve(manager, decision.entry.service_identity(DirectoryService.QUEUE) if decision.entry else "",
        session.call_id, session.generation, request.source_endpoint_id or session.participants.source_endpoint_id)
    if entry is None:
        return ApplicationResult.refused(TerminalReason.NOT_FOUND)
    if require_runtime_data(hass).queue_route is None:
        return ApplicationResult.refused(TerminalReason.APPLICATION_FAILED, "queue_unavailable")
    session.configure_policy(ringing_timeout=decision.ringing_timeout)
    rejection = entry.rejection()
    if previous is not None and not (rejection is not None and entry.announces(rejection)):
        application = await previous.reenter_route(decision, request.source, local_ip)
        if application is not None:
            application.entry_task = request.entry_task
            _start_queue_runner(application)
            await previous.retire_for_route()
            return ApplicationResult.accepted(application)
    try:
        application = start_queue_application(hass, session, request.source,
            decision.entry, local_ip, entry=entry, previous=previous, local_source=request.participant,
            source_driver=request.source_driver, membership_change=request.membership_change,
            entry_task=request.entry_task)
    except QueueAdmissionRefused as error:
        rejection = error.rejection
        entry.refused(rejection)
        fallback = rejection.destination
        announce_exit = entry.announces(rejection)
        trace_call(_LOGGER, session.call_id,
            "Queue %s rejects admission: %s (reason=%s); %s", entry.queue.name,
            queue_cause_text(rejection.cause), rejection.cause,
            "fallback=" + fallback if fallback else "no fallback configured")
        if not fallback and not announce_exit:
            return ApplicationResult.refused(TerminalReason.BUSY, rejection.cause)
        registry.transition(session.call_id, owner="router",
            state="in_call" if request.already_answered else "ringing")
        application = attach_local_application(QueueAdmissionCall, hass, session,
            request.source, decision.entry, local_ip, local_source=request.participant, previous=previous,
            source_driver=request.source_driver, membership_change=request.membership_change,
            resource_key=f"queue_admission:{entry.queue.queue_id}:{session.call_id}", entry_task=request.entry_task)
        from ..application_host import bind_application_policy
        from .prompts import announce
        policy = manager.policy(entry.queue.queue_id)

        def continuation(call):
            async def play():
                await announce(call, hass, policy, rejection.cause.removeprefix("queue_"), entry.queue.name)
            return QueueFallback(call, fallback, entry.queue.queue_id, rejection.cause, play if announce_exit else None)

        bind_application_policy(application, continuation,
            routing=require_runtime_data(hass).application_route)
        if previous is not None:
            await previous.retire_for_route()
        session.create_task(application.run(), name="queue-admission-forward")
        return (ApplicationResult.accepted(application) if application.answered
                else ApplicationResult.deferred(application))
    # A queue always answers its admitted caller. During forwarding its
    # runner waits for this installing route, so publish the answer here
    # before the route returns its committed attachment receipt.
    if request.already_answered or request.entry_task is not None:
        await application.answer()
    if previous is not None:
        await previous.retire_for_route()
    return (ApplicationResult.accepted(application) if application.answered
        else ApplicationResult.deferred(application))


class QueueApplicationInputs(TypedDict):
    """Resolved host inputs shared by initial entry and atomic queue transfer."""

    ticket: QueueTicket
    manager: QueueCoordinator
    routing: QueueRouting
    ringing_timeout: float | None


def _queue_application_policy(session: CallSession, ticket: QueueTicket,
        manager: QueueCoordinator, routing: QueueRouting) -> QueueApplicationInputs:
    """Carry one admitted policy through initial and transactional queue entry."""
    return {"ticket": ticket, "manager": manager, "routing": routing,
            "ringing_timeout": session.policy.ringing_timeout}


def start_queue_application(hass, session, invite, contact, local_ip, *, entry: QueueEntry, previous=None, local_source=None, source_driver=None, membership_change=None, entry_task: asyncio.Task[TransferResult] | None = None) -> QueueCall:
    """Enter a queue through inbound routing or the same forwarding dispatcher."""
    registry = call_registry(hass)
    manager = entry.coordinator
    routing = require_runtime_data(hass).queue_route
    if routing is None:
        raise ValueError("The queue runtime has not been composed")
    with SessionHandoff(registry, session):
        ticket = entry.admit()
        session = registry.transition(session.call_id, owner="queue", state="in_call" if previous and previous.answered else "ringing",
                                      callee=contact.display_name, route_kind="queue")
        registry.set_pending_invite(invite.call_id, invite)
        application = attach_local_application(QueueCall, hass, session, invite, contact, local_ip,
            previous=previous, local_source=local_source, source_driver=source_driver,
            membership_change=membership_change, entry_task=entry_task,
            **_queue_application_policy(session, ticket, manager, routing))
        _bind_queue_policy(application)
        _start_queue_runner(application)
    return application


@dataclass(slots=True)
class QueueAdmissionCall(LocalCallApplication):
    """Keep the caller while a rejected admission plays its prompt or forwards."""
    owner: ClassVar[str] = "router"
    policy: QueueFallback | None = None
    entry_task: asyncio.Task[TransferResult] | None = None

    async def run(self) -> None:
        """Continue only after the exact route which installed this fallback."""
        if self.entry_task is not None:
            await asyncio.shield(self.entry_task)
        await self.policy.run()

    async def close(self, _reason):
        return None

    async def resume(self):
        self.require_current()


async def transfer_queue_application(hass, session, invite, contact, local_ip, previous):
    """Stage a distinct queue instance before committing its ticket and slot."""
    from ....pbx.call.application_receipt import ApplicationCommitReceipt

    registry = call_registry(hass)
    manager = previous.manager
    target = ApplicationRef("queue", contact.service_identity(DirectoryService.QUEUE))
    if previous.ref == target:
        raise ValueError("A call cannot re-enter the same queue")
    retained, route = previous.commit_receipt, session.artifacts.route_token
    retained.require_retained_for(route)
    with manager.transferring(previous.ticket, target.identity) as ticket:
        key = f"prepared_queue:{target.identity}:{session.call_id}"
        next_app = QueueCall(hass, session, invite, contact, local_ip,
            media=previous.media, answered=previous.answered, playback=previous.playback,
            local_source=previous.local_source, source_client=previous.source_client,
            source_driver=previous.source_driver, outgoing=previous.outgoing,
            resource_key=key, **_queue_application_policy(session, ticket, manager, previous.routing))
        resource = session.add_resource(key, next_app, lambda _reason: manager.rollback_transfer(ticket), stage=CleanupStage.MEDIA)
        try:
            await previous.stop_music()
            if previous.commit_receipt is not retained:
                raise RuntimeError("The retained queue attachment changed during preparation")
            retained.require_retained_for(route)
            old = next(item for item in session.resources if item.name == previous.resource_name and item.value is previous)
            if registry.resource_for(session.call_id, "queue") is not previous:
                raise RuntimeError("The queue application changed during preparation")
            with SessionHandoff(registry, session) as handoff:
                handoff.preserve(old, "name")
                handoff.preserve(resource, "name", "closer")
                handoff.preserve(previous, "resource_key", "media", "detached")
                handoff.preserve(next_app, "resource_key", "commit_receipt")
                registry.transition(session.call_id, owner="queue", state="in_call" if previous.answered else "ringing",
                                    callee=contact.display_name, route_kind="queue")
                manager.commit_transfer(previous.ticket, ticket)
                old.name = f"retired_queue:{previous.ref.identity}:{session.call_id}"
                resource.name = f"queue:{session.call_id}"
                resource.closer = next_app.close
                previous.resource_key, next_app.resource_key = old.name, resource.name
                previous.detached = True
                previous.media = None
                session.control.bind_application(next_app)
                if next_app.media is not None:
                    handoff.preserve(next_app.media, "application", "on_dtmf", "on_dtmf_fallback", "private_dtmf")
                    next_app.media.bind_application(next_app)
                next_app.commit_receipt = ApplicationCommitReceipt.capture(session, next_app)
                _bind_queue_policy(next_app)
            return next_app
        except BaseException:
            if session.live:
                session.release_resource(key, value=next_app)
            raise
