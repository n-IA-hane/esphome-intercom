# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""One admitted route over a canonical participant and the shared Dial."""

from __future__ import annotations

from ....drivers.sip import calls as sip_calls


import asyncio
import logging
from dataclasses import replace

from ...configuration.config import trunk_config as _get_trunk_config
from ...configuration.const import (CONF_TRUNK_AUTH_USERNAME, CONF_TRUNK_OUTBOUND_PROXY,
    CONF_TRUNK_PASSWORD, CONF_TRUNK_USERNAME)
from .endpoint_dialing import OutboundLegPolicy
from ....pbx.dial.forward_plan import ForwardPlan
from ..forward_runtime import ForwardRuntime, ForwardSource
from ....pbx.plan.dial_plan import RingPolicy, resolve_route_ring_policy
from ....pbx.call.route_receipt import ForwardAdmissionReceipt, TransferResult
from ....pbx.call.observations import CallState
from ....pbx.call.causes import TerminalReason
from ....pbx.plan.errors import PlanAdmissionError
from ....pbx.dial.route_abort import RouteAbortContext, RouteAbortIntent, RouteFailure, async_abort_route
from ....pbx.call.route_selection import DestinationSelection
from ....pbx.plan.routing import RouteAction
from ...runtime.entry import endpoint_directory
from ...runtime.local_identity import home_phone_name as _ha_peer_name

_LOGGER = logging.getLogger(__name__)


def validate_resolved_pickup(registry, call_id, endpoint_id, expected=None):
    """Resolve the same live directed or parked pickup claim at admission and handoff."""
    from custom_components.voip_stack.pbx.dial.pickup_admission import PickupAdmission
    claim = registry.resource_for(call_id, "pickup")
    if (
        not isinstance(claim, PickupAdmission)
        or (expected is not None and claim is not expected)
        or not claim.authorizes_browser_answer(
            registry.get_session(call_id), endpoint_id
        )
    ):
        raise ValueError(
            "A resolved HA pickup requires its current pickup claim and exact endpoint"
        )
    return claim


class ForwardOperation:
    """The route owns proposed offers; drivers keep existing legs and transports."""

    def __init__(self, runtime: ForwardRuntime, registry, source: ForwardSource,
                 plan: ForwardPlan, artifacts, abort: RouteAbortContext, *,
                 queue_offer=None, pickup_claim=None, initial_offers=(), resume_plan=None):
        self.runtime, self.registry, self.source, self.plan = runtime, registry, source, plan
        self.artifacts, self.abort = artifacts, abort
        self.queue_offer, self.pickup_claim = queue_offer, pickup_claim
        self.resume_plan = resume_plan
        self.initial_offers = tuple(initial_offers)
        self.invite = source.invite
        self.incoming_presentation = None
        self.client = self.outbound_leg = self.prepared_media = None
        self.destination_call_id = self.claimed_endpoint_id = ""
        self.commit_receipt = None
        self.admission: ForwardAdmissionReceipt | None = None

    async def cleanup_failed_route(self, reason):
        session, registry = self.source.session, self.registry
        client, outbound = self.client, self.outbound_leg
        destination = sip_calls.client_leg_for(registry, client, call_id=session.call_id) if client else None
        if (destination is None and outbound is not None and outbound.client is client
                and outbound.retirement.drain_task is not None):
            # A direct target is also a fork candidate. Its captured drain
            # already owns this detached client and its port reservation.
            client = outbound = None
        control = self.source.control
        prepared = self.prepared_media
        if prepared is not None:
            await prepared.rollback()
        if self.commit_receipt is not None:
            return
        if (destination is not None and registry.get_session(session.call_id) is session
                and session.control is control and session.legs.get(destination.leg_id) is destination):
            await registry.retire_participation(session, destination, reason=reason)
        elif client is not None and sip_calls.client_leg_for(registry, client) is None:
            # A displaced candidate is still ours to drain. The same client
            # attached to a successor session/control is no longer ours.
            from ....drivers.sip.session_cleanup import async_cleanup_sip_runtime
            await async_cleanup_sip_runtime(client=client, terminate_client=True)
        if outbound is not None and sip_calls.client_leg_for(registry, outbound.client) is None:
            from ....drivers.sip.outbound_attempts import async_close_outbound_leg
            await async_close_outbound_leg(outbound, bye_or_cancel=True)
        if self.source.membership_change is not None:
            self.source.membership_change.withdraw()

    async def _validate_source_for_destination(self, _candidate):
        self.source.validate()
        return True

    async def connect_participant(self, driver, *, connected_party, route_kind,
                                  on_commit, on_connected):
        from ....pbx.bridge.connection import prepare_participant_connection

        self.source.validate()
        prepared = await prepare_participant_connection(self.source.session, self.source.driver, driver,
            membership_change=self.source.membership_change)
        self.prepared_media = prepared

        def publish(_relay):
            from ....core.transactions import on_rollback, preserve
            preserve(self, "commit_receipt")
            self.commit_receipt = prepared.receipt
            undo = on_commit(prepared.receipt)
            if undo is not None:
                on_rollback(undo)
            if self.pickup_claim is not None:
                self.pickup_claim.complete(self.registry, self.source.session,
                    receipt=prepared.receipt)

        try:
            prepared.commit(publish=publish, route_kind=route_kind,
                connected_party=connected_party, forwarded=not self.plan.initial_selection)
            previous = self.source.application
            await prepared.complete(on_connected=on_connected,
                retire=previous.retire_for_route if previous is not None else None)
            # Answer completion may already have released a command that admits
            # the next route while predecessor teardown drains. Return this
            # committed receipt; its current property still gates any mutation.
            return self.commit_receipt
        except BaseException:
            if not prepared.committed:
                await prepared.rollback()
            raise

    async def _dispatch(self):
        from ...runtime.entry import active_plan
        from ....pbx.plan.plan import ApplicationDisposition, ApplicationRequest
        from ....pbx.call.route_selection import DestinationSelection
        from .forward_group import ForwardGroup

        session = self.source.session
        plan = self.runtime.plan or active_plan(self.runtime.hass)
        selection = self.plan.selection or self.plan.decision.selection or DestinationSelection(self.plan.destination)
        execution = plan.resolve(session.routing_origin, session.routing_permissions,
            selection, self.plan.destination, decision=self.plan.decision)
        request = ApplicationRequest(session, self.invite, execution.step.decision,
            previous=self.source.application, source_driver=self.source.driver,
            membership_change=self.source.membership_change,
            source_endpoint_id=self.source.driver.endpoint_id,
            receiver_endpoint_id=self.source.receiver_endpoint_id,
            already_answered=session.answer_committed, selection=selection,
            entry_task=self.admission.task if self.admission is not None else None)

        async def dial(_execution, _request):
            from .incoming_offer import incoming_presentation

            self.incoming_presentation = incoming_presentation(
                self.runtime.hass, self.invite, self.source.driver.endpoint_id,
                self.plan.decision, self.queue_offer,
            )
            return await ForwardGroup(self).run()

        result = await plan.execute(execution, request, dial=dial)
        if isinstance(result, TransferResult):
            return result
        if result.disposition is ApplicationDisposition.REFUSED:
            raise RouteFailure(result.cause, detail=result.detail)
        receipt = getattr(result.application, "commit_receipt", None)
        if result.disposition is ApplicationDisposition.ACCEPTED:
            if receipt is None:
                raise RuntimeError("The accepted application did not provide its ownership receipt")
            receipt.require_current()
            self.commit_receipt = receipt
            return TransferResult("connected", self.plan.destination, receipt=receipt)
        return TransferResult("started", self.plan.destination)

    def prepare_outbound_leg(self, **kwargs):
        """Bind direct, forked and newly registered offers to the same retained caller."""
        return self.runtime.prepare_outbound_leg(source_driver=self.source.driver,
            incoming_presentation=self.incoming_presentation, **kwargs)

    def prepare_sip_target(self):
        registry = self.registry
        hass = self.runtime.hass
        session = self.source.session
        call_id = self.source.call_id
        decision = self.plan.decision
        invite = self.invite
        bridge_to_trunk = decision.action is RouteAction.TRUNK
        target = decision.target or self.plan.destination
        if bridge_to_trunk:
            selected_trunk_id = getattr(decision, "trunk_id", "")
            trunk_cfg = (
                _get_trunk_config(hass, trunk_id=selected_trunk_id)
                if selected_trunk_id
                else _get_trunk_config(hass)
            )
            from ...sip.trunk_selection import trunk_destination_uri
            uri_override = str(trunk_destination_uri(trunk_cfg, target))
        else:
            uri_override = str(decision.sip_uri or "")

        source_route_endpoint_id = self.source.driver.endpoint_id
        target_route_endpoint_id = str(
            ((decision.entry.metadata if decision.entry is not None else {}) or {}).get(
                "endpoint_id"
            )
            or ""
        ).strip()
        # Directory contacts/services have stable IDs too, but only a
        # real logical phone can own an EndpointRegistry claim.
        target_route_endpoint = endpoint_directory(hass).get(target_route_endpoint_id)
        target_route_endpoint_id = (
            target_route_endpoint.endpoint_id
            if target_route_endpoint is not None
            else ""
        )
        selected_trunk_id = getattr(decision, "trunk_id", "")
        trunk_cfg = (
            (
                _get_trunk_config(hass, trunk_id=selected_trunk_id)
                if selected_trunk_id
                else _get_trunk_config(hass)
            )
            if bridge_to_trunk
            else {}
        )
        direct_winner = self.prepare_outbound_leg(
            member=target,
            peers=self.plan.peers,
            roster_entries=self.plan.roster_entries,
            local_name=invite.caller or _ha_peer_name(hass),
            uri_override=uri_override,
            peer_user_agent_override=str(
                (
                    ((decision.entry.metadata or {}).get("user_agent"))
                    if decision.entry is not None
                    else ""
                )
                or ""
            ),
            invite=invite,
            source_call_id=self.source.call_id,
            source_capabilities=self.source.media_capabilities,
            roster_entry_override=decision.entry,
            policy=OutboundLegPolicy(
                local_uri_user=invite.routing_caller or _ha_peer_name(hass),
                auth_username=str(trunk_cfg.get(CONF_TRUNK_AUTH_USERNAME) or ""),
                username=str(trunk_cfg.get(CONF_TRUNK_USERNAME) or ""),
                password=str(trunk_cfg.get(CONF_TRUNK_PASSWORD) or ""),
                outbound_proxy=str(trunk_cfg.get(CONF_TRUNK_OUTBOUND_PROXY) or ""),
                reuse_registered_flow=not bridge_to_trunk,
                use_trunk_flow=bridge_to_trunk,
                trunk_id=selected_trunk_id if bridge_to_trunk else "",
            ),
        )
        if direct_winner is None:
            raise RouteFailure(TerminalReason.TRANSPORT_UNREACHABLE,
                detail=f"destination {self.plan.destination} has no reachable SIP leg")
        direct_winner.target_display_name = self.plan.destination
        self.client = direct_winner.client
        self.outbound_leg = direct_winner
        self.destination_call_id = self.client.dialog_ids.call_id
        candidate_endpoint_id = direct_winner.endpoint_id or target_route_endpoint_id
        if candidate_endpoint_id and session is not None:
            if candidate_endpoint_id == source_route_endpoint_id:
                raise RuntimeError("A caller cannot be forwarded to its own phone")
            if any(
                resource.name.startswith("retired_destination:")
                and resource.value.endpoint_id == candidate_endpoint_id
                for resource in session.resources
            ):
                raise RuntimeError(
                    "The selected phone is still ending its previous call"
                )
            if not registry.claim_endpoint(call_id, candidate_endpoint_id, role="group_candidate"):
                raise RouteFailure(TerminalReason.BUSY)
            receipt = registry.endpoint_claim_receipt(call_id, candidate_endpoint_id)
            direct_winner.claim_receipt = receipt
            if self.pickup_claim is not None:
                if receipt is None:
                    raise RuntimeError("The pickup account has no current admission")
                self.pickup_claim.capture_endpoint_claim(receipt)
            self.claimed_endpoint_id = candidate_endpoint_id
            session.update_participants(target_endpoint_id=candidate_endpoint_id)
        sip_calls.attach_sip_client(registry,
            call_id,
            self.destination_call_id,
            self.client,
            role="callee",
            state=CallState.CALLING.value,
            endpoint_id=self.claimed_endpoint_id,
            trunk_id=selected_trunk_id if bridge_to_trunk else "",
            selection=self.plan.selection,
        )
        if session is not None and bridge_to_trunk:
            session.configure_policy(outbound_trunk_id=selected_trunk_id)
        self.outbound_leg = direct_winner
        return direct_winner


    async def run(self):
        session, destination = self.source.session, self.plan.destination
        try:
            result = await self._dispatch()
            if result.status == "connected":
                receipt = result.receipt or self.commit_receipt
                if receipt is None:
                    raise RuntimeError("A connected route requires its exact commit receipt")
                receipt.require_current()
                return replace(result, committed=True, owner=session.owner,
                    generation=session.generation, call_id=session.call_id, receipt=receipt)
            return result
        except asyncio.CancelledError:
            if self.commit_receipt is not None:
                # Accepted I/O and retirement belong to the call. A cancelled
                # command waiter cannot retract a published membership.
                return TransferResult("connected" if self.commit_receipt.current else "ended",
                    destination, committed=True, owner=session.owner, generation=session.generation,
                    call_id=session.call_id, receipt=self.commit_receipt)
            await self.cleanup_failed_route(TerminalReason.CANCELLED)
            if session.live and await async_abort_route(self.abort,
                    RouteAbortIntent(TerminalReason.CANCELLED, self.plan.on_failure)):
                return TransferResult("failed_resumed", destination, "cancelled", cause=TerminalReason.CANCELLED)
            raise
        except Exception as error:
            if self.commit_receipt is not None:
                _LOGGER.exception("Postcommit forward completion failed call_id=%s", session.call_id)
                return TransferResult("connected" if self.commit_receipt.current else "ended",
                    destination, committed=True, owner=session.owner, generation=session.generation,
                    call_id=session.call_id, receipt=self.commit_receipt)
            _LOGGER.debug("Forward failed call_id=%s destination=%s", session.call_id, destination, exc_info=True)
            reason = (TerminalReason.NO_ANSWER if isinstance(error, TimeoutError)
                else error.reason if isinstance(error, RouteFailure)
                else error.cause if isinstance(error, PlanAdmissionError) else TerminalReason.PROTOCOL_ERROR)
            detail = error.detail if isinstance(error, (RouteFailure, PlanAdmissionError)) else str(error)
            outcome = error.outcome if isinstance(error, RouteFailure) else None
            from ....drivers.sip.dial_result import dial_response
            response = dial_response(outcome)
            status = response.status if response is not None else 0
            await self.cleanup_failed_route(reason)
            if not session.live:
                return TransferResult("ended", destination, reason.value, sip_status=status, detail=detail, cause=reason)
            entry = self.plan.decision.entry
            fallback = entry.fallback if entry is not None else ""
            if fallback:
                if entry.group is not None:
                    self.registry.record_route(session.call_id, action="attempt", source="ring_group",
                                               destination=entry.display_name, reason=reason)
                from ...automation.route_decisions import dispatch_route_fallback
                continuation = dispatch_route_fallback(self.runtime.hass, session, fallback,
                    on_failure=self.plan.on_failure)
                if continuation is not None:
                    return TransferResult("rerouted", fallback, reason.value,
                        continuation=continuation, sip_status=status, detail=detail, cause=reason)
            endpoint = (endpoint_directory(self.runtime.hass).get(self.plan.policy_endpoint_id)
                if self.plan.policy_endpoint_id else None)
            if endpoint is not None:
                from ...automation.phone_policy_runtime import dispatch_phone_failure
                from ....pbx.plan.failure_policy import phone_failure_for_cause
                failure = phone_failure_for_cause(endpoint, reason)
                if failure is not None:
                    previous = self.source.application
                    async def restore_source():
                        if previous is None or not self.abort.current():
                            return None
                        if not await async_abort_route(self.abort, RouteAbortIntent(reason, "resume", detail=detail)):
                            return None
                        if self.abort.route_token is not None:
                            self.abort.route_token.finish()
                        receipt = previous.commit_receipt
                        return receipt if receipt is not None and receipt.current else None
                    continuation = dispatch_phone_failure(self.runtime.hass, session, endpoint, failure,
                        on_failure=self.plan.on_failure, failed_forward=self.admission,
                        restore_source=restore_source if previous is not None else None)
                    if continuation is not None:
                        return TransferResult("rerouted", destination, reason.value,
                            continuation=continuation, sip_status=status, detail=detail, cause=reason)
            if (self.plan.on_failure == "resume" and self.resume_plan is not None
                    and self.abort.current()):
                # The previous pending Dial was withdrawn to admit this route.
                # Resume its admitted selection through the same Plan/Dial and
                # permanent source, rather than resurrecting an old candidate.
                previous = self.resume_plan
                self.source.validate()
                registry = self.registry
                registry.transition(session.call_id, expected_control=self.source.control,
                    callee=previous.destination, state=CallState.ROUTING,
                    route_kind="route")
                resumed = await execute_resolved_route(self.runtime, session,
                    previous.decision, previous.peers, previous.roster_entries,
                    source_driver=self.source.driver, selection=previous.selection,
                    on_failure="terminate")
                if resumed is not None and resumed.committed_for(session):
                    return TransferResult("failed_resumed", destination, reason.value,
                        detail=detail, sip_status=status, receipt=resumed.receipt, cause=reason)
                return resumed
            resumed = await async_abort_route(self.abort,
                RouteAbortIntent(reason, self.plan.on_failure, outcome=outcome, detail=detail))
            return TransferResult("failed_resumed" if resumed else "ended", destination,
                reason.value, sip_status=status, detail=detail, cause=reason)
        finally:
            if self.artifacts.forward_claim is self.abort.route_token:
                self.artifacts.forward_claim = None
            if self.abort.route_token is not None:
                self.abort.route_token.finish()


async def execute_resolved_route(runtime, session, decision, peers, entries, *,
                                 source_driver, selection=None, initial_offers=(),
                                 on_failure="terminate"):
    """Consume already admitted identities; Plan rechecks destination authority."""
    from ...runtime.entry import endpoint_directory

    session.ensure_live()
    control = session.control
    source_driver.require_current()
    if source_driver.session is not session:
        raise ValueError("The source participation belongs to another call")
    selected = selection or decision.selection or DestinationSelection(
        decision.target or (decision.entry.id if decision.entry is not None else session.callee))
    token = control.admit_route()
    session.artifacts.forward_claim = token
    abort = RouteAbortContext(session.state_runtime, session.call_id,
        source_driver=source_driver, route_control=control, resume_control=control,
        initial_token=token, resume_callee=session.callee,
        resume_route_kind=session.route_kind, resume_owner=session.owner,
        resume_state=session.state)
    try:
        account = decision.account
        endpoint_id = (account.endpoint_id if account is not None else
            str(decision.entry.reference.endpoint_id or "") if decision.entry is not None else "")
        endpoint = endpoint_directory(runtime.hass).get(endpoint_id) if endpoint_id else None
        policy = resolve_route_ring_policy(runtime.config, decision, endpoint=endpoint,
            account_policy=RingPolicy(step_timeout=account.step_timeout) if account is not None else None)
        media_source = await source_driver.acquire_source()
        token.require_current()
        source = ForwardSource(session, source_driver, media_source, control,
            application=control.application, receiver_endpoint_id=source_driver.endpoint_id,
            route_token=token)
        source.validate()
        plan = ForwardPlan(selected.destination, decision, tuple(peers), tuple(entries),
            None, True, True, None if policy.overall_timeout == float("inf") else policy.overall_timeout,
            on_failure, ring_policy=policy, selection=selected)
    except (Exception, asyncio.CancelledError) as error:
        reason = TerminalReason.CANCELLED if isinstance(error, asyncio.CancelledError) else TerminalReason.PROTOCOL_ERROR
        resumed = await async_abort_route(abort, RouteAbortIntent(reason, on_failure,
            detail=str(error)))
        if session.artifacts.forward_claim is token:
            session.artifacts.forward_claim = None
        token.finish()
        if isinstance(error, asyncio.CancelledError):
            raise
        return TransferResult("failed_resumed" if resumed else "ended", selected.destination,
            reason.value, detail=str(error), cause=reason)
    operation = ForwardOperation(runtime, session.state_runtime, source, plan,
        session.artifacts, abort, initial_offers=initial_offers)
    return await operation.run()
