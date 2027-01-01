# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Admit a forward against the current PBX owners, then hand the session one task."""

from __future__ import annotations

from ...sip.trunk_access import admit_selection, check_selection, external_number
from ....pbx.call.causes import TerminalReason
from ....core.task_cleanup import async_wait_for_owned_task
from ....pbx.call.operations import CallOperation, OperationRevoked


import asyncio
import logging
from contextvars import copy_context
from typing import TYPE_CHECKING
from dataclasses import replace


from ....pbx.call.activity import CallActivityKind
from ....pbx.call.snapshots import CallPrecondition
from ....pbx.plan.command_guards import validate_call_snapshot
from ....pbx.plan.errors import PlanAdmissionError
from ....pbx.plan.targets import route_rejection_cause
from ....pbx.dial.pickup_admission import PickupError
from ...runtime.entry import call_runtime_artifacts as _call_registry
from ...runtime.tasks import create_runtime_task
from ...directory.directory_runtime import roster_from_peers as _roster_from_peers
from .forward_operation import ForwardOperation, validate_resolved_pickup
from .endpoint_routing import logical_endpoint_for_member
from ....pbx.dial.forward_plan import ForwardAdmission, ForwardPlan, ForwardRequest
from ..forward_runtime import ForwardRuntime, ForwardSource
from ....pbx.call.route_receipt import ForwardAdmissionReceipt, TransferResult
from ...directory.peer_snapshot import async_build_peer_snapshot as _async_build_peer_snapshot
from ...directory.entries import registered_roster_entries as _registered_roster_entries
from ....pbx.dial.route_abort import (
    RouteAbortContext,
    RouteAbortIntent,
    async_abort_route,
)
from ....pbx.plan.routing import RouteAction
from ...runtime.entry import (
    call_runtime_artifacts,
    endpoint_directory,
)
from ....pbx.plan.trunk_policy import registry_external_call_denied

if TYPE_CHECKING:
    from ....pbx.bridge.membership import MembershipChange
    from ....pbx.runtime.registry import CallRegistry


_LOGGER = logging.getLogger(__name__)


_ADMISSION_CAUSES = {
    "call_id_destination_required": TerminalReason.INVALID_INPUT,
    "forward_failure_policy_invalid": TerminalReason.INVALID_INPUT,
    "call_hop_limit_exceeded": TerminalReason.ROUTE_FAILED,
    "route_hop_limit_exceeded": TerminalReason.ROUTE_FAILED,
    "external_calls_disabled": TerminalReason.FORBIDDEN,
    "call_inactive": TerminalReason.NOT_FOUND,
    "call_not_forwardable": TerminalReason.INVALID_INPUT,
    "call_forwarding": TerminalReason.BUSY,
    "call_changed_during_operation": TerminalReason.CANCELLED,
    "phone_self_target": TerminalReason.INVALID_INPUT,
    "destination_not_ha_phone": TerminalReason.NOT_FOUND,
}


def _admission_error(message, key, **values):
    # The code is presentation data. Admission always supplies a closed cause.
    return PlanAdmissionError(_ADMISSION_CAUSES[key], message, code=key, values=values)


class _ForwardRouteFailure(PlanAdmissionError):
    """The selected destination refused before the offer worker was started."""


def _routing_refusal(message, key, *, cause, **values):
    return _ForwardRouteFailure(cause, message, code=key, values=values)


def bind_forward_admission(runtime: ForwardRuntime, registry: CallRegistry) -> ForwardAdmission[MembershipChange]:
    """Bind the one forward executor to the endpoint occurrence that installed it."""
    from ...runtime.entry import sip_endpoint_runtime

    async def submit(request: ForwardRequest[MembershipChange]) -> ForwardAdmissionReceipt:
        return await async_admit_forward_request(runtime, request)

    return ForwardAdmission(registry, lambda: sip_endpoint_runtime(runtime.hass), submit)


async def async_admit_forward_request(
    runtime: ForwardRuntime,
    request: ForwardRequest[MembershipChange],
) -> ForwardAdmissionReceipt:
    """Accept one Call-owned preparation and return its supervised forward task.

    Acceptance is synchronous and precedes source acquisition or retirement.
    Cancelling this waiter cannot cancel accepted work; Call termination can.
    The preparation's capability retains the exact Call and control across I/O.
    """
    if not request.call_id or not request.destination:
        raise _admission_error(
            "call_id and destination are required", "call_id_destination_required"
        )
    if request.on_failure not in {"resume", "terminate", "busy"}:
        raise _admission_error(
            "on_failure must be resume, terminate, or busy",
            "forward_failure_policy_invalid",
        )
    registry = _call_registry(runtime.hass)
    admission = _ForwardAdmission(runtime, request, registry)
    admission.validate_snapshot()
    session_id = registry.resolve_session_id(request.call_id)
    session = registry.get_session(session_id)
    if session is None or not session.live:
        raise _admission_error("The call has ended", "call_inactive", call_id=request.call_id)
    try:
        operation = session.executor.admit("forward-admission", scope="forward-admission")
    except OperationRevoked as error:
        raise _admission_error("The call has ended", "call_inactive",
            call_id=request.call_id) from error
    except RuntimeError as error:
        # With this live Call and fixed kind/scope, another current preparation
        # is the executor's only admission conflict. Do not replace its owner.
        raise _admission_error(f"call_id {request.call_id} is already being forwarded",
            "call_forwarding", call_id=request.call_id) from error
    admission.operation = operation

    async def prepare_owned() -> ForwardAdmissionReceipt | PlanAdmissionError:
        try:
            admission.require_current()
            try:
                task = await admission.prepare()
                admission.require_current()
                return admission.receipt or ForwardAdmissionReceipt(session, task, None)
            except _ForwardRouteFailure as failure:
                admission.require_current()
                reason, detail = failure.cause, failure.detail
                if request.on_failure != "resume":
                    await async_abort_route(
                        RouteAbortContext(registry, session_id),
                        RouteAbortIntent(reason, request.on_failure, detail=detail),
                    )

                async def completed() -> TransferResult:
                    return TransferResult(
                        "failed_resumed" if request.on_failure == "resume" else "ended",
                        request.destination,
                        reason.value,
                        detail=detail,
                        cause=reason,
                    )

                task = create_runtime_task(runtime.hass, completed())
                return ForwardAdmissionReceipt(session, task, None)
        except PlanAdmissionError as refusal:
            # A rejected admission is a normal result for the supervised Call
            # worker. Deliver the original error to the command that submitted it.
            return refusal
        finally:
            operation.finish()

    try:
        preparation = operation.spawn(prepare_owned(), name="forward-admission")
    except BaseException:
        operation.finish()
        raise
    try:
        result = await async_wait_for_owned_task(preparation)
        if isinstance(result, PlanAdmissionError):
            raise result
        return result
    except asyncio.CancelledError as error:
        # Hangup cancels the Call's worker. A still-connected command needs
        # the admission outcome, while cancellation of the command itself
        # must propagate without disturbing the worker.
        waiter = asyncio.current_task()
        if preparation.cancelled() and not session.live and waiter is not None and not waiter.cancelling():
            raise _admission_error(
                "The call has ended", "call_inactive", call_id=request.call_id
            ) from error
        raise


class _ForwardAdmission:
    """Own the temporary forward claim only until it is handed to its worker."""

    def __init__(self, runtime, request, registry):
        self.runtime = runtime
        self.request = request
        self.registry = registry
        self.pickup_claim = None
        self.route_token = None
        self.pending_dial = None
        self.forward_announced = False
        self.pending_control = None
        self.operation: CallOperation | None = None
        self.receipt: ForwardAdmissionReceipt | None = None

    def require_current(self) -> None:
        """Fence both admission and its source until this route takes ownership."""
        try:
            if self.operation is not None:
                self.operation.require_current()
            receipt = self.request.source_authority
            if receipt is not None and self.route_token is None:
                receipt.require_current()
                if self.registry.get_session(self.request.call_id) is not receipt.session:
                    raise OperationRevoked("The route source belongs to another Call")
        except OperationRevoked as error:
            raise _admission_error("The forward admission changed during preparation",
                "call_changed_during_operation", call_id=self.request.call_id) from error

    def release_claim(self):
        session = self.registry.get_session(self.request.call_id)
        if session is not None and session.artifacts.forward_claim is self.route_token:
            session.artifacts.forward_claim = None
        if self.route_token is not None:
            self.route_token.finish()

    def validate_snapshot(self):
        self.require_current()
        precondition = self.request.precondition
        pickup = self.request.pickup_claim
        if pickup is not None and pickup.reservation is not None:
            # The slot is already reserved when the pickup schedules this route.
            # Closing the transferor can publish an event before the worker starts.
            session = pickup.reservation.session
            try:
                pickup.require_current(self.registry, session)
            except PickupError as error:
                raise _admission_error(
                    str(error), "call_changed_during_operation", call_id=self.request.call_id
                ) from error
            if precondition is not None and session.control is not precondition.control:
                raise _admission_error(
                    "The parked call changed before pickup",
                    "call_changed_during_operation",
                    call_id=self.request.call_id,
                )
            precondition = None
        return validate_call_snapshot(
            self.registry,
            self.request.call_id,
            expected_state=self.request.expected_state,
            expected_sequence=self.request.expected_sequence,
            precondition=precondition,
            endpoint_id=self.request.control_endpoint_id,
        )

    def submitted_result(self, status, reason=""):
        async def result():
            return TransferResult(status, self.request.destination, reason)

        # These routes submit an existing decision without a new B-leg worker.
        # Still return the same concrete task contract as ordinary forwarding.
        task = create_runtime_task(self.runtime.hass, result())
        self.registry.own_task(self.request.call_id, task)
        return task

    def validate_pickup(self):
        decision = self.request.resolved_decision
        claim = self.request.pickup_claim
        if claim is not None:
            claim.require_current(self.registry,
                self.registry.get_session(self.request.call_id))
            endpoint = endpoint_directory(self.runtime.hass).get(claim.endpoint_id)
            if (endpoint is None or endpoint.username != self.request.destination
                    or self.pickup_claim is not None and self.pickup_claim is not claim):
                raise ValueError("The pickup admission belongs to another destination")
            if decision is None:
                return claim
        endpoint_id = decision.entry.reference.endpoint_id if decision.entry else ""
        return validate_resolved_pickup(
            self.registry, self.request.call_id, endpoint_id, claim or self.pickup_claim
        )

    def validate_request(self, context):
        if self.request.pickup_claim is not None:
            self.pickup_claim = self.validate_pickup()
        if (
            self.request.resolved_decision is not None
            and self.request.resolved_decision.action is not RouteAction.GROUP
            and not self.request.initial_deposit
        ):
            if (
                self.request.resolved_decision.action is not RouteAction.ANSWER_HA
                or self.request.queue_offer is not None
            ):
                raise ValueError(
                    "Internal queue attempts require a resolved ring group"
                )
            self.pickup_claim = self.validate_pickup()
        from ....pbx.plan.ringing_policy import validate_ringing_timeout
        validate_ringing_timeout(self.request.ring_timeout, inherit=True)
        if (
            self.request.resolved_decision is None
            and context is not None
            and context.route_hops >= 8
        ):
            raise _admission_error(
                f"call_id {self.request.call_id} exceeded 8 routing hops",
                "route_hop_limit_exceeded",
                call_id=self.request.call_id,
                limit=8,
            )

    def check_external_route(self, decision, *forwarding_accounts):
        if not registry_external_call_denied(
            self.runtime.config, self.registry, self.request.call_id, *forwarding_accounts, number=external_number(decision)
        ):
            return
        from ...runtime.entry import require_runtime_data
        from ...sip.trunk_access import is_any_trunk_uri

        access_runtime = require_runtime_data(self.runtime.hass)
        if decision.action is RouteAction.TRUNK or is_any_trunk_uri(
            access_runtime, decision.sip_uri
        ):
            raise _admission_error(
                "External calls are disabled for this phone", "external_calls_disabled"
            )

    def current_application(self):
        session = self.registry.get_session(self.request.call_id)
        return session.control.application if session is not None else None

    async def capture_source(self, context):
        """Select one canonical leg, without pausing or retiring its connection."""
        from ...runtime.participants import application_driver, command_participant
        from ....pbx.call.phases import SessionPhase
        from ....pbx.bridge.membership import MembershipChange
        from ....pbx.bridge.participation import select_participant

        session = self.registry.get_session(self.request.call_id)
        if session is None or not session.live:
            raise _admission_error("The call has ended", "call_inactive", call_id=self.request.call_id)
        control, application = session.control, session.control.application
        membership = self.request.membership_change
        driver = self.request.source_driver
        if driver is None and application is not None:
            driver = getattr(application, "source_driver", None) or getattr(application, "driver", None)
        if (driver is None and self.request.control_endpoint_id
                and session.phase in {SessionPhase.ESTABLISHED, SessionPhase.HELD}):
            operator = command_participant(self.runtime.hass, session, self.request.control_endpoint_id)
            membership = MembershipChange(control, operator)
            driver = membership.source_driver
        if driver is None:
            try:
                driver = select_participant(session).driver
            except RuntimeError:
                incoming = session.artifacts.pending_invite or session.artifacts.caller_invite
                if incoming is None:
                    raise _admission_error("The call has no forwardable participation",
                        "call_not_forwardable", call_id=session.call_id)
                driver = application_driver(self.runtime.hass, session, incoming)
        if driver.session is not session:
            raise ValueError("The selected source belongs to another call")
        if membership is not None and membership.source_driver is not driver:
            raise ValueError("The membership retains a different participant")
        driver.require_current()
        media = await driver.acquire_source()
        source = ForwardSource(session, driver, media, control, application,
            receiver_endpoint_id=self.request.control_endpoint_id or driver.endpoint_id,
            membership_change=membership)
        self.validate_source(source)
        return source, None

    def previous_worker(self, artifacts, call_artifacts):
        registry = self.registry
        call_id = self.request.call_id
        if call_artifacts is None:
            raise _admission_error(
                f"call_id {call_id} is no longer active",
                "call_inactive",
                call_id=call_id,
            )
        current_forward = artifacts.task_for(call_id, "forward")
        current_session = registry.get_session(call_id)
        claim = call_artifacts.forward_claim
        if claim is not None and not claim.current:
            # A committed conversation/application superseded this admission.
            # Its late answer/cleanup remains owned, but cannot reserve the
            # routing name or block a new operation on the current control.
            if current_session is not None and current_forward is not None:
                current_session.release_task_name("forward", current_forward)
            if call_artifacts.forward_claim is claim:
                call_artifacts.forward_claim = None
            current_forward = None
        attempt = current_session.artifacts.dial_attempt if current_session else None
        if current_forward is not None and not current_forward.done():
            if attempt is None or not attempt.routing_current:
                raise _admission_error(
                    f"call_id {call_id} is already being forwarded",
                    "call_forwarding",
                    call_id=call_id,
                )
        if (call_artifacts.forward_claim and (current_forward is None or current_forward.done())
                and (attempt is None or not attempt.routing_current)):
            raise _admission_error(
                f"call_id {call_id} is already being forwarded",
                "call_forwarding",
                call_id=call_id,
            )
        return current_forward

    async def prepare_route_inputs(self, artifacts, previous, resolver):
        hass = self.runtime.hass
        call_id = self.request.call_id
        # Both access checks use the same directory observation before any
        # previous offer is retired. A later handoff revalidates its own owner.
        peers = await _async_build_peer_snapshot(hass)
        self.require_current()
        context = self.validate_snapshot()
        if artifacts.task_for(call_id, "forward") is not previous:
            raise _admission_error(
                "The forward owner changed during preparation",
                "call_changed_during_operation",
                call_id=call_id,
            )
        if (registry_external_call_denied(self.runtime.config, self.registry, call_id)
                or self.request.selection.local_destinations_only):
            entries = _roster_from_peers(hass, peers, _registered_roster_entries(hass))
            decision = resolver.route(self.request.destination, entries)
            self.check_external_route(decision)
            check_selection(hass, self.request.selection, decision)
        self.validate_pending_dial()
        return peers, context

    def validate_pending_dial(self):
        self.require_current()
        if self.pending_dial is None:
            return
        session = self.registry.get_session(self.request.call_id)
        if (session is None or session.control is not self.pending_control
                or session.artifacts.dial_attempt is not self.pending_dial
                or not self.pending_dial.routing_current):
            raise _admission_error("The ringing call changed or was already answered",
                "call_changed_during_operation", call_id=self.request.call_id)

    async def retire_previous(self, artifacts, call_artifacts, previous):
        """Admit retirement after preparation; retain its independent Call drain."""
        self.validate_pending_dial()
        request = self.request
        call_id = request.call_id
        if self.pending_dial is not None:
            from ...automation.route_decisions import async_release_pending_fork

            if request.on_failure == "resume" and self.pending_dial.routing_request is not None:
                request = replace(request, resume_plan=self.pending_dial.routing_request)
            if not await async_release_pending_fork(self.runtime.hass, self.registry,
                    call_id, {
                        "destination": request.destination,
                        "expected_state": request.expected_state,
                        "expected_sequence": request.expected_sequence,
                        "on_failure": request.on_failure,
                        "trunk_id": request.trunk_id,
                        **({"ringing_timeout": request.ring_timeout}
                           if request.ring_timeout is not None else {}),
                    }, selection=request.selection):
                raise _admission_error("The ringing call changed during preparation",
                    "call_changed_during_operation", call_id=call_id)
            self.require_current()
            session = self.registry.get_session(call_id)
            if session is None or session.control is not self.pending_control:
                raise _admission_error("The ringing call changed during retirement",
                    "call_changed_during_operation", call_id=call_id)
            self.forward_announced = True
            self.request = replace(request, expected_state="", expected_sequence=0,
                precondition=CallPrecondition.capture(session), control_endpoint_id="")
        elif previous is not None and not previous.done():
            previous.cancel()
            await asyncio.gather(previous, return_exceptions=True)
            self.require_current()
        if previous is not None and previous.done():
            # Completion callbacks can lag one turn behind the exact worker.
            self.registry.release_task(call_id, previous)
        if call_artifacts.forward_claim:
            raise _admission_error(f"call_id {call_id} is already being forwarded",
                "call_forwarding", call_id=call_id)

    def validate_source(self, source):
        self.require_current()
        try:
            if self.registry.get_session(source.call_id) is not source.session:
                raise RuntimeError("The call identity changed")
            source.validate()
        except RuntimeError as error:
            raise _admission_error("The participation changed while resolving the route",
                "call_changed_during_operation", call_id=source.call_id) from error

    def resolve_target(self, source, peers, context, route_resolver):
        registry = self.registry
        hass = self.runtime.hass
        call_id = self.request.call_id
        application = source.application
        destination = self.request.destination
        target_browser_endpoint = None
        self.validate_source(source)
        roster_entries = _roster_from_peers(
            hass,
            peers,
            _registered_roster_entries(hass),
        )
        if self.request.configured_number:
            from ....pbx.plan.router import explicit_trunk_route
            from ...sip.trunk_selection import select_call_trunk
            trunk = select_call_trunk(hass, inherited=route_resolver.trunk_id)
            selected_destination = explicit_trunk_route(destination, [], trunk.identity, trunk_ready=trunk.available)
        else:
            selected_destination = self.request.resolved_decision or route_resolver.route(destination, roster_entries)
        selected_destination = admit_selection(hass, self.request.selection, selected_destination)

        from ...runtime.entry import active_plan
        from ....pbx.plan.plan import ApplicationRequest
        plan = self.runtime.plan or active_plan(hass)
        execution = plan.resolve(source.session.routing_origin, source.session.routing_permissions,
            self.request.selection, destination, entries=roster_entries, decision=selected_destination)
        try:
            execution = plan.prepare(execution, ApplicationRequest(source.session,
                source.invite, execution.step.decision, previous=application,
                source_driver=source.driver, selection=self.request.selection),
                entries=roster_entries, max_redirects=max(0, 8 - context.route_hops))
        except PlanAdmissionError as error:
            raise _ForwardRouteFailure(error.cause, error.code or error.detail,
                code=error.code, values=error.values) from error
        destination, selected_destination = execution.dialed, execution.step.decision
        if application is not None:
            application.route_resolved(destination)

        def resolve_destination(target, selected=None):
            from ...sip.linked_number import linked_number_resolver
            from ....pbx.plan.targets import resolve_phone_target, phone_refusal
            from ....pbx.account.phone_endpoint import ha_client_endpoint

            selected = selected or self.request.resolved_decision or route_resolver.route(target, roster_entries)
            resolution = resolve_phone_target(
                linked_number_resolver=linked_number_resolver(hass, route_resolver.trunk_id),
                decision=selected, endpoint_registry=endpoint_directory(hass),
                roster_entries=roster_entries, route_resolver=route_resolver.route,
                call_id=call_id,
                apply_policy=self.request.resolved_decision is None and self.request.selection.follow_account_forwarding,
            )
            refusal = resolution.failure
            if refusal is None and self.request.resolved_decision is None:
                endpoint = resolution.endpoint
                if resolution.decision.action is RouteAction.ANSWER_HA:
                    endpoint = ha_client_endpoint(endpoint)
                refusal = phone_refusal(endpoint, source.call_id)
            if refusal is not None:
                raise _routing_refusal(
                    f"destination {target} cannot receive the call: {refusal.detail}",
                    "destination_not_forwardable", destination=target,
                    cause=refusal.cause)
            return resolution

        resolution = resolve_destination(destination, selected_destination)
        decision = resolution.decision
        if source.session.routing_permissions.allowed_routes is not None:
            from ...assist.transfer_policy import require_allowed_route
            from ...runtime.entry import require_runtime_data
            require_allowed_route(require_runtime_data(hass), decision, source.session.routing_permissions,
                                  application=source.application)
        if self.pickup_claim is not None:
            self.validate_pickup()
        self.check_external_route(decision, *resolution.forwarded_endpoint_ids)
        from ...directory.account_dialing import account_dial_decision
        from ....pbx.plan.dial_plan import RingPolicy

        decision = account_dial_decision(hass, decision, all_transports=True)
        account_plan = decision.account
        account_endpoint = endpoint_directory(hass).get(account_plan.endpoint_id) if account_plan else None
        if account_plan is not None:
            account_plan = replace(account_plan, route_kind="transfer")
            decision = replace(decision, account=account_plan)
        if decision.action is RouteAction.ANSWER_HA:
            endpoint_id = str(decision.entry.reference.endpoint_id or "") if decision.entry is not None else ""
            if endpoint_id:
                target_browser_endpoint = endpoint_directory(hass).get(endpoint_id)
            else:
                target_browser_endpoint = logical_endpoint_for_member(
                    self.runtime.route_resolver.hass,
                    decision.target or destination,
                    peers,
                    roster_entries,
                )
            if (
                target_browser_endpoint is None
                or not target_browser_endpoint.supports_ha_client
            ):
                raise _routing_refusal(
                    f"destination {destination} is not a configured Home Assistant phone",
                    "destination_not_ha_phone",
                    cause=TerminalReason.NOT_FOUND, destination=destination,
                )
            if (
                self.pickup_claim is not None
                and not self.pickup_claim.authorizes_browser_answer(
                    registry.get_session(call_id), target_browser_endpoint.endpoint_id
                )
            ):
                raise ValueError("The resolved HA pickup endpoint changed")
        if decision.action is RouteAction.REJECT:
            cause = route_rejection_cause(decision)
            if cause is TerminalReason.AMBIGUOUS_DESTINATION:
                raise _routing_refusal(f"destination {destination} matches more than one number",
                                       "destination_ambiguous", destination=destination, cause=cause)
            raise _routing_refusal(
                f"destination {destination} is not a forwardable SIP dial-plan target",
                "destination_not_forwardable",
                destination=destination,
                cause=cause,
            )

        from ....pbx.plan.dial_plan import resolve_route_ring_policy
        endpoint_id = str(decision.entry.reference.endpoint_id or "") if decision.entry is not None else ""
        policy_endpoint = (account_endpoint or target_browser_endpoint
            or (endpoint_directory(hass).get(endpoint_id) if endpoint_id else None))
        if self.request.ring_timeout is not None:
            # The admitted decision follows the transfer into local applications too.
            # Preserve an explicit zero, which gives the new queue an unlimited offer.
            decision = replace(decision, ringing_timeout=self.request.ring_timeout)
        group_policy = resolve_route_ring_policy(self.runtime.config, decision,
            endpoint=policy_endpoint, account_policy=RingPolicy(step_timeout=account_plan.step_timeout) if account_plan is not None else None)
        ring_timeout = None if group_policy.overall_timeout == float("inf") else group_policy.overall_timeout
        selection = decision.selection or self.request.selection
        return ForwardPlan(
            # Configured forwarding owns a new choice. Its selected target
            # must reach execution together with that choice, not the old alias.
            destination=selection.destination,
            decision=decision,
            peers=tuple(peers),
            roster_entries=tuple(roster_entries),
            browser_endpoint=target_browser_endpoint,
            initial_selection=self.request.initial_selection,
            preselected=self.request.resolved_decision is not None,
            ring_timeout=ring_timeout,
            ring_policy=group_policy,
            on_failure=self.request.on_failure,
            selection=selection,
        )

    def resolve_receiver(self, plan, source, session):
        identity = source.receiver_endpoint_id
        receiver = endpoint_directory(self.runtime.hass).get(identity) if identity else None
        if (not self.request.initial_selection and plan.browser_endpoint is not None
                and plan.browser_endpoint.endpoint_id == source.driver.endpoint_id):
            raise _admission_error("A participation cannot be forwarded to itself", "phone_self_target")
        return receiver

    def claim_source(self, source, plan, session, ha_claimed=False):
        self.validate_source(source)
        # An operation owns the proposed route; the existing conversation stays
        # committed until the common membership/media transaction succeeds.
        self.route_token = session.control.admit_route()
        session.artifacts.forward_claim = self.route_token
        if not self.forward_announced:
            selection = plan.selection
            session.record_activity(CallActivityKind.FORWARDING,
                destination=plan.shown_destination, source="automation",
                queue_id=selection.queue_id if selection else "",
                queue_exit_reason=selection.queue_exit_reason if selection else "")
        if plan.decision.trunk_id:
            session.configure_policy(outbound_trunk_id=plan.decision.trunk_id)
        return replace(source, route_token=self.route_token)

    async def restore_preparation(self, source):
        if source.membership_change is not None:
            source.membership_change.withdraw()

    def abort_context(self, source, original_callee, original_route_kind,
                      original_trunk_id, receiver_device_id, ha_claimed=False):
        return RouteAbortContext(self.registry, source.call_id,
            source_driver=source.driver, resume_callee=original_callee,
            resume_route_kind=original_route_kind, transition_resume=True,
            resume_control=source.control, route_control=source.session.control,
            resume_owner=source.session.owner, resume_state=source.session.state)

    async def prepare(self):
        from ...automation.automation_context import current_execution

        request = self.request
        call_id = request.call_id
        pickup = self.registry.resource_for(call_id, "pickup")
        if pickup is not None and pickup.claimed:
            raise _admission_error(
                "This call is being picked up", "call_forwarding", call_id=call_id
            )
        context = self.validate_snapshot()
        pending = self.registry.artifact_for(call_id, "pending_route")
        if pending is not None and pending.outgoing_automation:
            from ...automation.route_decisions import set_pending_route_decision

            set_pending_route_decision(
                self.runtime.hass,
                {
                    "call_id": call_id,
                    "action": "forward",
                    "destination": request.destination,
                    "expected_state": request.expected_state,
                    "expected_sequence": request.expected_sequence,
                    "on_failure": request.on_failure,
                    "trunk_id": request.trunk_id,
                    **({"ringing_timeout": request.ring_timeout} if request.ring_timeout is not None else {}),
                },
                selection=request.selection,
            )
            return self.submitted_result("started")
        self.validate_request(context)
        artifacts = call_runtime_artifacts(self.runtime.hass)
        call_artifacts = artifacts.artifacts_for(call_id)
        previous = self.previous_worker(artifacts, call_artifacts)
        from ....pbx.bridge.participation import live_participants
        current = self.registry.get_session(call_id)
        dial = current.artifacts.dial_attempt if current is not None else None
        if pending is not None and dial is not None and dial.routing_current:
            self.pending_dial, self.pending_control = dial, current.control
        if (self.request.source_driver is None and current.control.application is None
                and not live_participants(current)
                and call_artifacts.pending_invite is None and call_artifacts.caller_invite is None):
            raise _admission_error("The call has no forwardable participation",
                "call_not_forwardable", call_id=call_id)
        resolver = self.runtime.route_resolver.for_call(call_id, trunk_id=request.trunk_id)
        peers, context = await self.prepare_route_inputs(artifacts, previous, resolver)
        source, submitted = await self.capture_source(context)
        if submitted is not None:
            return submitted
        try:
            self.validate_pending_dial()
            plan = self.resolve_target(source, peers, context, resolver)
            from ...runtime.entry import active_plan
            from ....pbx.plan.plan import ApplicationRequest, PlanStep, StepKind
            step = PlanStep.from_decision(plan.decision)
            if step.kind is StepKind.APPLICATION:
                await (self.runtime.plan or active_plan(self.runtime.hass)).applications.preflight(
                    step.application, ApplicationRequest(source.session, source.invite,
                        plan.decision, previous=source.application, source_driver=source.driver,
                        source_endpoint_id=source.driver.endpoint_id, selection=plan.selection))
                self.validate_snapshot()
                self.validate_source(source)
                if artifacts.task_for(call_id, "forward") is not previous:
                    raise _admission_error("The forward owner changed during preparation",
                        "call_changed_during_operation", call_id=call_id)
            retained_dial = self.pending_dial is not None and step.kind is StepKind.APPLICATION
            if not retained_dial:
                await self.retire_previous(artifacts, call_artifacts, previous)
            self.validate_source(source)
            request = self.request
            last_route = (
                context.route_history[-1] if context and context.route_history else {}
            )
            public_destination = plan.selection.history_destination if plan.selection else plan.destination
            if self.request.resolved_decision is None and not (
                last_route.get("action") in {"forward", "bridge"}
                and last_route.get("destination") == public_destination
            ):
                self.registry.record_route(
                    call_id,
                    action="forward",
                    destination=public_destination,
                    source="automation",
                )
        except BaseException:
            self.release_claim()
            await self.restore_preparation(source)
            raise
        try:
            session = self.registry.sessions.get(
                self.registry.resolve_session_id(call_id)
            )
            if self.current_application() is not source.application:
                raise _admission_error(
                    "The local application changed during preparation",
                    "call_changed_during_operation",
                    call_id=call_id,
                )
            self.validate_source(source)
            receiver = self.resolve_receiver(plan, source, session)
            source = replace(
                source,
                session=session,
                control=session.control if session is not None else None,
                receiver_endpoint_id=receiver.endpoint_id
                if receiver is not None
                else "",
            )
            original_callee = (
                session.callee if session is not None else source.invite.target
            )
            original_trunk_id = (
                str(session.policy.outbound_trunk_id or "")
                if session is not None
                else ""
            )
            original_route_kind = session.route_kind if session is not None else ""
            ha_claimed = False
            source = self.claim_source(source, plan, session)
        except BaseException:
            self.release_claim()
            await self.restore_preparation(source)
            raise
        abort = self.abort_context(
            source,
            original_callee,
            original_route_kind,
            original_trunk_id,
            receiver.device_id if receiver is not None else "",
            ha_claimed,
        )
        session = source.session
        if session is not None:
            session.configure_policy(ringing_timeout=plan.decision.ringing_timeout)
        operation = ForwardOperation(
            self.runtime,
            self.registry,
            source,
            plan,
            call_artifacts,
            abort,
            queue_offer=request.queue_offer,
            pickup_claim=self.pickup_claim,
            resume_plan=request.resume_plan,
        )
        # The session owns this task after the public HA action returns.
        forward_context = copy_context()
        forward_context.run(current_execution.set, None)
        task = forward_context.run(
            create_runtime_task, self.runtime.hass, operation.run()
        )
        if retained_dial and previous is not None:
            # The exact old worker remains supervised while the application
            # prepares media. Its Dial is retired only by the media receipt.
            session.release_task_name("forward", previous)
        if not artifacts.own_task(call_id, task, name="forward"):
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            self.release_claim()
            raise _admission_error(
                f"call_id {call_id} is no longer active",
                "call_inactive",
                call_id=call_id,
            )
        # Publish the accepted worker before its deferred body may install an
        # application. That application can retain this exact entry barrier.
        self.receipt = ForwardAdmissionReceipt(session, task, self.route_token)
        operation.admission = self.receipt
        return task
