"""Pending inbound SIP route decision handling."""

from __future__ import annotations

import logging
import asyncio
from contextvars import copy_context

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError



from .call_projection import (
    observe_phone_leg_projection,
    publish_bridge_projection,
    publish_phone_projection,
)
from .endpoint_lifecycle import call_registry
from .call_state import validate_call_snapshot
from .fsm import CallState, TerminalReason
from .pbx_trace import trace_call
from .runtime_data import endpoint_directory, preferred_browser_phone
from .service_errors import service_error as _service_error

_LOGGER = logging.getLogger(__name__)


async def async_release_pending_fork(hass, registry, call_id, decision):
    """Retire fork branches before the next route may claim their accounts."""
    route = registry.artifact_for(call_id, "pending_route")
    if route is None or not route.get("ring_group_endpoint_ids"):
        return False
    session = registry.get_session(call_id)
    if session is None or not session.live:
        raise ServiceValidationError("The call ended before routing")
    token = session.token
    previous = route.get("forward_handoff")
    if previous is not None and not previous.done():
        raise ServiceValidationError("The ringing call is already being forwarded")
    handoff = asyncio.get_running_loop().create_future()
    route["forward_handoff"] = handoff
    try:
        set_pending_route_decision(hass, {**decision, "call_id": call_id, "action": "forward"})
        await asyncio.wait_for(handoff, timeout=5.0)
        session.ensure_live(token)
        previous = registry.task_for(call_id, "forward")
        if previous is not None and previous is not asyncio.current_task() and not previous.done():
            await asyncio.gather(previous, return_exceptions=True)
        session.ensure_live(token)
    except BaseException:
        if route.get("forward_handoff") is handoff:
            route.pop("forward_handoff", None)
        if not handoff.done():
            handoff.cancel()
        raise
    return True


def ensure_ring_group_phone_not_declined(route: dict, endpoint_id: str) -> None:
    """Keep explicit decline policy identical for answering and pickup admission."""
    if endpoint_id in route.get("declined_endpoint_ids", set()):
        raise _service_error(
            "this phone endpoint has already declined the ring-group call",
            "ring_group_phone_already_declined",
        )


def set_pending_route_decision(hass: HomeAssistant, data: dict, *, _proposal_window=None) -> None:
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
    if action in {"forward", "bridge"} and not destination:
        raise _service_error(
            f"{action} requires destination",
            "route_destination_required",
        )
    registry = call_registry(hass)
    route = registry.artifact_for(call_id, "pending_route")
    if _proposal_window is not None and (
            route is None or route.get("proposals") is not _proposal_window):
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
    future = route.get("future")
    if future is None or future.done():
        raise _service_error(
            f"SIP route for call_id {call_id} is no longer decidable",
            "route_not_decidable",
            call_id=call_id,
        )
    from .ringing_policy import validate_ringing_timeout
    ringing_timeout = validate_ringing_timeout(data.get("ringing_timeout"), inherit=True)
    endpoint_id = str(data.get("endpoint_id") or "").strip()
    selected_trunk_id = ""
    if data.get("trunk_id"):
        from .trunk_selection import resolve_trunk_selector

        selected_trunk_id = resolve_trunk_selector(hass, str(data["trunk_id"]))
    if action in {"forward", "bridge"}:
        from .collected_forward_policy import validate_pending_collected_route

        validate_pending_collected_route(hass, data, trunk_id=selected_trunk_id)
    ring_endpoint_ids = tuple(
        str(value or "").strip()
        for value in (route.get("ring_group_endpoint_ids") or ())
        if str(value or "").strip()
    )
    selected_endpoint = (
        endpoint_directory(hass).get(endpoint_id)
        if endpoint_id
        else preferred_browser_phone(hass)
    )
    if action in {"answer_ha", "decline", "busy", "cancel"} and not endpoint_id:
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
    if (
        ring_endpoint_ids
        and endpoint_id in ring_endpoint_ids
        and action in {"decline", "busy", "cancel"}
    ):
        declined = route.setdefault("declined_endpoint_ids", set())
        declined.add(endpoint_id)
        registry.record_route(
            call_id,
            action="decline" if action == "cancel" else action,
            source=f"phone:{endpoint_id}",
        )
        registry.release_endpoint_claim(call_id, endpoint_id)
        app_reason = str(data.get("decline_reason") or "").strip() or (
            TerminalReason.BUSY.value
            if action == "busy"
            else TerminalReason.DECLINED.value
        )
        state = CallState.BUSY.value if action == "busy" else "declined"
        session = registry.get_session(call_id)
        if session is not None:
            observe_phone_leg_projection(
                hass,
                registry,
                session,
                endpoint_id,
                state,
                leg_id=f"browser:{endpoint_id}",
                peer_name=getattr(route.get("invite"), "caller", ""),
                direction="incoming", reason=app_reason, terminal_reason=app_reason,
                origin="self", sip_status_code=486 if action == "busy" else 603,
                last_sip_event="SIP_RESPONSE",
            )
        if set(ring_endpoint_ids).issubset(declined):
            future.set_result(
                {
                    "action": "decline",
                    "endpoint_id": endpoint_id,
                    "decline_reason": app_reason,
                }
            )
        return
    choice = {
        "action": action,
        "destination": destination,
        "status": int(data.get("status") or 0),
        "reason": str(data.get("reason") or "").strip(),
        "decline_reason": str(data.get("decline_reason") or "").strip(),
        "endpoint_id": endpoint_id,
        "media_client_id": str(data.get("media_client_id") or "").strip(),
        "send_video": bool(data.get("send_video", False)),
        **({"accept_video": bool(data["accept_video"])} if "accept_video" in data else {}),
        **({"on_failure": data["on_failure"]} if "on_failure" in data else {}),
        **({"trunk_id": selected_trunk_id} if selected_trunk_id else {}),
        **({"ringing_timeout": ringing_timeout} if ringing_timeout is not None else {}),
        **({"_collected_local_only": True} if data.get("_collected_local_only") else {}),
    }
    if _proposal_window is None and native_window is not None:
        if route.get("proposals") is not native_window:
            raise _service_error("The initial routing window has ended", "route_not_decidable", call_id=call_id)
        proposal_context = copy_context()
        submitted = dict(data)
        native_window.submit(execution.route_actor, choice, lambda: proposal_context.run(
            set_pending_route_decision, hass, submitted, _proposal_window=native_window))
        return
    if selected_trunk_id:
        session = registry.get_session(call_id)
        if session is not None:
            session.update_metadata(outbound_trunk_id=selected_trunk_id)
    # Each accepted route replaces this attempt's override. Missing means
    # inherit, so a later unrelated destination cannot retain an old limit.
    if action in {"default", "answer_ha", "forward", "bridge"}:
        session = registry.get_session(call_id)
        if session is not None:
            session.update_metadata(route_ringing_timeout=ringing_timeout)
    registry.record_route(
        call_id,
        action=action,
        destination=destination,
        source="automation",
    )
    if action in {"forward", "bridge"}:
        session = registry.sessions.get(registry.resolve_session_id(call_id))
        if session is not None:
            session = registry.transition(
                call_id,
                state=CallState.CONNECTING.value,
                owner="router",
                callee=destination,
                expected_revision=session.revision,
                expected_owner=session.owner,
            )
    future.set_result(choice)
    invite = route.get("invite")
    session = registry.get_session(call_id)
    if (
        action == "answer_ha"
        and invite is not None
        and getattr(invite, "send_format", None) is not None
        and not route.get("defer_answer_projection", False)
    ):
        if session is not None:
            session = registry.transition(
                call_id, state=CallState.CONNECTING.value,
                expected_generation=session.generation,
            )
        if session is not None:
            publish_phone_projection(
                hass,
                session, endpoint_id, peer_name=getattr(invite, "caller", ""),
            direction="incoming",
            selected_tx_format=invite.send_format.audio_format.wire_token(),
            selected_rx_format=invite.recv_format.audio_format.wire_token(),
            selected_tx_rtp_format=invite.send_format.wire_token(),
            selected_rx_rtp_format=invite.recv_format.wire_token(),
            audio_mode="full_duplex",
            sip_status_code=180,
            last_sip_event="SIP_RESPONSE",
            )
    elif action in {"forward", "bridge"} and getattr(invite, "send_format", None) is not None:
        if session is not None:
            publish_bridge_projection(
                hass,
                session, peer_name=getattr(invite, "caller", ""), direction="incoming",
            selected_tx_format=invite.send_format.audio_format.wire_token(),
            selected_rx_format=invite.recv_format.audio_format.wire_token(),
            selected_tx_rtp_format=invite.send_format.wire_token(),
            selected_rx_rtp_format=invite.recv_format.wire_token(),
            audio_mode="full_duplex",
            sip_status_code=180,
            event_type="forwarding",
            last_sip_event="SIP_RESPONSE",
            )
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
    if not session.live or registry.forward_call is None or not destination:
        return False
    token, owner, state = session.token, session.owner, session.state

    async def forward():
        if (not registry.is_generation_current(token.call_id, token.generation)
                or session.owner != owner or session.state != state):
            return
        try:
            context = registry.event_context(token.call_id)
            task = await registry.forward_call(call_id=token.call_id, destination=destination,
                expected_state=context.state if context else "",
                expected_sequence=context.sequence if context else 0, on_failure=on_failure)
            if isinstance(task, asyncio.Task) and task is not asyncio.current_task():
                from .forward_plan import await_forward_result
                return await await_forward_result(task)
        except asyncio.CancelledError:
            raise
        except Exception:
            from .endpoint_session import TerminationIntent

            _LOGGER.exception("Group fallback failed call_id=%s", token.call_id)
            if registry.is_generation_current(token.call_id, token.generation):
                registry.request_termination(token.call_id, TerminationIntent("route_failed"), generation=token.generation)

    return session.create_task(forward(), name=f"group-fallback:{session.revision}")
