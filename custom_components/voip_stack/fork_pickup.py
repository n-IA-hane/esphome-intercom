"""One pickup operation on a live fork, with offer/answer transport drivers."""

from __future__ import annotations

import asyncio

from homeassistant.core import ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError

from .const import CALL_EVENT
from .runtime_data import require_runtime_data
from .session_cleanup import async_wait_for_cleanup


class ForkPickup:
    def __init__(self, call, endpoint, session, candidate, *, selection=None):
        self.call, self.endpoint, self.session, self.candidate = call, endpoint, session, candidate
        self.runtime = require_runtime_data(call.hass)
        self.registry = self.runtime.sip
        self.gate = self.registry.resource_for(session.call_id, "fork_answer")
        self.token = session.token
        self.selection = selection
        self.outcome = call.hass.loop.create_future()

    def require_current(self):
        if (self.registry.get_session(self.token.call_id, generation=self.token.generation) is not self.session
                or not self.session.owns(self.token) or self.gate is None or self.gate.closed):
            raise ServiceValidationError("The ringing group changed before pickup")

    @callback
    def changed(self, _event=None):
        if self.outcome.done():
            return
        if (self.registry.get_session(self.token.call_id, generation=self.token.generation) is not self.session
                or not self.session.live):
            self.outcome.set_result(False)
        elif self.session.state == "in_call" and self.session.metadata.get("dest_endpoint_id"):
            # An answered application caller remains in_call during routing.
            # Only the committed recipient settles this fork operation.
            self.outcome.set_result(
                self.session.metadata.get("dest_endpoint_id") == self.endpoint.endpoint_id)

    async def run(self):
        from .ringing_policy import resolve_ringing_timeout

        self.require_current()
        if self.endpoint.active_call_id or self.endpoint.dnd:
            raise ServiceValidationError("Choose an idle phone while the group is ringing")
        timeout = resolve_ringing_timeout(self.runtime.transport_config,
            account=self.endpoint, override=self.call.data.get("answer_timeout"))
        unsubscribe = self.call.hass.bus.async_listen(CALL_EVENT, self.changed)
        selected = False
        try:
            async with asyncio.timeout(timeout):
                await self.candidate.offer(self)
                self.changed()
                if not await asyncio.shield(self.outcome):
                    raise ServiceValidationError("Another phone answered or the caller ended")
                selected = True
                return self.session
        finally:
            unsubscribe()
            if not self.outcome.done():
                self.outcome.cancel()
            await self.candidate.close(self, selected)


class SipForkCandidate:
    def __init__(self):
        self.attempt = self.ticket = self.task = None

    async def offer(self, operation):
        from .peer_snapshot import async_build_peer_snapshot
        from .endpoint_routing import roster_from_peers
        from .phonebook_runtime import registered_roster_entries
        from .outbound_dial import async_dial_outbound_leg

        call, endpoint, session, registry, gate = (operation.call, operation.endpoint,
            operation.session, operation.registry, operation.gate)
        dialer = registry.component("endpoint_dialer")
        peers = await async_build_peer_snapshot(call.hass)
        entries = roster_from_peers(call.hass, peers, registered_roster_entries(call.hass))
        operation.require_current()
        if dialer is None:
            raise ServiceValidationError("The pickup destination is unavailable")
        self.attempt = attempt = dialer.prepare_outbound_leg(member=endpoint.username,
            peers=peers, roster_entries=entries, local_name=session.caller,
            invite=gate.invite, source_call_id=session.call_id,
            endpoint_id_override=endpoint.endpoint_id)
        if attempt is None:
            raise ServiceValidationError("The pickup phone has no reachable SIP destination")
        registry.claim_endpoint(session.call_id, endpoint.endpoint_id, role="group_candidate")
        attempt.pickup = True
        attempt.selection = operation.selection.redirected(endpoint.username) if operation.selection is not None else None
        gate.attempts.append(attempt)

        async def dial():
            def observed(state):
                if gate.on_leg_state is not None:
                    gate.on_leg_state(attempt, state)
            return await async_dial_outbound_leg(attempt, on_state=observed)

        self.task = session.create_task(dial(), name=f"pickup-callback-{endpoint.endpoint_id}")
        done, _ = await asyncio.wait((self.task, operation.outcome), return_when=asyncio.FIRST_COMPLETED)
        if operation.outcome in done or not (await self.task).answered:
            raise ServiceValidationError("The group changed or the pickup phone did not answer")
        self.ticket = gate.submit(endpoint.endpoint_id)
        self.ticket.payload = attempt
        self.ticket.finish(True)
        if not await asyncio.shield(self.ticket.selected):
            raise ServiceValidationError("Another phone answered the group first")

    async def close(self, operation, selected):
        from .outbound_attempts import async_close_outbound_leg

        if self.task is not None and not self.task.done():
            self.task.cancel()
            await async_wait_for_cleanup(asyncio.gather(self.task, return_exceptions=True))
        if selected or self.ticket is not None and self.ticket.accepted:
            return
        if self.ticket is not None:
            self.ticket.finish(False)
        if self.attempt is None:
            return
        await async_close_outbound_leg(self.attempt, bye_or_cancel=True)
        if self.attempt in operation.gate.attempts:
            operation.gate.attempts.remove(self.attempt)
        session, registry = operation.session, operation.registry
        if session.live:
            registry.remove_leg(session.call_id, self.attempt.client.dialog_ids.call_id)
        if (registry.get_session(operation.token.call_id, generation=operation.token.generation) is session
                and session.owns(operation.token)):
            registry.release_endpoint_claim(session.call_id, operation.endpoint.endpoint_id)


class BrowserForkCandidate:
    def __init__(self):
        self.route = self.previous = self.leg = self.projected = self.previous_state = None
        self.route_member_added = self.session_member_added = self.claim_added = False
        self.controller_before = {}
        self.previous_selection = None
        self.missing = object()

    async def offer(self, operation):
        from .route_decisions import ensure_ring_group_phone_not_declined
        from .outbound_attempts import BrowserLeg
        from .softphone_answer import async_answer_browser_call
        from .softphone_commands import async_resolve_browser_call_command

        call, endpoint, session, registry, gate = (operation.call, operation.endpoint,
            operation.session, operation.registry, operation.gate)
        self.route = route = session.artifacts.pending_route
        if route is None or route["future"].done():
            raise ServiceValidationError("The ringing group already selected an answer")
        ensure_ring_group_phone_not_declined(route, endpoint.endpoint_id)
        self.previous = next((leg for leg in gate.browser_legs if leg.endpoint_id == endpoint.endpoint_id), None)
        leg_id = f"browser:{endpoint.endpoint_id}"
        prior = session.legs.get(leg_id)
        if prior is not None:
            self.previous_state = (prior.state, prior.phase, prior.role, prior.endpoint_id)
            self.previous_selection = prior.selection
        selection = operation.selection.redirected(endpoint.username) if operation.selection is not None else None
        self.leg = BrowserLeg(endpoint.name, endpoint.endpoint_id, endpoint.name,
            endpoint.device_id, pickup=True, selection=selection)
        self.claim_added = endpoint.endpoint_id not in session.endpoint_claims
        registry.claim_endpoint(session.call_id, endpoint.endpoint_id, role="group_candidate")
        if self.previous is None:
            gate.browser_legs.append(self.leg)
        else:
            gate.browser_legs[gate.browser_legs.index(self.previous)] = self.leg
        self.route_member_added = endpoint.endpoint_id not in route.get("ring_group_endpoint_ids", ())
        if self.route_member_added:
            route["ring_group_endpoint_ids"] = (*route.get("ring_group_endpoint_ids", ()), endpoint.endpoint_id)
        self.session_member_added = endpoint.endpoint_id not in session.metadata.get("ring_endpoint_ids", ())
        if self.session_member_added:
            session.update_metadata(ring_endpoint_ids=(*session.metadata.get("ring_endpoint_ids", ()), endpoint.endpoint_id))
        try:
            registry.observe_leg(session.call_id, leg_id, role='ha_softphone',
                endpoint_id=endpoint.endpoint_id, state='ringing',
                generation=session.generation, selection=selection)
        finally:
            self.projected = session.legs.get(leg_id)
        answer = ServiceCall(call.hass, "voip_stack", "answer", {
            "device_id": endpoint.device_id, "call_id": session.call_id,
            "media_client_id": str(call.data.get("media_client_id") or ""),
            "send_video": bool(call.data.get("send_video", False)),
        }, context=call.context)
        command = await async_resolve_browser_call_command(call.hass, answer,
            endpoint_id=endpoint.endpoint_id, endpoint=endpoint)
        operation.require_current()
        if route["future"].done() or session.artifacts.pending_route is not route:
            raise ServiceValidationError("The ringing group already selected an answer")
        ensure_ring_group_phone_not_declined(route, endpoint.endpoint_id)
        self.controller_before = {key: session.metadata.get(key, self.missing)
            for key in ("ha_context", "controller_user_id", "controller_user_ids")}
        await async_answer_browser_call(call.hass, answer, command)

    async def close(self, operation, selected):
        from .call_activity import CallActivityKind
        from .fsm import TerminalReason
        if selected:
            return
        call, endpoint, session, registry, gate = (operation.call, operation.endpoint,
            operation.session, operation.registry, operation.gate)
        index = next((index for index, leg in enumerate(gate.browser_legs) if leg is self.leg), None)
        if self.leg is None or index is None:
            return
        if self.previous is None:
            gate.browser_legs.pop(index)
        else:
            gate.browser_legs[index] = self.previous
        if (registry.get_session(operation.token.call_id, generation=operation.token.generation) is not session
                or not session.owns(operation.token)):
            return
        leg_id = f"browser:{endpoint.endpoint_id}"
        restore_projection = (self.projected is not None and session.legs.get(leg_id) is self.projected
            and self.projected.state == "ringing")
        with registry.state_operation():
            if self.route_member_added and session.artifacts.pending_route is self.route:
                self.route["ring_group_endpoint_ids"] = tuple(item
                    for item in self.route["ring_group_endpoint_ids"] if item != endpoint.endpoint_id)
            if self.session_member_added:
                session.update_metadata(ring_endpoint_ids=tuple(item
                    for item in session.metadata.get("ring_endpoint_ids", ()) if item != endpoint.endpoint_id))
            if self.claim_added:
                session.record_activity(CallActivityKind.PARTICIPANT_RELEASED,
                    endpoint_id=endpoint.endpoint_id, cause=TerminalReason.CANCELLED)
                registry.release_endpoint_claim(session.call_id, endpoint.endpoint_id)
            if session.state != "in_call":
                for key, expected in (("ha_context", call.context), ("controller_user_id", call.context.user_id)):
                    if self.controller_before.get(key) is self.missing and session.metadata.get(key) == expected:
                        session.metadata.pop(key, None)
                controllers = session.metadata.get("controller_user_ids")
                if (isinstance(controllers, dict) and call.context.user_id
                        and controllers.get(endpoint.endpoint_id) == call.context.user_id):
                    before = self.controller_before.get("controller_user_ids", self.missing)
                    previous_user = before.get(endpoint.endpoint_id, self.missing) if isinstance(before, dict) else self.missing
                    if previous_user != call.context.user_id:
                        restored = dict(controllers)
                        if previous_user is self.missing:
                            restored.pop(endpoint.endpoint_id, None)
                        else:
                            restored[endpoint.endpoint_id] = previous_user
                        if restored or before is not self.missing:
                            session.metadata["controller_user_ids"] = restored
                        else:
                            session.metadata.pop("controller_user_ids", None)
            if restore_projection:
                self.projected.selection = self.previous_selection
                registry.restore_leg_state(session.call_id, self.projected,
                    self.previous_state, generation=operation.token.generation)
        if restore_projection:
            if self.previous_state is None:
                registry.remove_leg(session.call_id, leg_id)
