from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
import contextlib
import inspect
from dataclasses import dataclass, field
from typing import Any

from homeassistant.core import HomeAssistant

from .call_scope import take_pending_route
from .endpoint_session import TerminationInitiator, TerminationIntent
from .endpoint_termination import EndpointTerminationHandler
from .fsm import TerminalReason, sip_public_state
from .media_ports import release_media_reservation
from .outbound_attempts import OutboundLeg, async_cleanup_outbound_attempts
from .runtime_data import call_runtime_artifacts

_CAPTURE_ADMISSION = object()

@dataclass(frozen=True, slots=True)
class RouteAbortIntent:
    reason: TerminalReason
    action: str = "terminate"
    sip_status: int = 0
    sip_reason: str = ""
    detail: str = ""

    def __post_init__(self):
        if not isinstance(self.reason, TerminalReason):
            raise TypeError("Route abort requires a closed TerminalReason")


class RouteFailure(RuntimeError):
    """A failed operation reports its cause separately from diagnostic text."""

    def __init__(self, reason: TerminalReason, *, detail=""):
        if not isinstance(reason, TerminalReason):
            raise TypeError("Route failure requires a closed TerminalReason")
        self.reason, self.detail = reason, str(detail or "")
        super().__init__(self.detail or reason.value)


@dataclass(slots=True)
class RouteAbortContext:
    hass: HomeAssistant
    registry: Any
    call_id: str
    settle: Callable[..., None] | None = None
    attempts: Sequence[OutboundLeg] = ()
    consume_source: bool = False
    resume_callee: str = ""
    resume_route_kind: str = ""
    transition_resume: bool = False
    publish_resume: Callable[[], bool | None | Awaitable[bool | None]] | None = None
    resume_owner: str = "ha_softphone"
    resume_state: str = "ringing"
    resume_control: object | None = None
    route_control: object | None = None
    retained_frame_connection: object | None = None
    pending_route: Any = field(default=_CAPTURE_ADMISSION, repr=False)
    route_token: Any = field(default=_CAPTURE_ADMISSION, repr=False)
    session: Any = field(init=False, repr=False)

    def __post_init__(self):
        # This is the operation's admission, before it can suspend. A late
        # abort must never reacquire authority by resolving its old call_id.
        if self.route_control is None:
            session = self.registry.get_session(self.registry.resolve_session_id(self.call_id))
            self.route_control = session.control if session is not None else None
        self.session = self.route_control.session if self.route_control is not None else None
        if self.pending_route is _CAPTURE_ADMISSION:
            self.pending_route = (self.session.artifacts.pending_route
                                  if self.session is not None else None)
        if self.route_token is _CAPTURE_ADMISSION:
            self.route_token = (self.session.artifacts.route_token
                                if self.session is not None else None)

    def current(self, control=None):
        session = self.session
        return (session is not None and session.live and not session.absorbed_into_call_id
            and self.registry.get_session(self.registry.resolve_session_id(self.call_id),
                generation=session.generation) is session
            and session.control is (control if control is not None else self.route_control)
            and session.artifacts.route_token is self.route_token
            and (session.artifacts.pending_route is None
                 or session.artifacts.pending_route is self.pending_route))


async def async_abort_route(
    context: RouteAbortContext,
    intent: RouteAbortIntent,
) -> bool:
    hass, registry, call_id = context.hass, context.registry, context.call_id
    active_control = context.route_control
    terminal = None
    try:
        if not context.current(active_control):
            return False
        take_pending_route(hass, call_id)
        if context.settle is not None:
            context.settle(sip_public_state(intent.reason), intent.reason)
            if not context.current(active_control):
                return False

        from .local_softphone_runtime import local_softphone_bridge

        bridge = local_softphone_bridge(hass)
        if (
            bridge is not None
            and (local_call := bridge.get_call(call_id)) is not None
            and not (intent.action in {"resume", "cleanup"}
                and context.retained_frame_connection is not None
                and registry.resource_for(call_id, "browser_connection") is context.retained_frame_connection)
        ):
            with contextlib.suppress(Exception):
                bridge.hangup(call_id, local_call.caller_endpoint_id)

        action = intent.action
        artifacts = call_runtime_artifacts(hass).artifacts_for(call_id)
        if action == "resume" and artifacts is not None and artifacts.trunk_closed:
            action = "terminate"
        if action == "resume":
            current = registry.sessions.get(registry.resolve_session_id(call_id))
            if context.transition_resume:
                if not context.current(active_control):
                    return False
                current = registry.transition(
                    call_id,
                    state=context.resume_state,
                    owner=context.resume_owner,
                    control=context.resume_control,
                    callee=context.resume_callee,
                    route_kind=context.resume_route_kind,
                    expected_revision=current.revision,
                    expected_control=current.control,
                )
                if current is None:
                    return False
                active_control = current.control
            if context.publish_resume is not None:
                result = context.publish_resume()
                if inspect.isawaitable(result):
                    result = await result
                if not context.current(active_control):
                    return False
                if result is not False:
                    return True
                # A released receiver may now be busy or unavailable. The
                # original source still needs the same terminal cleanup.
                action = "terminate"
            else:
                return True
        if action == "cleanup":
            return False

        status = intent.sip_status or (486 if action == "busy" else 480)
        if context.consume_source:
            registry.take_pending_invite(call_id)
            media = registry.take_media(call_id, provisional=True)
            release_media_reservation(media)
            terminal = (
                TerminationIntent.bye(
                    intent.reason,
                    TerminationInitiator.ROUTING,
                    response_status=status, detail=intent.detail,
                )
                if media is not None and bool(media.get("final_response_sent", True))
                else TerminationIntent.final_response(
                    intent.reason, status, response_reason=intent.sip_reason, detail=intent.detail,
                )
            )
        else:
            terminal = (
                TerminationIntent.final_response(
                    intent.reason, intent.sip_status, response_reason=intent.sip_reason, detail=intent.detail,
                )
                if intent.sip_status
                else TerminationIntent(intent.reason, detail=intent.detail)
            )
    finally:
        try:
            bridge_client = registry.sip_client_for(registry.bridge_for(call_id)[1])
            attempts = [attempt for attempt in context.attempts
                if attempt.client is not bridge_client
                and (context.current(active_control) or registry.client_leg_for(attempt.client) is None)]
            await async_cleanup_outbound_attempts([], attempts)
        finally:
            # A terminating route worker cannot join itself. Drain its attempts
            # before publishing terminal state, including caller cancellation.
            if terminal is not None and context.current(active_control):
                await EndpointTerminationHandler(hass).terminate(call_id, terminal,
                    generation=context.session.generation)
    return False
