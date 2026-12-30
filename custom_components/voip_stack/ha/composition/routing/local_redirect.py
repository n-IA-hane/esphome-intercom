# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Follow a local account's 302 inside its existing owned fork branch."""

from __future__ import annotations

import asyncio
from ....drivers.sip.dial_result import RedirectRefusal, rejected_redirect_target
from ....drivers.sip.termination import SipTerminalResponse
from dataclasses import dataclass, field, replace
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from ....pbx.account.endpoint_registry import EndpointRegistry
    from ....pbx.call.session import CallSession
    from ....pbx.call.claims import EndpointClaimReceipt
    from .group_candidates import GroupCandidateRuntime
    from .forward_group import ForwardGroup
    from ....drivers.ws.dial import BrowserLeg
    from ....pbx.runtime.registry import CallRegistry
    from ....pbx.plan.peer import Peer
    from ....pbx.plan.roster import RosterEntry
    from ....drivers.sip.sip_listener import SipInvite

from ....core import sip
from ....pbx.call.causes import TerminalReason
from ....pbx.dial.dial_fork import DialDisposition, DialOutcome, LegCloseMode, reduce_dial_failures
from ....pbx.plan.dial_plan import RingPolicy
from ...configuration.duration_policy import resolve_service_timeout
from .endpoint_routing import EndpointRouteResolver
from .group_candidates import GroupOfferSource, GroupCandidates, async_prepare_account_candidates
from ....drivers.sip.admission import phone_refusal_response
from ....pbx.plan.targets import resolve_phone_target
from ...sip.trunk_access import admit_selection, external_number
from ....drivers.sip.outbound_attempts import OutboundLeg, async_close_outbound_leg
from .ring_group_fork import build_offer_candidates, live_sip_candidate
from ....pbx.plan.routing import RouteAction
from ....pbx.call.route_selection import DestinationSelection
from ....pbx.plan.errors import PlanAdmissionError
from ...runtime.entry import require_runtime_data, sip_registrar
from ....core.task_cleanup import async_wait_for_cleanup
from ...sip.trunk_access import call_external_call_denied, is_any_trunk_uri
from ....drivers.sip.dialog_observations import has_outbound_signaling
from ....drivers.sip.sip_registration_policy import LOCAL_REDIRECT_HOPS_FIELD, LOCAL_REDIRECT_MAX_HOPS


_LOGGER = logging.getLogger(__name__)


def redirect_tier_ranks(priorities: Iterable[tuple[int, int]]) -> dict[tuple[int, int], int]:
    """Keep Contact preference ahead of every registration priority tier."""
    return {priority: rank for rank, priority in enumerate(sorted(set(priorities)))}


@dataclass(slots=True)
class LocalAccountRedirect:
    """Borrow admission and arbitration; never create a call or media owner."""

    hass: HomeAssistant
    config: dict[str, Any]
    local_ip: str
    session: CallSession
    registry: CallRegistry
    endpoint_registry: EndpointRegistry
    preparation: GroupCandidateRuntime
    invite: SipInvite
    peers: list[Peer]
    entries: list[RosterEntry]
    source_endpoint_id: str
    route_future: asyncio.Future
    attempts: list[OutboundLeg]
    browser_legs: list[BrowserLeg]
    publish_browser: Callable[[list[BrowserLeg]], None]
    on_leg_state: Callable[[OutboundLeg, str], None] | None
    overall_timeout: float
    on_leg_close: Callable[[OutboundLeg, LegCloseMode], Awaitable[None]] | None = None
    redirected_attempts: list[OutboundLeg] = field(default_factory=list)
    selection: DestinationSelection | None = None
    claims: dict[str, EndpointClaimReceipt] = field(default_factory=dict)
    group: ForwardGroup | None = None

    async def close_candidate(self, attempt, mode):
        if self.on_leg_close is not None:
            await self.on_leg_close(attempt, mode)
        else:
            await async_close_outbound_leg(attempt, bye_or_cancel=mode is not LegCloseMode.CLOSE)

    def release_closed_account(self, endpoint_id):
        """Retire a claim only after the account's final physical offer closes."""
        if not endpoint_id or not self.session.live:
            return
        other_sip = any(attempt.endpoint_id == endpoint_id and not attempt.ports.released
            for attempt in (*self.attempts, *self.redirected_attempts)) or has_outbound_signaling(self.session, endpoint_id)
        dial = self.session.artifacts.dial_attempt
        other_browser = any(leg.endpoint_id == endpoint_id and dial is not None
            and (dial.owns_adoption(leg) or (offer := dial.offers.pending.get(leg.candidate_id)) is not None
                and not offer.closed) for leg in self.browser_legs)
        if not other_sip and not other_browser:
            receipt = self.claims.get(endpoint_id)
            if receipt is None or not receipt.retained:
                return
            participants = self.session.participants
            was_current = receipt.current
            self.registry.release_endpoint_claim(self.session.call_id, endpoint_id,
                receipt=receipt)
            if (not was_current or self.session.participants is not participants
                    or self.registry.endpoint_claim_receipt(self.session.call_id, endpoint_id) is not None):
                return
            changes = {key: "" for key in ("dest_endpoint_id", "target_endpoint_id")
                if getattr(self.session.participants, key) == endpoint_id}
            if changes and self.session.live:
                self.session.update_participants(**changes)

    async def follow(self, outbound, dial_sip):
        from ....drivers.sip.endpoint_admission import local_redirect_contacts
        from .live_account import RedirectOffers, live_account_contacts, redirect_instance_entry
        endpoint = self.endpoint_registry.get(outbound.endpoint_id)
        try:
            contacts = local_redirect_contacts(outbound, endpoint)
        except (ValueError, sip.SipError):
            return RedirectRefusal.INVALID.outcome()
        if not contacts:
            return None
        selected_by = outbound.selection or self.selection
        if selected_by is not None and not selected_by.follow_account_forwarding:
            return RedirectRefusal.REFUSED.outcome()
        if self.session.routing_permissions.allowed_routes is not None:
            return RedirectRefusal.FORBIDDEN.outcome(detail="destination_not_allowed", cause=TerminalReason.FORBIDDEN)
        limit = LOCAL_REDIRECT_HOPS_FIELD.validate(self.config[LOCAL_REDIRECT_MAX_HOPS])
        path = outbound.redirect_path or (outbound.endpoint_id,)
        if len(path) > limit:
            return RedirectRefusal.HOP_LIMIT.outcome()
        resolver = EndpointRouteResolver(self.hass, self.local_ip, int(self.config["sip_port"]),
            source_endpoint_id=self.source_endpoint_id)
        targets = []
        failures = []
        seen_targets = {}
        instance_targets = {}
        for preference, contact in contacts:
            # The Contact supplies a destination, never a caller identity or
            # permission. Local aliases and external URIs use the normal plan.
            local = sip.sip_uri_targets_listener(contact,
                listener_hosts=(self.local_ip, str(self.config.get("advertise_host") or "")),
                listener_port=int(self.config["sip_port"]))
            member = contact.user if local else str(contact)
            instance = None
            if local and any(key.casefold() == "gr" for key, _ in contact.params):
                instance = redirect_instance_entry(sip_registrar(self.hass), contact, self.entries)
                if instance is None:
                    failures.append(RedirectRefusal.REFUSED.outcome(response=SipTerminalResponse(404, "Not Found")))
                    continue
                member = instance.account_username
            decision = resolver.route(member, self.entries)
            if selected_by is not None:
                try:
                    decision = admit_selection(self.hass, selected_by.redirected(member), decision)
                except PlanAdmissionError as error:
                    failures.append(RedirectRefusal.FORBIDDEN.outcome(detail=error.code, cause=error.cause))
                    continue
            from ...sip.linked_number import linked_number_resolver
            resolution = resolve_phone_target(decision=decision,
                linked_number_resolver=linked_number_resolver(self.hass, self.session.policy.outbound_trunk_id),
                endpoint_registry=self.endpoint_registry, roster_entries=self.entries,
                route_resolver=resolver.route, call_id=self.session.call_id)
            decision, target = resolution.decision, resolution.endpoint
            if resolution.failure is not None:
                failures.append(RedirectRefusal.REFUSED.outcome(
                    response=SipTerminalResponse(resolution.failure.status, resolution.failure.reason)))
                continue
            if decision.action is RouteAction.REJECT:
                failures.append(rejected_redirect_target(decision))
                continue
            if decision.action not in {RouteAction.DIRECT, RouteAction.BRIDGE,
                    RouteAction.FORWARD, RouteAction.ANSWER_HA, RouteAction.TRUNK}:
                failures.append(RedirectRefusal.UNSUPPORTED.outcome())
                continue
            runtime = require_runtime_data(self.hass)
            registration_only = self.session.routing_permissions.registration_only_caller
            if (decision.action is RouteAction.TRUNK or is_any_trunk_uri(runtime, decision.sip_uri)) and (
                    registration_only or call_external_call_denied(
                        runtime, self.session.call_id, self.source_endpoint_id, *path,
                        *resolution.forwarded_endpoint_ids, number=external_number(decision))):
                failures.append(RedirectRefusal.FORBIDDEN.outcome(
                    detail="external_calls_disabled", cause=TerminalReason.FORBIDDEN))
                continue
            failure = phone_refusal_response(target, self.invite.call_id)
            if failure is not None:
                failures.append(RedirectRefusal.REFUSED.outcome(
                    response=SipTerminalResponse(failure.status, failure.reason)))
                continue
            identity = target.endpoint_id if target is not None else decision.sip_uri or member
            if identity in path:
                failures.append(RedirectRefusal.LOOP.outcome())
                continue
            if instance is not None and identity != instance.reference.endpoint_id:
                failures.append(RedirectRefusal.REFUSED.outcome())
                continue
            # A public and a temporary GRUU can name the same device. Keep
            # distinct instances, without expanding an instance offer to the AoR.
            seen = seen_targets.setdefault(identity, set())
            leases = tuple(lease.generation for lease in instance.contact_leases) if instance else ()
            if seen and (not leases or () in seen or leases in seen):
                continue
            seen.add(leases)
            targets.append((decision.entry.id if decision.entry else member, identity, preference,
                            decision.selection, contact if instance is not None else None))
        if not targets:
            return reduce_dial_failures(failures)

        self.session.ensure_live(self.session.token)
        try:
            await self.close_candidate(outbound, LegCloseMode.CLOSE)
        finally:
            try:
                if self.on_leg_state is not None:
                    self.on_leg_state(outbound, "closed")
            finally:
                # Port cleanup completes even if closing the relay raises.
                # Retain any other original SIP Contact or existing HA offer.
                self.release_closed_account(outbound.endpoint_id)
        prepared = GroupCandidates()
        transferred = None
        dial = self.session.artifacts.dial_attempt
        try:
            policy = RingPolicy(step_timeout=resolve_service_timeout(self.hass, "contact_step_timeout"))
            browser_tiers = {}
            sip_tiers = {}
            tiers = {q: index for index, q in enumerate(sorted({item[2] for item in targets}, reverse=True))}
            for index, (member, endpoint_id, preference, selected_by, gruu) in enumerate(targets):
                first_attempt = len(prepared.attempts)
                first_browser = len(prepared.browser_legs)
                preparation, entries = self.preparation, self.entries
                if gruu is not None:
                    instance = redirect_instance_entry(sip_registrar(self.hass), gruu, self.entries)
                    if instance is None or instance.reference.endpoint_id != endpoint_id:
                        continue
                    # A GRUU cannot ring a sibling browser or a different SIP device.
                    preparation = replace(preparation, browser_legs_for_member=lambda *_: ())
                    entries = [instance]
                await async_prepare_account_candidates(prepared, preparation,
                    call_id=self.session.call_id, members=[member], peers=self.peers,
                    roster_entries=entries, local_name=self.invite.caller,
                    ring_policy=policy, source_endpoint_id=self.source_endpoint_id,
                    source=GroupOfferSource(invite=self.invite), selection=selected_by)
                self.claims.update(prepared.claims)
                self.redirected_attempts.extend(prepared.attempts[first_attempt:])
                for attempt in prepared.attempts[first_attempt:]:
                    if gruu is not None:
                        attempt.candidate_id += f":gruu:{index}"
                        instance_targets[attempt.candidate_id] = gruu
                    attempt.redirect_path = (*path, endpoint_id)
                    sip_tiers[attempt.candidate_id] = (tiers[preference], attempt.tier)
                browser_tiers.update({leg.candidate_id: (tiers[preference], 0)
                    for leg in prepared.browser_legs[first_browser:]})
            ranked = redirect_tier_ranks((*sip_tiers.values(), *browser_tiers.values()))
            for attempt in prepared.attempts:
                attempt.tier = ranked[sip_tiers[attempt.candidate_id]]
            prepared.browser_legs[:] = [
                replace(leg, tier=ranked[browser_tiers[leg.candidate_id]]) for leg in prepared.browser_legs
            ]

            async def close(attempt, mode):
                try:
                    await self.close_candidate(attempt, mode)
                except Exception:
                    # The nested Dial already has this Contact's SIP result.
                    # Its memoized drain is observed again by the redirect
                    # supervisor below. An error after physical retirement
                    # cannot change 486 into a transport failure or revoke
                    # independent browser offers.
                    participant = attempt.retirement.participant
                    if not attempt.ports.released or (participant is not None and not participant.closed):
                        raise
                if self.on_leg_state is not None:
                    self.on_leg_state(attempt, "closed")

            if dial is None or self.session.artifacts.dial_attempt is not dial or not dial.accepting:
                return DialOutcome(DialDisposition.CANCELLED)
            for receipt in prepared.claims.values():
                dial.retain_claim(receipt)

            def browser_candidate(leg):
                # An already offered document stays with its original branch.
                # The redirect adds only genuinely new protocol offers.
                if leg.candidate_id in dial.offers.pending:
                    return None
                candidate = dial.offers.candidate(leg)
                self.browser_legs.append(leg)
                route = self.registry.artifact_for(self.session.call_id, "pending_route")
                if route is not None:
                    route.ring_group_endpoint_ids = tuple(dict.fromkeys(
                        item.endpoint_id for item in self.browser_legs))
                self.publish_browser([leg])
                return candidate

            async def dial_initial(attempt):
                # The GRUU may have expired while a higher preference rang.
                gruu = instance_targets.get(attempt.candidate_id)
                if gruu is not None:
                    instance = redirect_instance_entry(sip_registrar(self.hass), gruu, self.entries)
                    if instance is None or not any(lease.uri == str(attempt.uri) for lease in instance.contact_leases):
                        return DialOutcome(DialDisposition.UNAVAILABLE, cause=TerminalReason.UNAVAILABLE)
                return await dial_sip(attempt)

            candidates, payloads = build_offer_candidates(attempts=prepared.attempts,
                browser_legs=prepared.browser_legs, preflight_failures=prepared.preflight_failures,
                dial_sip=dial_initial, close_sip=close, browser_candidate=browser_candidate)
            # browser_candidate installs the canonical object used by its
            # document mailbox, including the redirect's Contact tier.
            payloads.update({candidate.candidate_id: dial.offers.pending[candidate.candidate_id].leg
                for candidate in candidates if candidate.candidate_id in dial.offers.pending})
            live = None
            if self.group is not None and prepared.claims:

                def add_contact(leg):
                    leg.redirect_path = (*path, leg.endpoint_id)
                    return live_sip_candidate(
                        leg, attempts=prepared.attempts, payloads=payloads,
                        dial_sip=dial_sip, close_sip=close, redirected_attempts=self.redirected_attempts,
                    )

                # Only this child fork owns the redirected targets. Contact
                # preference and registration q are separate priority axes.
                redirect = RedirectOffers(prepared, policy, path[0],
                    {rank: priority[1] for priority, rank in ranked.items()}, instance_targets)
                live = live_account_contacts(self.group, add_contact,
                    lambda: sip_registrar(self.hass), redirect=redirect,
                    probes=require_runtime_data(self.hass).capability_probes)

            result = await dial.extend(candidates, payloads, live=live,
                overall_timeout=self.overall_timeout, step_timeout=policy.step_timeout)
            if result.winner is not None:
                transferred = payloads[result.winner.candidate_id]
                # The outer Dial's external-offer gate already adopted this
                # participation. The superseded SIP branch has no answer left
                # to commit using its old dialog identity.
                return DialOutcome(DialDisposition.CANCELLED)
            return result.outcome
        finally:
            retired = [attempt for attempt in prepared.attempts
                if dial is None or not dial.owns_adoption(attempt)]

            async def cleanup():
                results = await asyncio.gather(*(self.close_candidate(attempt, LegCloseMode.CANCEL_OR_BYE)
                    for attempt in retired), return_exceptions=True)
                try:
                    for attempt, result in zip(retired, results, strict=True):
                        if isinstance(result, BaseException):
                            _LOGGER.warning("Redirect leg cleanup failed candidate=%s",
                                attempt.candidate_id, exc_info=(type(result), result, result.__traceback__))
                        if self.on_leg_state is not None:
                            self.on_leg_state(attempt, "closed")
                finally:
                    # The outer fork cannot enumerate claims made by this inner
                    # fork. Retain pending Contacts, accepted media and HA offers.
                    for endpoint_id in {item.endpoint_id for item in (*retired, *prepared.browser_legs)}:
                        if transferred is None or endpoint_id != transferred.endpoint_id:
                            self.release_closed_account(endpoint_id)

            task = self.session.create_cleanup_task(cleanup(), name="redirect-cleanup")
            await async_wait_for_cleanup(task)
