# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

from __future__ import annotations

from collections.abc import Awaitable, Callable
import inspect
from dataclasses import InitVar, dataclass, field, replace
from enum import Enum, auto
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..call.registry import CallRegistryOperations
    from ..call.control import CallControl
    from ..call.session import CallSession
    from ..call.leg_driver import LegDriver
    from ..call.operations import CallOperation, InitialRouteIdentity
    from ..call.pending_route import PendingRoute
    from .offers import DialOutcome


from ..call.termination import TerminationInitiator, TerminationIntent
from ..call.causes import TerminalReason
from ..call.observations import terminal_observation

class _Capture(Enum):
    CURRENT = auto()


@dataclass(frozen=True, slots=True)
class RouteAbortIntent:
    reason: TerminalReason
    action: str = "terminate"
    outcome: DialOutcome | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.reason, TerminalReason):
            raise TypeError("Route abort requires a closed TerminalReason")


class RouteFailure(RuntimeError):
    """A failed operation reports its cause separately from diagnostic text."""

    def __init__(self, reason: TerminalReason, *, detail: str = "", outcome: DialOutcome | None = None) -> None:
        if not isinstance(reason, TerminalReason):
            raise TypeError("Route failure requires a closed TerminalReason")
        self.reason, self.detail, self.outcome = reason, str(detail or ""), outcome
        super().__init__(self.detail or reason.value)


@dataclass(slots=True)
class RouteAbortContext:
    registry: CallRegistryOperations
    call_id: str
    settle: Callable[[str, TerminalReason], None] | None = None
    release_offers: Callable[[bool], Awaitable[None]] | None = None
    source_driver: LegDriver | None = None
    resume_callee: str = ""
    resume_route_kind: str = ""
    transition_resume: bool = False
    publish_resume: Callable[[], bool | None | Awaitable[bool | None]] | None = None
    resume_owner: str = 'browser_phone'
    resume_state: str = "ringing"
    resume_control: CallControl | None = None
    route_control: CallControl | None = None
    initial_pending: InitVar[PendingRoute | None | _Capture] = _Capture.CURRENT
    initial_token: InitVar[CallOperation | InitialRouteIdentity | None | _Capture] = _Capture.CURRENT
    pending_route: PendingRoute | None = field(init=False, repr=False)
    route_token: CallOperation | InitialRouteIdentity | None = field(init=False, repr=False)
    session: CallSession | None = field(init=False, repr=False)

    def __post_init__(
        self, initial_pending: PendingRoute | None | _Capture,
        initial_token: CallOperation | InitialRouteIdentity | None | _Capture,
    ) -> None:
        # This is the operation's admission, before it can suspend. A late
        # abort must never reacquire authority by resolving its old call_id.
        if self.route_control is None:
            session = self.registry.get_session(self.registry.resolve_session_id(self.call_id))
            self.route_control = session.control if session is not None else None
        self.session = self.route_control.session if self.route_control is not None else None
        if isinstance(initial_pending, _Capture):
            self.pending_route = self.session.artifacts.pending_route if self.session is not None else None
        else:
            self.pending_route = initial_pending
        if isinstance(initial_token, _Capture):
            self.route_token = self.session.artifacts.route_token if self.session is not None else None
        else:
            self.route_token = initial_token

    def current(self, control: CallControl | None = None) -> bool:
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
    registry, call_id = context.registry, context.call_id
    session = context.session
    active_control = context.route_control
    terminal = None
    prepared = None
    try:
        if session is None or not context.current(active_control):
            return False
        if context.pending_route is not None:
            context.pending_route.withdraw()
        if context.settle is not None:
            context.settle(terminal_observation(intent.reason), intent.reason)
            if not context.current(active_control):
                return False

        action = intent.action
        artifacts = registry.artifacts_for(call_id)
        if action == "resume" and artifacts is not None and artifacts.trunk_closed:
            action = "terminate"
        if action == "resume":
            if context.transition_resume:
                if not context.current(active_control):
                    return False
                resumed = registry.transition(
                    call_id,
                    state=context.resume_state,
                    owner=context.resume_owner,
                    control=context.resume_control,
                    callee=context.resume_callee,
                    route_kind=context.resume_route_kind,
                    expected_revision=session.revision,
                    expected_control=session.control,
                )
                if resumed is None:
                    return False
                active_control = resumed.control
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

        reported = intent.outcome.termination_intent if intent.outcome is not None else None
        terminal = reported or TerminationIntent(intent.reason,
            initiator=TerminationInitiator.ROUTING, detail=intent.detail)
        if action == "busy":
            terminal = replace(terminal, reason=TerminalReason.BUSY)
        if context.source_driver is not None:
            # Keep the destination's failure as evidence even when the caller
            # must receive the explicit busy decision instead of that response.
            prepared = context.source_driver.prepare_failure(
                terminal, intent.outcome, relay_response=action != "busy")
        if prepared is None and intent.outcome is not None:
            prepared = intent.outcome.prepare_observation(session)
    finally:
        still_current = context.current(active_control)
        # Revoke the original admission before any cancellation/network drain.
        # The captured adapter preparation cannot reacquire a later call.
        claimed = bool(terminal is not None and session is not None and still_current and registry.claim_termination(
            session.call_id, terminal, generation=session.generation,
            preparation=prepared))
        try:
            if context.release_offers is not None:
                await context.release_offers(still_current)
        finally:
            if claimed and terminal is not None and session is not None:
                await registry.terminate_call_wait(session.call_id, intent=terminal,
                    generation=session.generation)
    return False
