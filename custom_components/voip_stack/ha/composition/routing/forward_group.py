# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Prepare and settle group candidates through the PBX's existing fork controller."""

from __future__ import annotations

from ....pbx.call.pending_route import PendingRoute

from ....pbx.call.phases import LegKind
from ....drivers.sip import calls as sip_calls
from ....drivers.sip.sip_registration_policy import SIP_INVITE_TIMEOUT


from ....pbx.plan.routing import RouteAction
from ....pbx.call.route_selection import RouteChoice

import asyncio
import logging
from functools import partial
from typing import TYPE_CHECKING

from ....pbx.call.activity import CallActivityKind
from ...runtime.counterpart_display import counterpart_display
from ....pbx.dial.dial_fork import DialDisposition, DialOutcome, ForkRetirement
from ....pbx.call.route_receipt import TransferResult
from ....pbx.call.observations import CallState
from ....pbx.call.causes import TerminalReason
from .group_candidates import (
    GroupCandidateRuntime,
    GroupCandidates,
    async_prepare_group_candidates,
)
from ....drivers.ws.dial import BrowserLeg
from ....drivers.sip.outbound_attempts import async_close_outbound_leg, retire_unclaimed_offers
from ....pbx.plan.pbx_routing import unique_group_members as _unique_group_members
from ....drivers.ws.dial import settle_browser_candidates as _settle_ring_browser_candidates
from .ring_group_fork import account_offer_outcome, build_ring_group_fork
from .endpoint_routing import logical_endpoint_for_member
from ....drivers.sip.dial_participant import group_leg_closer, group_leg_observer
from ....pbx.dial.pickup_fork import run_pickup_fork
from ....pbx.dial.route_abort import (
    RouteAbortContext,
    RouteAbortIntent,
    RouteFailure,
    async_abort_route,
)
from ...runtime.entry import (
    endpoint_directory,
    sip_endpoint_runtime,
)
from ...runtime.local_identity import home_phone_name as _ha_peer_name

if TYPE_CHECKING:
    from .forward_operation import ForwardOperation

_LOGGER = logging.getLogger("custom_components.voip_stack.call_forwarder")


class ForwardGroup:
    """One group's candidate list, observer and results within the forward task."""

    def __init__(self, operation: ForwardOperation):
        self.operation = operation
        self.entry = operation.plan.decision.entry
        if self.entry is None:
            from ....pbx.plan.roster import RosterEntry
            self.entry = RosterEntry(operation.plan.destination, name=operation.plan.destination)
        self.callee = operation.plan.destination
        if operation.plan.decision.action is RouteAction.GROUP and operation.plan.decision.account is None:
            self.callee = self.entry.display_name
        self.candidates = GroupCandidates()
        self.endpoints = endpoint_directory(operation.runtime.hass)
        self.route_kind = (
            operation.plan.decision.account.route_kind
            if operation.plan.decision.account
            else operation.plan.decision.action.value
        )
        self.branch_results = {}
        self.ringing_indicated = False
        self._stop_ringback = None
        self._answered_progress = None
        self.timeout_continuation = None
        self.dial_attempt = None
        self.live_contacts = None

    def settle(self, state, reason, **kwargs):
        registry = self.operation.registry
        session = registry.get_session(self.operation.source.call_id)
        if (session is not self.operation.source.session
                or session.control is not (self.dial_attempt.operation.control
                    if self.dial_attempt is not None else self.operation.source.control)
                or self.dial_attempt is not None
                and session.artifacts.dial_attempt is not self.dial_attempt):
            return
        retained = {kwargs.get("keep_endpoint_id"), kwargs.get("retain_claim_endpoint_id")}
        # A logical account can own several SIP offers and one browser offer.
        # Release its claim and commit that browser leg's outcome together: a
        # projector must never observe the account gone before its cause exists.
        with registry.state_operation():
            for endpoint_id in {attempt.endpoint_id for attempt in self.candidates.attempts} - retained - {""}:
                # The document still owns publication of its terminal cause.
                self.candidates.release_group_claim(endpoint_id, retain_participant=True)
            if self.dial_attempt is None:
                # Preparation may fail before any document participation exists.
                # Release its reservations without fabricating a terminal leg.
                for endpoint_id in {leg.endpoint_id for leg in self.candidates.browser_legs} - retained:
                    self.candidates.release_group_claim(endpoint_id, retain_participant=True)
                return
            _settle_ring_browser_candidates(
                self.operation.registry,
                self.candidates.browser_legs,
                dial=self.dial_attempt,
                call_id=self.operation.source.call_id,



                state=state,
                reason=reason,
                **kwargs,
            )

    def retire_competitors(self, receipt):
        """Revoke losing authority in the same commit that adopts the winner.

        The existing fork closers keep their exact legs and media until SIP
        cancellation/late-answer cleanup has drained. No I/O starts here and
        the enclosing Dial publication restores every fact on rollback.
        """
        from ....core.transactions import after_commit, preserve
        from ....pbx.call.phases import LegKind, LegPhase

        registry, session = self.operation.registry, self.session
        source, winner = self.operation.source.driver.leg, receipt.leg
        if receipt.session is not session or session.legs.get(source.leg_id) is not source:
            raise RuntimeError("The adopted Dial belongs to another conversation")
        if self.operation.queue_offer is not None:
            self.operation.queue_offer.adopted(winner.endpoint_id)
        retained_accounts = {source.endpoint_id, winner.endpoint_id, ""}
        candidates = {}
        for attempt in self.candidates.attempts:
            leg = session.legs.get(attempt.client.dialog_ids.call_id)
            if leg is not None and leg.dialog is attempt.client:
                candidates[leg.leg_id] = leg
        for offer in self.candidates.browser_legs:
            offered = self.dial_attempt.offers.pending.get(offer.candidate_id)
            leg = offered.participant if offered is not None else None
            if leg is not None and session.legs.get(leg.leg_id) is leg:
                candidates[leg.leg_id] = leg
        for leg in candidates.values():
            if leg is source or leg is winner or leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}:
                continue
            if leg.kind is LegKind.BROWSER:
                # Removing a grant and its audio/video descriptors must be
                # atomic with selection of the winning document or SIP leg.
                retirement = leg.driver.prepare_retirement()
                retirement.commit()
                leg.observe(CallState.CANCELLED, LegPhase.CLOSING)
                after_commit(retirement.retire)
            else:
                registry.observe_leg(session.call_id, leg, role=leg.role,
                    endpoint_id=leg.endpoint_id, state=CallState.CANCELLED,
                    generation=session.generation)
                registry.retire_leg(session.call_id, leg, endpoint_id=leg.endpoint_id,
                    generation=session.generation)
        offered_accounts = ({offer.endpoint_id for offer in self.candidates.browser_legs}
            | {attempt.endpoint_id for attempt in self.candidates.attempts})
        for endpoint_id in offered_accounts - retained_accounts:
            if not self.dial_attempt.release_offered_claim(endpoint_id):
                continue
            session.record_activity(CallActivityKind.PARTICIPANT_RELEASED,
                endpoint_id=endpoint_id, cause=TerminalReason.CANCELLED)
        if self.operation.commit_receipt is None:
            # An incoming picker has its own connection commit. Capture that
            # adoption now so this predecessor cannot later abort a successor.
            preserve(self.operation, "commit_receipt")
            self.operation.commit_receipt = receipt

    async def abort(self, reason, *, cleanup=True, outcome=None):
        terminal = outcome.termination_intent if outcome is not None else None
        await async_abort_route(
            RouteAbortContext(
                self.operation.registry,
                self.operation.source.call_id,
                settle=lambda state, cause: self.settle(state, cause, termination_intent=terminal),
                release_offers=retire_unclaimed_offers(
                    self.operation.registry, self.operation.source.call_id, self.candidates.attempts,
                ) if cleanup else None,
                route_control=self.operation.abort.route_control,
                initial_pending=self.operation.abort.pending_route,
                initial_token=self.operation.abort.route_token,
            ),
            RouteAbortIntent(reason, "cleanup", outcome=outcome),
        )

    async def prepare(self):
        registry = self.operation.registry
        account_plan = self.operation.plan.decision.account
        members = [self.entry.id] if account_plan is not None else _unique_group_members(
            self.entry.group.members if self.entry.group is not None else ()
        )
        if account_plan and self.endpoints.get(account_plan.endpoint_id) is None:
            raise RuntimeError("account disappeared before forwarding")
        try:
            self.preparation = GroupCandidateRuntime(
                registry=registry,
                endpoint_registry=self.endpoints,
                browser_legs_for_member=self.operation.runtime.browser_legs_for_member,
                prepare_outbound_leg=self.operation.prepare_outbound_leg,
                logical_endpoint_for_member=partial(logical_endpoint_for_member, self.operation.runtime.route_resolver.hass),
            )
            from ....pbx.plan.routing import RouteAction
            if self.operation.initial_offers:
                self.candidates.attempts.extend(self.operation.initial_offers)
            elif self.operation.plan.decision.action is not RouteAction.GROUP:
                self.candidates.attempts.append(self.operation.prepare_sip_target())
            else:
                # An explicit HA answer admits only this account's documents.
                # A fresh directory snapshot still contains its SIP contacts.
                entries = self.operation.plan.roster_entries
                if account_plan is not None and self.entry.sip_contacts.declared == ():
                    entries = (self.entry,)
                await async_prepare_group_candidates(
                    self.candidates,
                    self.preparation,
                    invite=self.operation.invite,
                    call_id=self.operation.source.call_id,
                    members=members,
                    peers=self.operation.plan.peers,
                    roster_entries=entries,
                    local_name=self.operation.invite.caller
                    or _ha_peer_name(self.operation.runtime.hass),
                    ring_policy=self.operation.plan.ring_policy,
                    selection=self.operation.plan.selection,
                    source_endpoint_id=self.operation.source.driver.endpoint_id,
                    source_capabilities=self.operation.source.media_capabilities,
                    excluded_endpoint_ids=(
                        frozenset({self.operation.source.receiver_endpoint_id})
                        if not self.operation.plan.initial_selection
                        and self.operation.source.application is None
                        and self.operation.source.receiver_endpoint_id
                        else frozenset()
                    ),
                )
            if account_plan is not None:
                for attempt in self.candidates.attempts:
                    attempt.target_display_name = self.operation.plan.destination
            for attempt in self.candidates.attempts:
                if (attempt.claim_receipt is not None
                        and attempt.endpoint_id not in self.candidates.claims):
                    self.candidates.claims[attempt.endpoint_id] = attempt.claim_receipt
            pickup = self.operation.pickup_claim
            if pickup is not None:
                receipt = self.candidates.claims.get(pickup.endpoint_id)
                if receipt is not None:
                    pickup.capture_endpoint_claim(receipt)
            if pickup is not None and pickup.browser_choice is not None:
                choice = pickup.browser_choice
                await asyncio.gather(*(async_close_outbound_leg(attempt)
                    for attempt in self.candidates.attempts))
                self.candidates.attempts.clear()
                self.candidates.browser_legs[:] = [leg for leg in self.candidates.browser_legs
                    if leg.endpoint_id == choice.endpoint_id and leg.media_client_id == choice.media_client_id]
            for attempt in tuple(self.candidates.attempts):
                if await self.operation._validate_source_for_destination(attempt) is not False:
                    continue
                await async_close_outbound_leg(attempt)
                self.candidates.attempts.remove(attempt)
                if (not any(item.endpoint_id == attempt.endpoint_id for item in self.candidates.attempts)
                        and not any(item.endpoint_id == attempt.endpoint_id for item in self.candidates.browser_legs)):
                    self.candidates.release_group_claim(attempt.endpoint_id)
        except Exception:
            await self.abort(
                TerminalReason.PROTOCOL_ERROR,
            )
            raise
        if (not self.candidates.attempts and not self.candidates.browser_legs
                and not self.candidates.preflight_failures):
            raise RouteFailure(TerminalReason.TRANSPORT_UNREACHABLE,
                detail="ring group has no reachable members")

        current_session = registry.sessions.get(
            registry.resolve_session_id(self.operation.source.call_id)
        )
        self.generation = (
            current_session.generation if current_session is not None else 0
        )
        pbx_runtime = sip_endpoint_runtime(self.operation.runtime.hass)
        self.session = (
            pbx_runtime.get_session(
                self.operation.source.call_id,
                generation=self.generation,
            )
            if pbx_runtime is not None and self.generation
            else None
        )
        if self.session is None:
            await self.abort(
                TerminalReason.CANCELLED,
            )
            raise RuntimeError("forward source call is no longer current")

    def publish_offers(self):
        if not self.operation.abort.current():
            raise RuntimeError("The source route changed before its group offers were published")
        invite = self.operation.invite
        route = PendingRoute(
            invite=invite,
            future=self.route_future,
            ring_group_endpoint_ids=tuple(leg.endpoint_id for leg in self.candidates.browser_legs),
        )
        self.operation.abort.pending_route = route
        route.publish(self.operation.registry, self.operation.source.call_id)
        self.publish_browser_candidates(self.candidates.browser_legs)

    def publish_browser_candidates(self, browser_legs):
        registry, session = self.operation.registry, self.session
        with registry.state_operation():
            account = self.operation.plan.decision.account
            session.update_participants(
                target_endpoint_id=account.endpoint_id if account is not None else None,
                ring_endpoint_ids=tuple(dict.fromkeys(leg.endpoint_id for leg in self.candidates.browser_legs)),
            )
            if not session.answer_committed:
                registry.transition(session.call_id, state=CallState.RINGING,
                    caller=self.operation.invite.caller, callee=self.callee,
                    route_kind=self.route_kind)
            for leg in {leg.endpoint_id: leg for leg in browser_legs}.values():
                registry.observe_leg(session.call_id, f"browser:{leg.endpoint_id}",
                    kind=LegKind.BROWSER, role='browser_phone', projects_account=True, state=CallState.RINGING,
                    endpoint_id=leg.endpoint_id, selection=leg.selection,
                    offer_peer_leg_id=self.operation.source.driver.leg_id,
                    generation=session.generation)

    def publish_ringing(self):
        session = self.operation.source.session
        if (self.ringing_indicated or not session.live
                or self._answered_progress is not None and self._answered_progress.selected is not None):
            return
        self.ringing_indicated = True
        if not session.answer_committed:
            self.operation.registry.transition(session.call_id, state=CallState.REMOTE_RINGING,
                caller=self.operation.invite.caller, callee=self.callee,
                route_kind=self.route_kind)
            attempt, driver = self.dial_attempt, self.operation.source.driver

            async def indicate():
                if attempt.accepting and not session.answer_committed and driver.current():
                    await driver.indicate("ringing")

            attempt.operation.spawn(indicate(), name="source-ringing")
            return
        self.start_ringback(announce=True)

    def start_ringback(self, *, announce):
        session = self.operation.source.session
        # A 180 would be too late on an answered dialog. Keep a queue's own
        # programme (including explicit silence) while calling its operators.
        if self.operation.queue_offer is not None:
            return
        country = self.operation.runtime.hass.config.country or ""
        source = self.operation.source
        if source.application is not None:
            app = source.application
            if session.control.application is not app or app.media is None:
                return
            playing = app.media.output_playback.active
            if playing is not None and not playing.repeat and playing.task is not None:
                # The agent may already be speaking when the 180 arrives.
                # Finish that sentence, then ring only if this offer still owns the call.
                def spoken(task):
                    if (self._stop_ringback is cancel and not task.cancelled()
                            and self.operation.abort.current() and session.control.application is app):
                        self._stop_ringback = app.start_ringback(country, announce=False)

                def cancel():
                    playing.task.remove_done_callback(spoken)

                self._stop_ringback = cancel
                playing.task.add_done_callback(spoken)
            else:
                self._stop_ringback = app.start_ringback(country, announce=announce)
        else:
            from ....pbx.bridge.conversation_wait import start_transfer_ringback
            self._stop_ringback = start_transfer_ringback(session, source.driver, country)

    def stop_ringback(self):
        if self._answered_progress is not None:
            self._answered_progress.close()
        stop, self._stop_ringback = self._stop_ringback, None
        if stop is not None:
            stop()

    def offer_start(self, endpoint_id, *, rang=False):
        if self.operation.queue_offer is not None and endpoint_id:
            self.operation.queue_offer.started(endpoint_id, rang=rang)

    def leg_state(self, outbound, state):
        self.observe_leg(outbound, state)
        if state in {"calling", "remote_ringing"}:
            self.offer_start(outbound.endpoint_id, rang=state == "remote_ringing")

    def leg_outcome(self, outbound, outcome):
        if self.operation.queue_offer is not None:
            self.branch_results.setdefault(outbound.endpoint_id, {})[
                outbound.client.dialog_ids.call_id
            ] = outcome

    def finish_offers(self, fork_result, winner_id: str):
        observer = self.operation.queue_offer
        if observer is None:
            return
        for endpoint_id in observer.endpoints:
            if endpoint_id == winner_id:
                # QueueCall.connected owns the media-ready answer,
                # for SIP and HA transports of the same account.
                continue
            if (
                winner_id
                or fork_result is None
                or fork_result.outcome.disposition
                in {
                    DialDisposition.CANCELLED,
                    DialDisposition.SOURCE_CANCELLED,
                    DialDisposition.REROUTE,
                }
            ):
                outcome = "cancelled"
            else:
                results = dict(self.branch_results.get(endpoint_id, {}))
                documents = [offer for offer in self.dial_attempt.offers.pending.values()
                    if offer.leg.endpoint_id == endpoint_id]
                results.update({offer.leg.candidate_id: offer.outcome
                    for offer in documents if offer.outcome is not None
                    and offer.outcome.disposition is not DialDisposition.CANCELLED})
                pending_browser = fork_result.outcome.disposition is DialDisposition.TIMEOUT and any(
                    offer.outcome is None or offer.outcome.disposition is DialDisposition.CANCELLED
                    for offer in documents)
                pending_sip = (
                    fork_result.outcome.disposition is DialDisposition.TIMEOUT
                    and self.candidates.pending_sip(endpoint_id, set(results))
                )
                outcome = account_offer_outcome(
                    list(results.values()), pending=pending_browser or pending_sip
                )
            observer.ended(endpoint_id, outcome)

    def record_failed_attempt(self, reason):
        """Record one failed destination, never its individual contacts or private number."""
        operation = self.operation
        if (reason is TerminalReason.CANCELLED or not operation.abort.current()
                or not (self.candidates.attempts or self.candidates.browser_legs)):
            return
        endpoint = self.endpoints.get(operation.plan.policy_endpoint_id)
        selection = operation.plan.selection
        mobile = selection is not None and selection.configured_mobile
        if endpoint is not None or mobile:
            operation.registry.record_route(self.session.call_id, action="attempt", source="phone",
                destination="mobile" if mobile else endpoint.name, reason=reason)

    async def prepare_timeout(self):
        """Prepare a configured application while the expired offers still exist."""
        from ...runtime.entry import active_plan
        from ....pbx.plan.failure_policy import phone_failure_for_cause
        from ....pbx.call.route_selection import DestinationSelection
        from ...automation.phone_policy_runtime import dispatch_phone_failure, phone_failure_target
        from ....pbx.plan.plan import ApplicationRequest, StepKind

        self.stop_ringback()
        operation, session = self.operation, self.session
        if not operation.abort.current():
            return
        if operation.source.application is not None:
            # A retained application cannot be borrowed while this route is
            # admitted. ForwardOperation.run restores it, then applies the rule.
            return
        endpoint = self.endpoints.get(operation.plan.policy_endpoint_id)
        failure = phone_failure_for_cause(endpoint, TerminalReason.NO_ANSWER)
        if failure is None or not failure.target or failure.kind == "mobile":
            return
        target = phone_failure_target(operation.runtime.hass, failure)
        plan = operation.runtime.plan or active_plan(operation.runtime.hass)
        selection = DestinationSelection(target)
        execution = plan.resolve(session.routing_origin, session.routing_permissions,
            selection, target, entries=operation.plan.roster_entries)
        execution = plan.prepare(execution, ApplicationRequest(session,
            operation.invite, execution.step.decision, previous=operation.source.application,
            source_driver=operation.source.driver, selection=selection),
            entries=operation.plan.roster_entries,
            max_redirects=max(0, 8 - session.event_context.route_hops))
        if execution.step.kind is not StepKind.APPLICATION:
            return
        continuation = dispatch_phone_failure(operation.runtime.hass, session, endpoint,
            failure, on_failure=operation.plan.on_failure)
        if continuation is None:
            return
        # A mailbox can take over before the expired fork has drained.
        self.record_failed_attempt(TerminalReason.NO_ANSWER)
        self.timeout_continuation = continuation
        try:
            await asyncio.shield(continuation)
            return True
        except asyncio.CancelledError:
            if session.control is operation.source.control and not continuation.done():
                continuation.cancel()
                await asyncio.gather(continuation, return_exceptions=True)
            raise

    def _bind_live_sip(self, add_contact):
        from ...runtime.entry import require_runtime_data, sip_registrar
        from .live_account import live_account_contacts

        self.live_contacts = live_account_contacts(
            self, add_contact, partial(sip_registrar, self.operation.runtime.hass),
            probes=require_runtime_data(self.operation.runtime.hass).capability_probes)

    async def select_winner(self):
        self.route_future = asyncio.get_running_loop().create_future()
        self.observe_leg = group_leg_observer(
            self.operation.registry, self.session,
            selection=self.operation.plan.selection,
            offer_peer_leg_id=self.operation.source.driver.leg_id,
        )
        close_leg = group_leg_closer(self.operation.registry, self.session)
        for browser_leg in self.candidates.browser_legs:
            self.offer_start(browser_leg.endpoint_id, rang=True)
        from .local_redirect import LocalAccountRedirect

        def publish_redirected_browsers(browser_legs):
            self.publish_browser_candidates(browser_legs)
            for leg in browser_legs:
                self.offer_start(leg.endpoint_id, rang=True)
            if browser_legs:
                # Redirected document offers ring on this same Dial. They
                # indicate progress just like its initial document offers.
                self.publish_ringing()

        redirect = LocalAccountRedirect(
            group=self,
            hass=self.operation.runtime.hass, config=self.operation.runtime.config,
            local_ip=self.operation.runtime.local_ip, session=self.session,
            registry=self.operation.registry, endpoint_registry=self.endpoints,
            preparation=self.preparation, invite=self.operation.invite,
            peers=self.operation.plan.peers, entries=self.operation.plan.roster_entries,
            source_endpoint_id=str(self.session.participants.source_endpoint_id or ""),
            route_future=self.route_future, attempts=self.candidates.attempts,
            browser_legs=self.candidates.browser_legs,
            publish_browser=publish_redirected_browsers, on_leg_state=self.leg_state,
            on_leg_close=close_leg,
            claims=self.candidates.claims,
            selection=self.operation.plan.selection,
            overall_timeout=(self.operation.plan.ring_timeout
                if self.operation.plan.ring_timeout is not None else float("inf")),
        )

        async def follow_redirect(outbound, dial_sip):
            async def dial_redirected(candidate):
                # Redirected Contacts are new signaling legs. The source
                # remains owned by the original call throughout ringing.
                if await self.operation._validate_source_for_destination(candidate) is False:
                    return DialOutcome(DialDisposition.MEDIA_INCOMPATIBLE)
                return await dial_sip(candidate)

            return await redirect.follow(outbound, dial_redirected)

        from ...runtime.entry import require_runtime_data
        documents = require_runtime_data(self.operation.runtime.hass).browser_documents
        from ....drivers.ws.document_connections import DocumentAdmission
        from ...media.document import prepare_document_endpoint
        async def prepare_document(leg, choice):
            endpoint = prepare_document_endpoint(self.operation.runtime.hass,
                self.session, leg.endpoint_id, leg.media_client_id, selection=leg.selection,
                send_video=choice.send_video, accept_video=choice.accept_video,
                receiver=leg.receiver, admission=DocumentAdmission.capture(self.session, required=True))
            try:
                self.dial_attempt.offers.bind_participant(leg,
                    endpoint.leg, endpoint.controller_binding.grant, prepared=endpoint)
                # An initial answer selects the document even without microphone access.
                # Replacing an established media consumer still uses a prepared handoff.
                if self.session.answer_committed or leg.receiver is not None:
                    await endpoint.wait_ready()
                return endpoint
            except BaseException:
                await endpoint.rollback()
                raise

        def prepare_sip_offer(outbound, owner):
            self.leg_state(outbound, "calling")
            participant = sip_calls.client_leg_for(self.operation.registry, outbound.client,
                call_id=self.session.call_id)
            if participant is None or participant.driver is None:
                raise RuntimeError("The offered participation has no signaling driver")
            if outbound.offer_progress is None:
                outbound.offer_progress = participant.driver.bind_offer_progress(
                    self.operation.source.driver, operation=owner.operation)
                if self.session.answer_committed and self.operation.queue_offer is None:
                    from .answered_progress import AnsweredProgress
                    if self._answered_progress is None:
                        self._answered_progress = AnsweredProgress(self)
                    outbound.offer_progress.answered_progress = self._answered_progress
        # A visible offer already belongs to its installed Dial. Keep this
        # preparation synchronous; waiting for its winner happens after flush.
        with self.operation.registry.state_operation():
            self.publish_offers()
            (
                fork_candidates,
                candidate_payloads,
                self.dial_attempt,
            ) = build_ring_group_fork(
                sip_port=int(self.operation.runtime.config["sip_port"]),
                session=self.session, document_current=lambda leg: documents.is_current(leg.presence_record),
                prepare_browser=prepare_document,
                prepare_sip_offer=prepare_sip_offer,
                source_capabilities=self.operation.source.media_capabilities,
                on_adopt=self.retire_competitors,
                claims=tuple(self.candidates.claims.values()),
                route_future=self.route_future,
                attempts=self.candidates.attempts,
                browser_legs=self.candidates.browser_legs,
                preflight_failures=self.candidates.preflight_failures,
                on_ringing=self.publish_ringing,
                on_leg_state=self.leg_state, on_leg_outcome=self.leg_outcome,
                on_leg_close=close_leg,
                follow_redirect=follow_redirect,
                ring_timeout=self.operation.plan.ring_timeout,
                invite_timeout=self.operation.runtime.config.get(SIP_INVITE_TIMEOUT),
                bind_live_sip=self._bind_live_sip,
            )
            self.dial_attempt.routing_request = self.operation.plan
            self.dial_attempt.incoming_presentation = self.operation.incoming_presentation
            if self.candidates.browser_legs:
                self.publish_ringing()
        pickup = self.operation.pickup_claim
        if pickup is not None and pickup.browser_choice is not None:
            pickup.require_current(self.operation.registry, self.session)
            if not self.dial_attempt.offers.respond(pickup.browser_choice):
                raise RuntimeError("The pickup document no longer owns its offered candidate")
        fork_result = None
        pickup_gate = winner = None
        try:
            fork_result, pickup_gate = await run_pickup_fork(
                self.session,
                fork_candidates,
                candidate_payloads,
                invite=self.operation.invite,

                adopt_winner=self.adopt_winner,
                live=self.live_contacts,
                commit_winner=lambda _candidate, _outcome: (
                    self.operation.registry.is_generation_current(
                        self.operation.source.call_id, self.generation
                    )
                ),
                overall_timeout=(self.operation.plan.ring_timeout
                    if self.operation.plan.ring_timeout is not None else float("inf")),
                before_timeout=self.prepare_timeout,
                **({"strategy": self.operation.plan.ring_policy.strategy,
                    "step_timeout": self.operation.plan.ring_policy.step_timeout,
                    "tier_strategies": self.operation.plan.ring_policy.tier_strategies}
                   if self.operation.plan.ring_policy is not None else {}),
            )
        except asyncio.CancelledError:
            self.reject_route_retirement(None)
            await self.abort(
                TerminalReason.CANCELLED,
                cleanup=False,
            )
            raise
        except Exception as error:
            self.reject_route_retirement(error)
            await self.abort(
                TerminalReason.PROTOCOL_ERROR,
            )
            raise
        finally:
            adoption = None
            if fork_result is not None and fork_result.winner is not None:
                adoption = pickup_gate.adoption.result()
                winner = adoption.payload
            self.finish_offers(fork_result, adoption.leg.endpoint_id if adoption is not None else "")
        browser_decision = (RouteChoice.from_payload(self.route_future.result())
                            if self.route_future.done() and not self.route_future.cancelled() else RouteChoice())
        if isinstance(winner, BrowserLeg):
            browser_decision = self.dial_attempt.offers.choice_for(winner)
        return fork_result, winner, pickup_gate, browser_decision

    async def adopt_winner(self, winner):
        from ....pbx.call.phases import LegPhase

        binding = winner.admitted_candidate(
            self.dial_attempt, present=partial(counterpart_display, endpoint=self.endpoints.get(winner.endpoint_id)),
        )
        if binding is None:
            return False
        participant = binding.leg
        # End the local indication before preparing the handoff. A failed
        # candidate can leave another ringing offer on this same Dial.
        stop, self._stop_ringback = self._stop_ringback, None
        if stop is not None:
            stop()

        def committed(receipt):
            undo_endpoint = binding.bind_connection(receipt) if binding.bind_connection is not None else None
            self.dial_attempt.adopt(winner, participant, complete=False)
            if winner.pickup:
                self.session.record_activity(CallActivityKind.PICKED_UP, endpoint_id=participant.endpoint_id)
            return undo_endpoint

        try:
            await self.operation.connect_participant(participant.driver,
                connected_party=binding.name, route_kind=self.route_kind, on_commit=committed,
                on_connected=lambda _receipt: self.dial_attempt.complete_adoption(winner))
            return self.dial_attempt.owns_adoption(winner)
        finally:
            if (stop is not None and self.dial_attempt.accepting and self.operation.abort.current()
                    and (self._answered_progress is None or self._answered_progress.selected is None)
                    and any(leg is not participant and leg.phase is LegPhase.RINGING
                        and leg.offer_peer_leg_id == self.operation.source.driver.leg_id
                        for leg in self.session.legs.values())):
                self.start_ringback(announce=False)
            if binding.drain_after_connection is not None:
                await binding.drain_after_connection()

    async def run(self):
        await self.prepare()
        try:
            fork_result, winner, pickup_gate, browser_decision = await self.select_winner()
        finally:
            self.stop_ringback()
        if fork_result.retirement is not None:
            self.finish_route_retirement(fork_result.retirement)
            return TransferResult("started", browser_decision.destination)
        receipt = self.operation.commit_receipt
        if self.session.control is not self.operation.source.control and receipt is None:
            # A prepared application committed while this old Dial drained.
            # Its late result cannot settle or remove the successor's route.
            return TransferResult("rerouted" if self.timeout_continuation is not None else "ended",
                self.operation.plan.destination, continuation=self.timeout_continuation)
        if receipt is not None and (not receipt.current
                or self.session.artifacts.route_token is not self.operation.abort.route_token):
            # The committed result can finish after a new route was admitted.
            # Its own offers have drained; no successor decision or account
            # projection belongs to this predecessor's final bookkeeping.
            return TransferResult("connected" if receipt.current else "ended",
                self.operation.plan.destination, receipt=receipt)
        if (fork_result.winner is not None and fork_result.winner.control
                and pickup_gate.current is not None and pickup_gate.current.adoption is not None):
            self.operation.abort.pending_route.withdraw()
            receipt = pickup_gate.current.adoption
            self.operation.commit_receipt = receipt
            return TransferResult("connected", self.operation.plan.destination, receipt=receipt)
        reroute_decision = (
            browser_decision
            if fork_result.outcome.disposition is DialDisposition.REROUTE
            else None
        )
        if reroute_decision is not None:
            route = self.operation.abort.pending_route
            route.withdraw()
            self.settle(
                CallState.IDLE.value,
                "forwarded",
            )
            handoff = route.forward_handoff
            if handoff is not None and not handoff.done():
                handoff.set_result(reroute_decision)
            return TransferResult("started", reroute_decision.destination)
        if winner is None:
            failure = fork_result.outcome.terminal_reason or TerminalReason.TRANSPORT_UNREACHABLE
            await self.abort(failure, cleanup=False, outcome=fork_result.outcome)
            if self.timeout_continuation is None:
                self.record_failed_attempt(failure)
            raise RouteFailure(failure, detail=fork_result.outcome.detail, outcome=fork_result.outcome)
        # Adoption revoked losing authority atomically; the fork has now
        # finished draining its captured signaling and allocation owners.
        self.operation.abort.pending_route.withdraw()
        return TransferResult("connected", self.operation.plan.destination,
            receipt=self.operation.commit_receipt)

    def finish_route_retirement(self, retirement: ForkRetirement) -> None:
        """Acknowledge exact revocation without joining physical predecessor I/O."""
        from ....pbx.call.session import SessionHandoff

        session = self.session
        registry = self.operation.registry
        route = self.operation.abort.pending_route
        admission = self.operation.abort.route_token
        if (session.live and registry.get_session(session.call_id,
                generation=session.generation) is session):
            with SessionHandoff(registry, session):
                if session.artifacts.pending_route is route:
                    route.withdraw()
                if session.artifacts.forward_claim is admission:
                    session.artifacts.forward_claim = None
                admission.finish()
        # The receipt remains valid even if an observer terminated the Call
        # during commit. Its waiter still has to validate its source authority.
        handoff = route.forward_handoff if route is not None else None
        if handoff is not None and not handoff.done():
            handoff.set_result(retirement)

    def reject_route_retirement(self, error: Exception | None) -> None:
        """Finish the captured admission waiter when this route cannot retire."""
        route = self.operation.abort.pending_route
        handoff = route.forward_handoff if route is not None else None
        if handoff is None or handoff.done():
            return
        if error is None:
            handoff.cancel()
        else:
            handoff.set_exception(error)
            # The original command may already have been cancelled. Observing
            # its completed receipt does not change what other waiters receive.
            handoff.exception()
