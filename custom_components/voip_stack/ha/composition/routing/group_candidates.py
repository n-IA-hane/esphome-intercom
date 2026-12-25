# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Shared candidate preparation for PBX group dialing."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import logging
from typing import TYPE_CHECKING, Callable, Protocol

from ....pbx.dial.dial_fork import DialDisposition
from ....pbx.plan.dial_plan import RingPolicy
from ....pbx.plan.roster import find_entry
from ....drivers.sip.contact_targets import build_sip_contact_targets
from ....pbx.account.endpoint_registry import EndpointBusyError, EndpointRegistry
from ....drivers.ws.dial import BrowserLeg
from ....drivers.sip.outbound_attempts import OutboundLeg, async_close_outbound_leg, sip_candidate_id
from ....pbx.plan.pbx_routing import browser_endpoint_can_ring, caller_matches_group_member
from ....pbx.call.causes import TerminalReason
from ....pbx.plan.errors import PlanAdmissionError
from ....pbx.dial.preflight import endpoint_preflight_disposition
from ....drivers.sip.endpoint_admission import claim_outbound_phone

if TYPE_CHECKING:
    from ....drivers.sip.contact_targets import SipContactTarget
    from ....core.media.application_source import ApplicationCallSource
    from ....pbx.call.media_capabilities import SourceMediaCapabilities
    from ....pbx.account.phone_endpoint import PhoneEndpoint
    from ....pbx.call.claims import EndpointClaimReceipt
    from ....pbx.runtime.registry import CallRegistry
    from ....pbx.plan.peer import Peer
    from ....pbx.plan.roster import RosterEntry
    from ....drivers.sip.sip_listener import SipInvite
    from ....pbx.call.route_selection import DestinationSelection

_LOGGER = logging.getLogger(__name__)
MAX_GROUP_ATTEMPTS = 16
PreflightFailure = tuple[str, str, DialDisposition, int, int]


@dataclass(frozen=True, slots=True)
class GroupOfferSource:
    """The call, media offer and RTP reservation position for one group Dial."""

    invite: SipInvite | ApplicationCallSource | None = None
    call_id: str = ""
    capabilities: SourceMediaCapabilities | None = None
    rtp_port_index: int = 1


class PrepareGroupContact(Protocol):
    def __call__(
        self, *, member: str, peers: list[Peer], roster_entries: list[RosterEntry], local_name: str,
        local_rtp_port_index: int, invite: SipInvite | ApplicationCallSource | None,
        source_call_id: str, source_capabilities: SourceMediaCapabilities | None,
        uri_override: str, endpoint_id_override: str, peer_user_agent_override: str,
        roster_entry_override: RosterEntry | None, candidate_id: str, tier: int, order: int,
    ) -> OutboundLeg | None: ...


@dataclass(slots=True)
class GroupCandidateRuntime:
    """Dependencies used to prepare group candidates."""

    registry: CallRegistry
    endpoint_registry: EndpointRegistry | None
    browser_legs_for_member: Callable[..., tuple[BrowserLeg, ...]]
    prepare_outbound_leg: PrepareGroupContact
    logical_endpoint_for_member: Callable[[str, list[Peer], list[RosterEntry]], PhoneEndpoint | None] | None = None


@dataclass(slots=True)
class GroupCandidates:
    """Prepared candidates retained by the owning call lifecycle."""

    attempts: list[OutboundLeg] = field(default_factory=list)
    browser_legs: list[BrowserLeg] = field(default_factory=list)
    preflight_failures: list[PreflightFailure] = field(default_factory=list)
    claims: dict[str, EndpointClaimReceipt] = field(default_factory=dict)
    superseded_call_ids: set[str] = field(default_factory=set)
    preparing: dict[str, OutboundLeg] = field(default_factory=dict)

    def active_sip_leg(self, candidate_ids: set[str]) -> OutboundLeg | None:
        """A task following a 302 may outlive its original physical SIP offer."""
        return next((leg for leg in self.attempts
                     if sip_candidate_id(leg) in candidate_ids
                     and not leg.ports.released and leg.retirement.signaling_task is None
                     and getattr(leg.client, "last_sip_status_code", None) != 302), None)

    def try_retire_superseded(self, candidate_id: str) -> bool:
        """Exclude replaced SIP attempts from pending queue offers, preserving redirects."""
        leg = self.active_sip_leg({candidate_id})
        if leg is None:
            return False
        self.superseded_call_ids.add(leg.client.dialog_ids.call_id)
        return True

    def pending_sip(self, endpoint_id: str, completed: set[str]) -> bool:
        """A retired flow no longer represents a pending queue attempt."""
        return any(leg.endpoint_id == endpoint_id and leg.client.dialog_ids.call_id not in completed
                   and leg.client.dialog_ids.call_id not in self.superseded_call_ids for leg in self.attempts)

    def release_group_claim(self, endpoint_id: str, *, retain_participant: bool = False) -> bool:
        """Release only this group's recorded reservation for the account."""
        claim = self.claims.get(endpoint_id)
        return bool(claim is not None and claim.role == "group_candidate"
                    and claim.release_if_current(retain_participant=retain_participant))


def _preflight_failure(
    member_order: int,
    endpoint_id: str,
    disposition: DialDisposition,
    tier: int,
) -> PreflightFailure:
    return (
        f"preflight:{member_order}:{disposition.value}:{endpoint_id}",
        endpoint_id,
        disposition,
        tier,
        member_order * 1000,
    )


def _caller_matches(
    invite: SipInvite,
    member: str,
    peers: list[Peer],
    source_endpoint_id: str | None = None,
) -> bool:
    return caller_matches_group_member(
        getattr(invite, "routing_caller", invite.caller),
        invite.source_host,
        member,
        peers,
        source_endpoint_id=source_endpoint_id or "",
    )


def prepare_group_contact(
    runtime: GroupCandidateRuntime, source: GroupOfferSource, *,
    target: SipContactTarget | None, member: str, peers: list[Peer],
    roster_entries: list[RosterEntry], local_name: str, candidate_id: str, tier: int, order: int,
) -> OutboundLeg | None:
    """Prepare a single transport using the same media and routing policy for every offer."""
    return runtime.prepare_outbound_leg(
        member=member, peers=peers, roster_entries=roster_entries, local_name=local_name,
        invite=source.invite, source_call_id=source.call_id, source_capabilities=source.capabilities,
        local_rtp_port_index=source.rtp_port_index,
        uri_override=target.uri if target is not None else "",
        endpoint_id_override=target.endpoint_id if target is not None else "",
        peer_user_agent_override=target.user_agent if target is not None else "",
        roster_entry_override=target.roster_entry if target is not None else None,
        candidate_id=candidate_id, tier=tier, order=order,
    )


async def async_prepare_group_candidates(
    result: GroupCandidates,
    runtime: GroupCandidateRuntime,
    *,
    invite: SipInvite,
    call_id: str,
    members: list[str],
    peers: list[Peer],
    roster_entries: list[RosterEntry],
    local_name: str,
    ring_policy: RingPolicy | None = None,
    source_endpoint_id: str = "",
    group_name: str = "",
    excluded_endpoint_ids: frozenset[str] = frozenset(),
    selection: DestinationSelection | None = None,
    source_capabilities=None,
) -> None:
    """Adapt real SIP ingress to the shared account admission implementation."""
    await async_prepare_account_candidates(
        result, runtime, call_id=call_id, members=members, peers=peers,
        roster_entries=roster_entries, local_name=local_name, ring_policy=ring_policy,
        source_endpoint_id=source_endpoint_id, group_name=group_name,
        excluded_endpoint_ids=excluded_endpoint_ids,
        member_matches_source=lambda member: _caller_matches(invite, member, peers, source_endpoint_id),
        source=GroupOfferSource(invite, call_id, source_capabilities, 0 if source_capabilities is not None else 1),
        selection=selection,
    )


async def async_prepare_account_candidates(
    result: GroupCandidates,
    runtime: GroupCandidateRuntime,
    *,
    call_id: str,
    members: list[str],
    peers: list[Peer],
    roster_entries: list[RosterEntry],
    local_name: str,
    ring_policy: RingPolicy | None = None,
    source_endpoint_id: str = "",
    group_name: str = "",
    excluded_endpoint_ids: frozenset[str] = frozenset(),
    member_matches_source: Callable[[str], bool] | None = None,
    source: GroupOfferSource = GroupOfferSource(),
    selection: DestinationSelection | None = None,
) -> None:
    """Prepare and claim bounded account adapters for calls and announcements.

    SIP ingress supplies its actual invite through its preparation adapter;
    application origins supply their owned session identity and media policy.
    The preflight, Contact expansion, claims and attempt list have one owner.
    """

    detailed_preflight = ring_policy is not None
    for member_order, member in enumerate(members):
        member_tier = (
            ring_policy.member_tiers.get(member.casefold(), 0)
            if ring_policy is not None
            else 0
        )
        if member_matches_source is not None and member_matches_source(member):
            continue
        browser_legs = tuple(runtime.browser_legs_for_member(member, peers, roster_entries))
        browser_leg = browser_legs[0] if browser_legs else None
        if browser_leg is not None:
            if browser_leg.endpoint_id in excluded_endpoint_ids or (
                source_endpoint_id and browser_leg.endpoint_id == source_endpoint_id
            ):
                continue
            endpoint = (
                runtime.endpoint_registry.get(browser_leg.endpoint_id)
                if runtime.endpoint_registry is not None
                else None
            )
            disposition = (
                endpoint_preflight_disposition(
                    endpoint, call_id=call_id
                )
                if detailed_preflight
                else (
                    None
                    if browser_endpoint_can_ring(endpoint)
                    else DialDisposition.UNAVAILABLE
                )
            )
            if disposition is not None:
                if detailed_preflight:
                    result.preflight_failures.append(
                        _preflight_failure(
                            member_order,
                            browser_leg.endpoint_id,
                            disposition,
                            member_tier,
                        )
                    )
                continue
            try:
                runtime.registry.claim_endpoint(
                    call_id,
                    browser_leg.endpoint_id,
                    role="group_candidate",
                )
                receipt = runtime.registry.endpoint_claim_receipt(call_id, browser_leg.endpoint_id)
                if receipt is None:
                    raise RuntimeError("The admitted document account has no claim receipt")
                result.claims[browser_leg.endpoint_id] = receipt
            except EndpointBusyError:
                if detailed_preflight:
                    result.preflight_failures.append(
                        _preflight_failure(
                            member_order,
                            browser_leg.endpoint_id,
                            DialDisposition.BUSY,
                            member_tier,
                        )
                    )
                continue
            result.browser_legs.extend(replace(document, selection=selection or document.selection,
                tier=member_tier, order=member_order * 1000 + index)
                for index, document in enumerate(browser_legs))
        targets = build_sip_contact_targets(
            (member,), roster_entries, policy=ring_policy or RingPolicy(),
            exclude_endpoint_id=source_endpoint_id,
        )
        # Compose actual transport offers. An HA offer contributes no native
        # attempt unless the same identity also supplied SIP Contact targets.
        if not targets:
            entry = find_entry(roster_entries, member, include_number=False, include_internal_ids=True)
            if browser_leg is not None or entry is not None and entry.sip_contacts.declared == ():
                continue
        logical_endpoint = (
            runtime.logical_endpoint_for_member(member, peers, roster_entries)
            if runtime.logical_endpoint_for_member is not None
            else None
        )
        # Persisted membership may resolve by internal ID only in Contact expansion.
        # All targets here belong to the same member, even with multiple bindings.
        if targets and targets[0].endpoint_id and runtime.endpoint_registry is not None:
            logical_endpoint = runtime.endpoint_registry.get(targets[0].endpoint_id) or logical_endpoint
        logical_endpoint_id = str(
            getattr(logical_endpoint, "endpoint_id", "") or ""
        ).strip()
        if detailed_preflight and source_endpoint_id and logical_endpoint_id == source_endpoint_id:
            continue
        disposition = endpoint_preflight_disposition(logical_endpoint, call_id=call_id)
        if disposition is not None:
            if detailed_preflight:
                result.preflight_failures.append(
                    _preflight_failure(
                        member_order,
                        logical_endpoint_id,
                        disposition,
                        member_tier,
                    )
                )
            continue

        targets = targets or (None,)
        for contact_order, target in enumerate(targets):
            if len(result.attempts) >= MAX_GROUP_ATTEMPTS:
                if detailed_preflight:
                    _LOGGER.warning(
                        "SIP ring group %s has more than %d dialable contacts; "
                        "excess contacts were skipped",
                        group_name,
                        MAX_GROUP_ATTEMPTS,
                    )
                return
            fallback_id = f"sip:{member_order}:{contact_order}:{member}"
            fallback_order = member_order * 1000 + contact_order
            candidate_id = target.candidate_id if target is not None else fallback_id if detailed_preflight else ""
            tier = target.tier if target is not None else member_tier
            order = target.order if target is not None else fallback_order if detailed_preflight else 0
            endpoint_id = target.endpoint_id if target is not None else ""
            try:
                leg = prepare_group_contact(
                    runtime, source, target=target, member=member, peers=peers,
                    roster_entries=roster_entries, local_name=local_name,
                    candidate_id=candidate_id, tier=tier, order=order,
                )
            except PlanAdmissionError as error:
                if error.cause is not TerminalReason.BUSY:
                    raise
                result.preflight_failures.append((f"preflight:{candidate_id or fallback_id}:busy",
                    endpoint_id or logical_endpoint_id, DialDisposition.BUSY, tier,
                    order if candidate_id else fallback_order))
                continue
            except RuntimeError as err:
                if not detailed_preflight:
                    raise
                _LOGGER.warning(
                    "SIP ring group RTP port allocation failed member=%s: %s",
                    member,
                    err,
                )
                return
            if leg is None:
                continue
            if selection is not None:
                leg.selection = selection
            if not detailed_preflight:
                leg.candidate_id = leg.candidate_id or f"forward:{member_order}"
                leg.order = target.order if target is not None else member_order
                result.attempts.append(leg)
                continue
            if source_endpoint_id and leg.endpoint_id == source_endpoint_id:
                await async_close_outbound_leg(leg)
                continue
            try:
                if leg.endpoint_id:
                    claim_outbound_phone(runtime.registry,
                        call_id,
                        logical_endpoint,
                        endpoint_id=leg.endpoint_id,
                        role="group_candidate",
                    )
                    receipt = runtime.registry.endpoint_claim_receipt(call_id, leg.endpoint_id)
                    if receipt is None:
                        raise RuntimeError("The admitted outbound account has no claim receipt")
                    leg.claim_receipt = receipt
                    result.claims[leg.endpoint_id] = receipt
            except EndpointBusyError:
                await async_close_outbound_leg(leg)
                result.preflight_failures.append(
                    (
                        f"preflight:{leg.candidate_id}:busy",
                        leg.endpoint_id,
                        DialDisposition.BUSY,
                        leg.tier,
                        leg.order,
                    )
                )
                continue
            result.attempts.append(leg)
