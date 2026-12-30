# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Session-owned no-answer defaults applied to committed call state."""

from __future__ import annotations

from ...drivers.sip.dialog_observations import confirmed_client_for


from ...pbx.call.session import CallToken
from ...pbx.call.causes import TerminalReason


import asyncio
from collections.abc import Awaitable, Callable
import logging

from .automation_routing import matches_call
from .call_deadlines import CallDeadline
from ...pbx.dial.dial_attempt import DialAttempt
from ..presentation.occurrence_events import fire_call_occurrence
from ...pbx.call.snapshots import CallPrecondition
from ...pbx.call.application_receipt import ApplicationCommitReceipt
from ...pbx.call.route_receipt import ForwardAdmissionReceipt, TransferResult
from ...pbx.plan.errors import PlanAdmissionError
from ...pbx.call.queries import has_ringing_destination
from ...pbx.call.phases import SessionPhase
from ...pbx.call.termination import TerminationIntent
from .inbound import SIP_ROUTE_DECISION_TIMEOUT
from ...pbx.account.phone_policy import DestinationKind, PhonePolicy
from ...pbx.plan.ringing_policy import resolve_ringing_timeout
from ..runtime.entry import registration_data, runtime_data


_LOGGER = logging.getLogger(__name__)
_TIMER = "deadline:phone_policy"
_DECISION = "deadline:phone_policy_decision"


def apply_phone_policy_state(hass, token: CallToken, *, forwarding: bool = False) -> None:
    """Arm one deadline from the committed call state, before HA delivery."""
    runtime = runtime_data(hass)
    registry = runtime.sip if runtime is not None else None
    if registry is None:
        return
    session = registry.get_session(token.call_id, generation=token.generation)
    if session is None or not session.live:
        return
    if session.policy.application_ringing_owned:
        return
    dial = session.artifacts.dial_attempt
    route = session.artifacts.forward_claim
    owns_deadline = (
        route is session.artifacts.route_token and route is not None and route.current
        or isinstance(dial, DialAttempt) and dial.session is session and dial.routing_current
        or registry.resource_for(session.call_id, "browser_paging") is not None
    )
    if owns_deadline or forwarding or not has_ringing_destination(session):
        for name in (_TIMER, _DECISION):
            deadline = registry.resource_for(session.call_id, name)
            if deadline is not None:
                deadline.cancel()
        if session.policy.ringing_target is not None:
            session.configure_policy(ringing_target=None)
        return
    if session.route_kind in {"group", "ring", "ring_group", "conference"}:
        return
    if (session.route_kind == "transfer"
            and (forward := registry.task_for(session.call_id, "forward")) is not None
            and not forward.done()):
        # The forward task owns the target's configured answer deadline.
        return
    endpoint_id = str(session.participants.dest_endpoint_id
                      or session.participants.target_endpoint_id or "")
    endpoint = runtime.endpoints.get(endpoint_id) if endpoint_id else runtime.endpoints.resolve(session.callee)
    if endpoint is None and not session.control.ringing_participants():
        return
    target_id = endpoint.endpoint_id if endpoint is not None else ""
    target = (target_id, session.callee)
    if session.policy.ringing_target == target:
        return
    for name in (_TIMER, _DECISION):
        deadline = registry.resource_for(session.call_id, name)
        if deadline is not None:
            deadline.cancel()
    # Snapshot even an unset rule, so a later settings edit cannot affect a
    # call that was already ringing before that edit.
    session.configure_policy(ringing_target=target)
    policy = endpoint.policy if endpoint is not None else PhonePolicy()
    timeout = resolve_ringing_timeout(runtime.transport_config, account=endpoint,
        override=session.policy.ringing_timeout)
    if timeout is None:
        return
    token, control, callee = session.token, session.control, session.callee

    def current():
        candidate = registry.get_session(token.call_id, generation=token.generation)
        if (candidate is not session or not session.live or session.control is not control
                or not has_ringing_destination(session, target_id) or session.callee != callee):
            return False
        destination_id = registry.bridge_link_for(token.call_id)
        return confirmed_client_for(registry, destination_id or token.call_id) is None

    async def execute(sequence, precondition):
        context = registry.event_context(token.call_id)
        if not current() or not precondition.matches(session) or context is None or context.sequence != sequence:
            return
        destination = policy.no_answer
        if destination is None or destination.kind is DestinationKind.HANGUP:
            registry.request_termination(
                token.call_id, TerminationIntent(TerminalReason.NO_ANSWER),
                generation=token.generation,
            )
            return
        try:
            route = runtime.forwarding
            if route is None:
                raise RuntimeError("SIP forwarding is unavailable")
            registry.record_route(session.call_id, action="attempt", destination=endpoint.name,
                                  source="phone", reason=TerminalReason.NO_ANSWER)
            await _forward_phone_failure(hass, route, session, endpoint, destination,
                                         on_failure="terminate", precondition=precondition)
        except Exception:
            _LOGGER.exception("Phone no-answer route failed call_id=%s", token.call_id)
            context = registry.event_context(token.call_id)
            if current() and context is not None and context.sequence == sequence:
                registry.request_termination(token.call_id, TerminationIntent(TerminalReason.ROUTE_FAILED), generation=token.generation)

    def commit(sequence, precondition):
        if current():
            task = session.create_task(execute(sequence, precondition), name="phone-policy-fallback")
            # Session.create_task is the existing task/cleanup owner.
            return task
        return None

    def expired():
        if not current():
            return
        context = registry.event_context(token.call_id)
        if context is None:
            return
        sequence = context.sequence
        precondition = CallPrecondition.capture(session)
        def published(event):
            if not current() or not precondition.matches(session):
                return
            interested = any(
                matches_call(event, options, hass=hass)
                and (options.get("for") is None or options["for"].total_seconds() <= timeout)
                for options in registration_data(hass).unanswered_trigger_filters.values()
            )
            if interested:
                decision = CallDeadline(registry, session, f"{_DECISION}:{session.call_id}", lambda: commit(sequence, precondition))
                decision.arm(registry.clock, SIP_ROUTE_DECISION_TIMEOUT)
            else:
                commit(sequence, precondition)

        fire_call_occurrence(hass, "ringing_timeout_requested", scope="phone_policy",
            call_id=token.call_id, endpoint_id=target_id,
            details={"reason": "no_answer", "timeout": timeout}, on_published=published)

    deadline = CallDeadline(registry, session, f"{_TIMER}:{session.call_id}", expired)
    deadline.arm(registry.clock, timeout)


def phone_failure_target(hass, destination):
    if destination.kind is DestinationKind.MOBILE:
        raise ValueError("A linked number requires an account")
    target_endpoint = runtime_data(hass).endpoints.get(destination.target)
    return (f"voicemail.{destination.target}" if destination.kind is DestinationKind.VOICEMAIL
        else target_endpoint.username if target_endpoint is not None else destination.target)


async def _forward_phone_failure(hass, route, session, endpoint, destination, *, on_failure,
                                 precondition=None, expected_state="", expected_sequence=0):
    """Keep the configured number, line and selection on the same routing operation."""
    linked = None
    if destination.kind is DestinationKind.MOBILE:
        from ..sip.linked_number import linked_number_resolver
        from ...pbx.plan.routing import RouteAction

        linked = linked_number_resolver(hass, session.policy.outbound_trunk_id)(endpoint, destination.target)
        if linked.action is not RouteAction.TRUNK:
            raise PlanAdmissionError(linked.refusal or TerminalReason.UNAVAILABLE,
                                     "The selected number or outgoing line is unavailable")
    return await route.forward(
        call_id=session.call_id,
        destination=linked.target if linked else phone_failure_target(hass, destination),
        on_failure=on_failure,
        precondition=precondition, expected_state=expected_state, expected_sequence=expected_sequence,
        trunk_id=linked.trunk_id if linked else "",
        selection=linked.selection if linked else None, configured_number=linked is not None,
    )


def dispatch_phone_failure(hass, session, endpoint, destination, *, on_failure="terminate",
                           failed_forward: ForwardAdmissionReceipt | None = None,
                           restore_source: Callable[[], Awaitable[ApplicationCommitReceipt | None]] | None = None) -> asyncio.Task | None:
    """Continue the retained caller after one failed destination leg.

    The SIP watcher returns before the shared forwarder retires that watcher.
    The new work remains a task of the same session and generation.
    """
    if (destination is None or destination.kind is DestinationKind.HANGUP
            or session is None or not session.live
            or session.route_kind in {'group', 'ring', 'ring_group', 'conference'}):
        return None
    if session.phase is SessionPhase.ESTABLISHED and failed_forward is None:
        return None
    runtime = runtime_data(hass)
    if runtime is None or runtime.forwarding is None:
        return None
    route = runtime.forwarding
    registry = runtime.sip
    if failed_forward is not None and not (
        failed_forward.session is session and failed_forward.operation is not None
        and failed_forward.operation.current
        and session.artifacts.route_token is failed_forward.operation
        and registry.task_for(session.call_id, 'forward') is failed_forward.task
        and failed_forward.task is asyncio.current_task()
    ):
        return None
    key = (endpoint.endpoint_id, destination.kind.value, destination.target)
    attempted = tuple(session.policy.failure_routes)
    if key in attempted or len(attempted) >= 8:
        return None
    try:
        operation = session.executor.admit("phone-failure", scope="phone-failure")
    except RuntimeError:
        return None
    path = (*attempted, key)
    operation.commit(lambda: session.configure_policy(failure_routes=path))
    token, phase = session.token, session.phase
    async def forward():
        nonlocal operation
        current_phase = phase
        route_token = session.artifacts.route_token
        receipt = None
        precondition = CallPrecondition.capture(session)
        try:
            if not operation.current or session.phase is not phase:
                return
            if restore_source is not None:
                receipt = await restore_source()
                if (not isinstance(receipt, ApplicationCommitReceipt)
                        or receipt.session is not session or not receipt.current):
                    return
                # Restoration returned the exact application publication. It
                # may replace control, so the restored owner admits its own
                # continuation instead of renewing the old route by generation.
                operation.finish()
                operation = session.executor.admit("phone-failure", scope="phone-failure", replace=True)
                current_phase = session.phase
                route_token = session.artifacts.route_token
            context = registry.event_context(token.call_id)
            precondition = CallPrecondition.capture(session)
            task = await _forward_phone_failure(
                hass, route, session, endpoint, destination, on_failure=on_failure,
                expected_state=context.state if context else '',
                expected_sequence=context.sequence if context else 0,
            )
            if task is not None:
                # The admitted route now owns the next Dial. Its own failure
                # may start another policy step while this task awaits the
                # chain; the previous admission must not hold that scope.
                operation.finish()
                route_token = session.artifacts.route_token
                from ...pbx.plan.outcomes import await_forward_result
                return await await_forward_result(task)
        except Exception as error:
            if (operation.current and session.phase is current_phase
                    and session.artifacts.route_token is route_token
                    and precondition.matches(session)):
                # The original application may already own the call again
                # when the next destination cannot even be offered.
                if (isinstance(error, PlanAdmissionError) and on_failure == "resume"
                        and isinstance(receipt, ApplicationCommitReceipt) and receipt.current):
                    return TransferResult("failed_resumed", reason=error.cause.value, cause=error.cause)
                operation.terminate(TerminationIntent(TerminalReason.ROUTE_FAILED))
            _LOGGER.exception('Phone failure route failed call_id=%s', token.call_id)
        finally:
            operation.finish()
            # Guard cycles until this entire diversion has settled. A later
            # request in the same conversation may try the same account again.
            if session.live and session.policy.failure_routes == path:
                session.configure_policy(failure_routes=attempted)
    return session.create_task(forward(), name=f'phone-failure-route:{len(attempted)}')
