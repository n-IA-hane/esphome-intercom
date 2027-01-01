# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Pending inbound SIP route decision handling."""

from __future__ import annotations

from ...pbx.call.phases import LegKind
from ..sip.trunk_access import check_selection

import logging
import asyncio
from ...core.worker_tasks import WorkerTasks
from contextvars import copy_context

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError



from ...pbx.call.activity import CallActivityKind
from ..runtime.entry import call_runtime_artifacts as call_registry
from ..runtime.call_guards import validate_call_snapshot
from ...pbx.call.observations import CallState
from ...pbx.call.causes import TerminalReason
from ...core.trace import trace_call
from ..runtime.entry import endpoint_directory, preferred_browser_phone, require_runtime_data
from ...pbx.call.route_selection import DestinationSelection, RouteChoice
from ...pbx.dial.dial_fork import ForkRetirement
from ..runtime.errors import service_error as _service_error

_LOGGER = logging.getLogger(__name__)


async def async_release_pending_fork(hass, registry, call_id, decision, *, selection=None):
    """Await exact route revocation while its physical cleanup stays Call-owned."""
    route = registry.artifact_for(call_id, "pending_route")
    session = registry.get_session(call_id)
    if session is None or not session.live:
        raise ServiceValidationError("The call ended before routing")
    dial = session.artifacts.dial_attempt
    if route is None or dial is None or not dial.routing_current:
        return False
    token = session.token
    control = session.control
    predecessor = registry.task_for(call_id, "forward")
    previous_handoff = route.forward_handoff
    if previous_handoff is not None and not previous_handoff.done():
        raise ServiceValidationError("The ringing call is already being forwarded")
    handoff = asyncio.get_running_loop().create_future()
    route.forward_handoff = handoff
    accepted = False
    try:
        set_pending_route_decision(hass, {**decision, "call_id": call_id, "action": "forward"},
                                   selection=selection)
        accepted = True
        waiters_owner = WorkerTasks()
        terminated = waiters_owner.start(session.termination_started.wait(),
            name=f"route-retirement-source:{call_id}")
        try:
            waiters = {handoff, terminated}
            if predecessor is not None and predecessor is not asyncio.current_task():
                waiters.add(predecessor)
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
            session.ensure_live(token)
            if not handoff.done():
                if predecessor is not None and predecessor.done():
                    predecessor.result()
                raise ServiceValidationError("The preceding route ended without a retirement receipt")
            retirement = handoff.result()
        finally:
            await waiters_owner.close()
        session.ensure_live(token)
        if (session.control is not control or not isinstance(retirement, ForkRetirement)
                or not dial.owns_route_retirement(retirement)):
            raise ServiceValidationError("The call changed during route retirement")
        if predecessor is not None and predecessor is not asyncio.current_task():
            # Keep the predecessor supervised by the Call. Only its reusable
            # name is released; no later name lookup can join a successor.
            session.release_task_name("forward", predecessor)
    except BaseException:
        if not accepted:
            if route.forward_handoff is handoff:
                route.forward_handoff = None
            if not handoff.done():
                handoff.cancel()
        raise
    return True


def ensure_ring_group_phone_not_declined(route: dict, endpoint_id: str) -> None:
    """Keep explicit decline policy identical for answering and pickup admission."""
    if endpoint_id in route.declined_endpoint_ids:
        raise _service_error(
            "this phone endpoint has already declined the ring-group call",
            "ring_group_phone_already_declined",
        )


def set_pending_route_decision(hass: HomeAssistant, data: dict, *, selection=None,
                              termination_intent=None, _proposal_window=None, occurrence=None) -> None:
    """Apply an automation dial-plan decision to a pending inbound SIP route."""
    call_id = str(data.get("call_id") or "").strip()
    if not call_id:
        raise _service_error("call_id is required", "call_id_required")
    from .automation_context import current_execution

    execution = current_execution.get()
    native_window = (execution.route_window if execution is not None
                     and execution.active and execution.token.call_id == call_id else None)
    if _proposal_window is None and native_window is not None and native_window.closed:
        # A slower matching automation still runs its conditions and observer
        # actions, but cannot replace the already selected initial proposal.
        return
    action = str(data.get("action") or "default").strip().lower()
    destination = str(data.get("destination") or "").strip()
    selection = (selection.require_destination(destination) if selection is not None
                 else DestinationSelection(destination))
    if action in {"forward", "bridge"} and not destination:
        raise _service_error(
            f"{action} requires destination",
            "route_destination_required",
        )
    registry = call_registry(hass)
    route = registry.artifact_for(call_id, "pending_route")
    if _proposal_window is not None and (
            route is None or route.proposals is not _proposal_window):
        return
    if route is None:
        raise _service_error(
            f"no pending SIP route for call_id {call_id}",
            "pending_route_missing",
            call_id=call_id,
        )
    context = validate_call_snapshot(
        registry, call_id, expected_state=data.get("expected_state", ""),
        expected_sequence=data.get("expected_sequence", 0),
        endpoint_id=str(data.get("endpoint_id") or ""),
    )
    if action in {"forward", "bridge"} and context is not None and context.route_hops >= 8:
        raise _service_error(
            f"call_id {call_id} exceeded 8 routing hops",
            "route_hop_limit_exceeded",
            call_id=call_id,
            limit=8,
        )
    future = route.future
    if future is None or future.done():
        raise _service_error(
            f"SIP route for call_id {call_id} is no longer decidable",
            "route_not_decidable",
            call_id=call_id,
        )
    from ...pbx.plan.ringing_policy import validate_ringing_timeout
    ringing_timeout = validate_ringing_timeout(data.get("ringing_timeout"), inherit=True)
    endpoint_id = str(data.get("endpoint_id") or "").strip()
    selected_trunk_id = ""
    if data.get("trunk_id"):
        from ..sip.trunk_selection import resolve_trunk_selector

        selected_trunk_id = resolve_trunk_selector(hass, str(data["trunk_id"]))
    if action in {"forward", "bridge"}:
        def resolve_selected_destination():
            from ..directory.directory_runtime import routing_snapshot
            from ..runtime.entry import automation_commands, require_runtime_data

            runtime = require_runtime_data(hass)
            return automation_commands(hass).decide(call_id, selection.destination, routing_snapshot(runtime),
                trunk_id=selected_trunk_id)

        check_selection(hass, selection, resolve_selected_destination)
    ring_endpoint_ids = tuple(
        str(value or "").strip()
        for value in (route.ring_group_endpoint_ids or ())
        if str(value or "").strip()
    )
    # A refusal in the initial routing window belongs to the pending Call.
    # Answering or responding to an offered phone still needs that phone.
    initial_refusal = (action in {"decline", "busy", "cancel"}
                       and route.decision_scope is not None and route.decision_scope[0] == "initial"
                       and not ring_endpoint_ids and not data.get("media_client_id") and termination_intent is None)
    selected_endpoint = endpoint_directory(hass).get(endpoint_id) if endpoint_id else None
    if action in {"answer_ha", "decline", "busy", "cancel"} and not endpoint_id and not initial_refusal:
        selected_endpoint = preferred_browser_phone(hass)
        if selected_endpoint is None:
            raise _service_error(
                "Select a Home Assistant phone",
                "phone_selection_required",
            )
        endpoint_id = selected_endpoint.endpoint_id
    if ring_endpoint_ids and action == "answer_ha":
        if endpoint_id not in ring_endpoint_ids:
            raise _service_error(
                "ring-group answer requires one of its ringing phone endpoints",
                "ring_group_phone_required",
            )
        ensure_ring_group_phone_not_declined(route, endpoint_id)
    session = registry.get_session(call_id)
    dial = session.artifacts.dial_attempt if session is not None else None
    if (dial is not None and endpoint_id in ring_endpoint_ids
            and action in {"answer_ha", "decline", "busy", "cancel"}):
        if (data.get("expected_generation", session.generation) != session.generation
                or data.get("dial_id", dial.operation.operation_id) != dial.operation.operation_id):
            raise _service_error("The Dial changed before this document responded",
                "route_not_decidable", call_id=call_id)
        choice = RouteChoice(action=action, selection=selection,
            endpoint_id=endpoint_id, media_client_id=str(data.get("media_client_id") or "").strip(),
            status=int(data.get("status") or 0), reason=str(data.get("reason") or ""),
            decline_reason=str(data.get("decline_reason") or ""),
            send_video=bool(data.get("send_video", False)),
            accept_video=bool(data.get("accept_video", True)),
            termination_intent=termination_intent)
        try:
            accepted = dial.offers.respond(choice)
        except RuntimeError as error:
            raise _service_error("The Dial no longer accepts this answer", "route_not_decidable",
                call_id=call_id) from error
        if not accepted:
            raise _service_error("This document no longer owns an offered candidate",
                "route_not_decidable", call_id=call_id)
        if action != "answer_ha" and not choice.media_client_id:
            route.declined_endpoint_ids.add(endpoint_id)
        # A document result cannot release a shared account claim, decide the
        # account fallback, or resolve the source cancellation/rerouting future.
        # The Dial reducer owns those decisions after all candidates finish.
        registry.record_route(call_id, action=action, source=f"document:{choice.media_client_id}")
        return
    if (
        ring_endpoint_ids
        and endpoint_id in ring_endpoint_ids
        and action in {"decline", "busy", "cancel"}
    ):
        declined = route.declined_endpoint_ids
        declined.add(endpoint_id)
        app_reason = str(data.get("decline_reason") or "").strip() or (
            TerminalReason.BUSY.value
            if action == "busy"
            else TerminalReason.DECLINED.value
        )
        state = CallState.BUSY.value if action == "busy" else "declined"
        session = registry.get_session(call_id)
        # Releasing the claim and recording its outcome are one operation.
        # The projector must not observe a generic departure before it can
        # see why this particular ringing participant left the fork.
        with registry.state_operation():
            registry.record_route(call_id, action="decline" if action == "cancel" else action,
                                  source=f"phone:{endpoint_id}")
            registry.release_endpoint_claim(call_id, endpoint_id)
            if session is not None:
                registry.observe_leg(session.call_id, f'browser:{endpoint_id}', kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                    endpoint_id=endpoint_id, state=state, generation=session.generation,
                    cause=TerminalReason(app_reason), termination_intent=termination_intent)
        if set(ring_endpoint_ids).issubset(declined):
            future.set_result(RouteChoice(action="decline", endpoint_id=endpoint_id,
                decline_reason=app_reason, termination_intent=termination_intent))
        return
    choice = RouteChoice(
        action=action, selection=selection,
        status=int(data.get("status") or 0),
        reason=str(data.get("reason") or "").strip(),
        decline_reason=str(data.get("decline_reason") or "").strip(),
        endpoint_id=endpoint_id,
        media_client_id=str(data.get("media_client_id") or "").strip(),
        send_video=bool(data.get("send_video", False)),
        accept_video=bool(data.get("accept_video", True)),
        on_failure=str(data.get("on_failure") or ""),
        trunk_id=selected_trunk_id, ringing_timeout=ringing_timeout,
        fallback_to_original=bool(data.get("fallback_to_original")),
        fallback_destination=str(data.get("fallback_destination") or "").strip(),
        termination_intent=termination_intent,
    )
    if _proposal_window is None and native_window is not None:
        if route.proposals is not native_window:
            raise _service_error("The initial routing window has ended", "route_not_decidable", call_id=call_id)
        proposal_context = copy_context()
        submitted = dict(data)
        def commit_proposal():
            # A selected proposal may have waited for a higher priority actor.
            if occurrence is not None and not occurrence.current:
                return
            proposal_context.run(set_pending_route_decision, hass, submitted, selection=selection,
                termination_intent=termination_intent, _proposal_window=native_window, occurrence=occurrence)

        from .automation_context import current_rule_id
        native_window.submit(execution.route_actor, choice, commit_proposal, rule_id=current_rule_id())
        return
    session = registry.get_session(call_id)
    if session is None or not session.live:
        raise _service_error("The pending call has ended", "call_inactive", call_id=call_id)
    if (action in {"forward", "bridge"} and (choice.fallback_to_original or choice.fallback_destination)
            and route.decision_scope and route.decision_scope[0] == "initial"):
        from ...drivers.sip.sip_listener import SipInvite
        from ...pbx.plan.targets import initial_phone_fallback

        if isinstance(route.invite, SipInvite):
            # Recheck the winning proposal against live contacts, before
            # publishing its route, claiming an endpoint or sending an offer.
            resolved = initial_phone_fallback(choice, resolve_selected_destination(), endpoint_directory(hass), call_id)
            if resolved is not choice:
                trace_call(_LOGGER, call_id, "Selected phone %s is offline, using %s",
                    destination, resolved.destination or "the original destination")
                choice = resolved
                action, destination, selected_trunk_id = choice.action, choice.destination, choice.trunk_id
    control, route_token = session.control, session.artifacts.route_token
    dial = session.artifacts.dial_attempt
    # Complete the fallible publication before waking or revoking the old Dial.
    # A failed projection leaves its decision window, media and offers usable.
    with session.mutation_transaction():
        if selected_trunk_id:
            session.configure_policy(outbound_trunk_id=selected_trunk_id)
        # A missing override inherits instead of retaining the previous route's.
        if action in {"default", "answer_ha", "forward", "bridge"}:
            session.configure_policy(ringing_timeout=ringing_timeout)
        registry.record_route(call_id, action=action, destination=choice.selection.history_destination, source="automation")
        if action in {"forward", "bridge"}:
            registry.transition(
                call_id,
                state=CallState.CONNECTING.value,
                callee=DestinationSelection.shown_target(choice.selection, destination),
                expected_revision=session.revision,
                expected_control=session.control,
            )
        invite = route.invite
        if (action == "answer_ha" and getattr(invite, "send_format", None) is not None
                and not route.defer_answer_projection):
            registry.transition(call_id, state=CallState.CONNECTING.value,
                expected_generation=session.generation)
        elif (action in {"forward", "bridge"} and
                (route.forward_handoff is not None or getattr(invite, "send_format", None) is not None)):
            # Publish the accepted retirement before revoking the old Dial.
            # Its requesting forwarder will carry this same occurrence.
            session.record_activity(CallActivityKind.FORWARDING, destination=session.callee, source="automation")
    # Committed observers can end or replace this route synchronously.
    # Only the captured decision may revoke its Dial and wake its consumer.
    if (not session.live or registry.get_session(call_id) is not session
            or session.control is not control or session.artifacts.route_token is not route_token
            or session.artifacts.pending_route is not route or route.future is not future
            or future.done() or session.artifacts.dial_attempt is not dial):
        return
    if action in {"forward", "bridge", "cancel"}:
        if dial is not None:
            # Revoke the preparation's commit capability before notifying its
            # I/O waiters. An already captured READY can no longer win routing.
            if action in {"forward", "bridge"}:
                dial.request_route_retirement()
            else:
                dial.operation.revoke()
    future.set_result(choice)
    if action != "default" and _LOGGER.isEnabledFor(logging.DEBUG):
        from .automation_context import call_action_actor

        trace_call(
            _LOGGER, call_id,
            "Routing action accepted from %s: %s, destination=%s, phone=%s",
            call_action_actor(hass, call_id, logger=_LOGGER), action, destination or "unchanged",
            selected_endpoint.name if endpoint_id and selected_endpoint is not None else endpoint_id or "not specified",
        )


def dispatch_route_fallback(hass, session, destination, *, on_failure="terminate"):
    """Continue a failed group in its existing call after branch cleanup."""
    registry = call_registry(hass)
    route = require_runtime_data(hass).forwarding
    if not session.live or route is None or not destination:
        return False
    token, control, state = session.token, session.control, session.state

    async def forward():
        if (not registry.is_generation_current(token.call_id, token.generation)
                or session.control is not control or session.state != state):
            return
        try:
            context = registry.event_context(token.call_id)
            task = await route.forward(call_id=token.call_id, destination=destination,
                expected_state=context.state if context else "",
                expected_sequence=context.sequence if context else 0, on_failure=on_failure)
            if isinstance(task, asyncio.Task) and task is not asyncio.current_task():
                from ...pbx.plan.outcomes import await_forward_result
                return await await_forward_result(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            from ...pbx.call.termination import TerminationIntent

            _LOGGER.exception("Group fallback failed call_id=%s", token.call_id)
            if registry.is_generation_current(token.call_id, token.generation):
                registry.request_termination(token.call_id, TerminationIntent(TerminalReason.ROUTE_FAILED), generation=token.generation)

    return session.create_task(forward(), name=f"group-fallback:{session.revision}")
