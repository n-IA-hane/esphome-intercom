"""Queue waiting policy attached to the shared call/media/forward owners."""

from __future__ import annotations
from .fsm import TerminalReason


import asyncio
import logging
from contextlib import aclosing
from dataclasses import dataclass
from typing import ClassVar

from .call_queues import QueueExit, get_queue_manager
from .endpoint_lifecycle import call_registry
from .endpoint_session import CleanupStage, TerminationIntent, SessionHandoff
from .local_application import LocalCallApplication, ApplicationRef, attach_local_application
from .roster import RosterEntry
from .router import RouteAction, RouteDecision
from .pbx_trace import trace_call


_LOGGER = logging.getLogger(__name__)
_QUEUE_CAUSE_TEXT = {
    "queue_removed": "queue was removed",
    "queue_disabled": "queue is disabled",
    "queue_timeout": "maximum waiting time expired",
    "queue_no_agents": "no agents are available",
    "queue_full": "queue capacity reached",
}


@dataclass(slots=True)
class QueueCall(LocalCallApplication):
    owner: ClassVar[str] = "queue"
    ticket: object = None
    manager: object = None
    waiter: asyncio.Task | None = None
    music: asyncio.Task | None = None
    detached: bool = False
    policy_snapshot: object = None
    ringing_timeout: float | None = None

    async def before_route(self):
        await self.stop_music()

    def queue_admission(self, manager, queue_id):
        return None if self.ticket.queue_id == queue_id else manager.admission_rejection(queue_id)

    def record_queue_continuation(self, destination):
        if self.ticket.exit is not None:
            from .call_queues import QueueExit
            previous = self.ticket.exit
            self.ticket.exit = QueueExit(previous.cause, previous.disposition, destination)

    async def reenter_route(self, decision, invite, local_ip):
        from .router import RouteAction
        if decision.action is not RouteAction.QUEUE:
            return None
        return await transfer_queue_application(self.hass, self.session, invite,
            decision.entry, local_ip, self)

    def policy(self):
        try:
            return self.manager.policy(self.ticket.queue_id)
        except ValueError:
            return getattr(self.ticket, "policy", None) or self.policy_snapshot

    async def stop_music(self):
        if self.music is not None:
            task, self.music = self.music, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if self.media is not None:
            self.media.discard_output()

    def start_music(self):
        policy = self.policy()
        if not policy.hold_media or self.music is not None or self.media is None:
            return

        async def play():
            from .announcement_media import async_audio_stream
            while self.session.live and not self.detached:
                async with aclosing(async_audio_stream(self.hass, policy.hold_media)) as stream:
                    await self.media.play_pcm_stream(stream)
                await self.media.tx_queue.join()
        self.music = self.session.create_task(play(), name="queue-hold-media")

    async def release_media_for_forward(self):
        await self.stop_music()
        await super().release_media_for_forward()

    async def resume(self):
        if not self.session.live or self.detached:
            return
        if self.answered and self.media is None:
            await self.answer()
        self.start_music()
        self.ticket.changed.set()

    async def close(self, reason):
        await self.stop_music()
        if reason == "forwarded":
            self.detached = True
            winner = str(self.session.metadata.get("dest_endpoint_id") or self.session.metadata.get("endpoint_id") or "")
            if winner not in self.ticket.reserved:
                winner = ""
            queue_id = self.ticket.queue_id
            if winner:
                self.manager.connected(self.ticket, winner)
                def begin_wrap_up(reason):
                    self.manager.complete_conversation(self.ticket, winner, reason)
                call_registry(self.hass).own_resource(
                    self.session.call_id, f"queue_conversation:{queue_id}:{self.ticket.entry_id}:{self.session.call_id}", winner, begin_wrap_up,
                    stage=CleanupStage.OBSERVER, generation=self.session.generation)
            else:
                departure = self.ticket.exit or QueueExit("transferred", destination=self.session.callee)
                self.manager.finish(self.ticket, queue_exit=QueueExit(departure.cause, "forwarded", departure.destination))
            self.ticket.changed.set()
            return
        self.manager.finish(self.ticket, reason=reason)

    async def _fallback(self, policy, reason):
        fallback = policy.fallback_for(reason)
        if self.session.live:
            # Queue admission is a separate operation outcome. Preserve its
            # cause even when the conversation's terminal cause is canonical.
            self.ticket.exit = QueueExit(reason, destination=fallback)
        if fallback and self.session.live:
            trace_call(_LOGGER, self.session.call_id, "Queue %s selects fallback %s: %s (reason=%s)",
                       self.session.callee, fallback, _QUEUE_CAUSE_TEXT.get(reason, reason), reason)
            task = await call_registry(self.hass).forward_call(call_id=self.session.call_id,
                destination=fallback, on_failure="terminate")
            if task is not None:
                await asyncio.shield(task)
        elif self.session.live:
            trace_call(_LOGGER, self.session.call_id, "Queue %s has no fallback: %s (reason=%s); ending the call",
                       self.session.callee, _QUEUE_CAUSE_TEXT.get(reason, reason), reason)
            await call_registry(self.hass).terminate_call_wait(self.session.call_id,
                reason=(TerminalReason.TIMEOUT if reason == "queue_timeout" else
                        TerminalReason.UNAVAILABLE if reason in {
                            "queue_no_agents", "queue_disabled", "queue_removed", "queue_full"}
                        else TerminalReason.PROTOCOL_ERROR), detail=reason)

    async def run(self):
        registry = call_registry(self.hass)
        no_agent_since = None
        try:
            from .runtime_data import call_runtime_artifacts
            installing = call_runtime_artifacts(self.hass).task_for(self.session.call_id, "forward")
            if installing is not None and installing is not asyncio.current_task():
                await asyncio.shield(installing)
            await self.answer()
            self.start_music()
            while self.session.live and not self.detached:
                definition = self.manager.resolve(self.ticket.queue_id)
                policy = self.policy()
                if self.manager.closed:
                    await registry.terminate_call_wait(self.session.call_id,
                        intent=TerminationIntent(TerminalReason.RUNTIME_SHUTDOWN, public_state="idle"))
                    return
                if definition is None:
                    await self._fallback(policy, "queue_removed")
                    return
                now = self.manager.clock()
                if not policy.enabled or (self.ticket.deadline is not None and now >= self.ticket.deadline):
                    await self._fallback(policy, "queue_disabled" if not policy.enabled else "queue_timeout")
                    return
                source_endpoint_id = self.session.metadata.get("source_endpoint_id", "")
                online_agents = self.manager.has_online_agents(
                    definition.queue_id, exclude_endpoint_id=source_endpoint_id)
                if online_agents:
                    no_agent_since = None
                elif no_agent_since is None:
                    no_agent_since = now
                if no_agent_since is not None and now - no_agent_since >= policy.no_agent_wait:
                    await self._fallback(policy, "queue_no_agents")
                    return
                members = self.manager.claim_turn(self.ticket)
                if members:
                    from .duration_policy import resolve_service_timeout

                    endpoints = [self.manager.endpoints.get(identity) for identity in members]
                    entry = RosterEntry(id=f"queue-attempt:{definition.queue_id}", name=definition.name,
                        ha_bridge=True, metadata={"group_type": "ring",
                            "members": [endpoint.username for endpoint in endpoints if endpoint],
                            "ring_policy": {"step_timeout": resolve_service_timeout(self.hass, "contact_step_timeout")}})
                    decision = RouteDecision(RouteAction.GROUP, target=definition.name, entry=entry)
                    from .ringing_policy import resolve_ringing_timeout, cap_ringing_timeout
                    from .runtime_data import require_runtime_data
                    budget = resolve_ringing_timeout(require_runtime_data(self.hass).transport_config,
                        override=self.ringing_timeout if self.ringing_timeout is not None else policy.ring_timeout)
                    try:
                        task = await registry.forward_call(call_id=self.session.call_id, destination=definition.name,
                            on_failure="resume", _resolved_decision=decision,
                            _ring_timeout=cap_ringing_timeout(budget,
                                self.ticket.deadline - now if self.ticket.deadline is not None else None),
                            _queue_offer=(self.manager, self.ticket))
                        if task is not None:
                            await asyncio.shield(task)
                    finally:
                        self.manager.release_attempt(self.ticket)
                    if self.detached or not self.session.live:
                        return
                self.ticket.changed.clear()
                remaining = (self.ticket.deadline - self.manager.clock()
                    if self.ticket.deadline is not None else policy.retry_delay)
                if no_agent_since is not None:
                    remaining = min(remaining, policy.no_agent_wait - (self.manager.clock() - no_agent_since))
                try:
                    await asyncio.wait_for(self.ticket.changed.wait(), timeout=max(0.01, min(policy.retry_delay, remaining)))
                except TimeoutError:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            if self.session.live:
                await registry.terminate_call_wait(self.session.call_id, reason=TerminalReason.APPLICATION_FAILED, detail='queue_failed')
            raise
        finally:
            if not self.detached:
                self.manager.finish(self.ticket)


async def route_queue_call(runtime, invite, decision, registry, source_endpoint):
    """Admit a queue ticket before answering through the existing local owner."""
    from .inbound_routing.local import _claim_source
    from .sip_listener import SipInviteResult
    manager = get_queue_manager(runtime.hass)
    queue = manager.resolve(decision.entry.metadata["queue_id"]) if manager is not None else None
    if queue is None:
        return SipInviteResult(404, "Not Found", to_tag="")
    if busy := await _claim_source(hass=runtime.hass, registry=registry, invite=invite,
                                   source_endpoint=source_endpoint, state="ringing", route_kind="queue"):
        return busy
    session = registry.upsert(invite.call_id, state="ringing", owner="queue", caller=invite.caller,
                             callee=queue.name, route_kind="queue")
    session.update_metadata(route_ringing_timeout=decision.ringing_timeout)
    try:
        start_queue_application(runtime.hass, session, invite, decision.entry, runtime.local_ip)
    except ValueError:
        rejection = manager.admission_rejection(queue.queue_id)
        if rejection is None:
            raise
        reason = rejection.cause
        manager.record_rejection(queue.queue_id, session.call_id, session.generation, reason)
        fallback = rejection.destination
        trace_call(
            _LOGGER, session.call_id,
            "Queue %s rejects admission: %s (reason=%s); %s",
            queue.name, _QUEUE_CAUSE_TEXT.get(reason, reason), reason,
            "fallback=" + fallback if fallback else "no fallback configured",
        )
        if fallback:
            registry.transition(session.call_id, owner="router", state="ringing")
            registry.set_pending_invite(session.call_id, invite)
            app = QueueAdmissionCall(runtime.hass, session, invite, decision.entry, runtime.local_ip,
                                     resource_key=f"queue_admission:{session.call_id}")
            registry.own_resource(session.call_id, app.resource_name, app, app.close,
                                  stage=CleanupStage.MEDIA, generation=session.generation)
            session.control.bind_application(app)
            token = session.token
            async def route_fallback():
                from homeassistant.exceptions import ServiceValidationError
                try:
                    task = await registry.forward_call(call_id=session.call_id, destination=fallback, on_failure="terminate")
                    if task is not None:
                        await asyncio.shield(task)
                except ServiceValidationError:
                    if session.owns(token):
                        raise
            session.create_task(route_fallback(), name="queue-admission-forward")
            return SipInviteResult(180, "Ringing", to_tag="", defer_final=True)
        return SipInviteResult(486, "Busy Here", to_tag="")
    return SipInviteResult(180, "Ringing", to_tag="", defer_final=True)


def _queue_application_policy(session, ticket, manager):
    """Carry one admitted policy through initial and transactional queue entry."""
    return {"ticket": ticket, "manager": manager, "policy_snapshot": ticket.policy,
            "ringing_timeout": session.metadata.get("route_ringing_timeout")}


def start_queue_application(hass, session, invite, contact, local_ip, *, previous=None, local_source=None):
    """Enter a queue through inbound routing or the same forwarding dispatcher."""
    registry = call_registry(hass)
    manager = get_queue_manager(hass)
    queue_id = contact.metadata["queue_id"]
    ticket = manager.enqueue(queue_id, session.call_id, session.generation)
    session = registry.transition(session.call_id, owner="queue", state="in_call" if previous and previous.answered else "ringing",
                                  callee=contact.display_name, route_kind="queue")
    registry.set_pending_invite(invite.call_id, invite)
    application = attach_local_application(QueueCall, hass, session, invite, contact, local_ip,
                                           previous=previous, local_source=local_source,
                                           **_queue_application_policy(session, ticket, manager))
    application.waiter = session.create_task(application.run(), name=f"queue-waiter:{queue_id}:{ticket.entry_id}")
    return application


@dataclass(slots=True)
class QueueAdmissionCall(LocalCallApplication):
    """Retain an unanswered caller solely for an existing fallback route."""
    owner: ClassVar[str] = "router"

    async def close(self, _reason):
        return None

    async def resume(self):
        self.require_current()


async def transfer_queue_application(hass, session, invite, contact, local_ip, previous):
    """Stage a distinct queue instance before committing its ticket and slot."""
    registry = call_registry(hass)
    manager = get_queue_manager(hass)
    target = ApplicationRef("queue", contact.metadata["queue_id"])
    if previous.ref == target:
        raise ValueError("A call cannot re-enter the same queue")
    ticket = manager.prepare_transfer(previous.ticket, target.identity)
    key = f"prepared_queue:{target.identity}:{session.call_id}"
    next_app = QueueCall(hass, session, invite, contact, local_ip,
        media=previous.media, answered=previous.answered, playback=previous.playback,
        local_source=previous.local_source, source_client=previous.source_client,
        resource_key=key, **_queue_application_policy(session, ticket, manager))
    resource = session.add_resource(key, next_app, lambda _reason: manager.rollback_transfer(ticket), stage=CleanupStage.MEDIA)
    try:
        await previous.stop_music()
        session.ensure_live()
        old = next(item for item in session.resources if item.name == previous.resource_name and item.value is previous)
        if registry.resource_for(session.call_id, "queue") is not previous:
            raise RuntimeError("The queue application changed during preparation")
        with SessionHandoff(registry, session) as handoff:
            handoff.preserve(old, "name")
            handoff.preserve(resource, "name", "closer")
            registry.transition(session.call_id, owner="queue", state="in_call" if previous.answered else "ringing",
                                callee=contact.display_name, route_kind="queue")
            manager.commit_transfer(previous.ticket, ticket, notify=False)
            old.name = f"retired_queue:{previous.ref.identity}:{session.call_id}"
            resource.name = f"queue:{session.call_id}"
            resource.closer = next_app.close
            previous.resource_key, next_app.resource_key = old.name, resource.name
            previous.detached = True
            previous.media = None
            session.control.bind_application(next_app)
            if next_app.media is not None:
                next_app.media.on_dtmf = next_app.handle_dtmf
        next_app.waiter = session.create_task(next_app.run(), name=f"queue-waiter:{target.identity}:{ticket.entry_id}")
        previous.ticket.changed.set()
        manager.publish_transfer(previous.ticket, ticket)
        return next_app
    except BaseException:
        manager.rollback_transfer(ticket)
        if session.live:
            session.release_resource(key, value=next_app)
        raise
