"""Shared candidate preparation for PBX group dialing."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
import logging
from typing import TYPE_CHECKING, Any, Callable

from .dial_fork import DialDisposition
from .dial_plan import RingPolicy, build_sip_contact_targets
from .endpoint_registry import EndpointBusyError, EndpointRegistry
from .outbound_attempts import BrowserLeg, OutboundLeg, async_close_outbound_leg
from .pbx_routing import browser_endpoint_can_ring, caller_matches_group_member
from .ring_group import endpoint_preflight_disposition
from .endpoint_admission import claim_outbound_phone

if TYPE_CHECKING:
    from .pbx_runtime import SipEndpointRuntime
    from .peer import Peer
    from .roster import RosterEntry
    from .sip_listener import SipInvite
    from .routing_selection import DestinationSelection

_LOGGER = logging.getLogger(__name__)
MAX_GROUP_ATTEMPTS = 16
PreflightFailure = tuple[str, str, DialDisposition, int, int]


@dataclass(slots=True)
class GroupCandidateRuntime:
    """Dependencies used to prepare group candidates."""

    registry: SipEndpointRuntime
    endpoint_registry: EndpointRegistry | None
    browser_leg_for_member: Callable[..., BrowserLeg | None]
    prepare_outbound_leg: Callable[..., OutboundLeg | None]
    logical_endpoint_for_member: Callable[..., Any] | None = None


@dataclass(slots=True)
class GroupCandidates:
    """Prepared candidates retained by the owning call lifecycle."""

    attempts: list[OutboundLeg] = field(default_factory=list)
    browser_legs: list[BrowserLeg] = field(default_factory=list)
    preflight_failures: list[PreflightFailure] = field(default_factory=list)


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
    kwargs = (
        {"source_endpoint_id": source_endpoint_id}
        if source_endpoint_id is not None
        else {}
    )
    return caller_matches_group_member(
        getattr(invite, "routing_caller", invite.caller),
        invite.source_host,
        member,
        peers,
        **kwargs,
    )


async def async_prepare_group_candidates(
    result: GroupCandidates,
    runtime: GroupCandidateRuntime,
    *,
    invite: SipInvite,
    members: list[str],
    peers: list[Peer],
    roster_entries: list[RosterEntry],
    local_name: str,
    ring_policy: RingPolicy | None = None,
    source_endpoint_id: str = "",
    group_name: str = "",
    excluded_endpoint_ids: frozenset[str] = frozenset(),
    selection: DestinationSelection | None = None,
) -> None:
    """Adapt real SIP ingress to the shared account admission implementation."""
    await async_prepare_account_candidates(
        result, runtime, call_id=invite.call_id, members=members, peers=peers,
        roster_entries=roster_entries, local_name=local_name, ring_policy=ring_policy,
        source_endpoint_id=source_endpoint_id, group_name=group_name,
        excluded_endpoint_ids=excluded_endpoint_ids,
        member_matches_source=lambda member: _caller_matches(invite, member, peers, source_endpoint_id),
        outbound_context={"invite": invite},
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
    outbound_context: dict[str, Any] | None = None,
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
        browser_leg = runtime.browser_leg_for_member(member, peers, roster_entries)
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
                    endpoint, call_id=call_id, browser=True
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
            result.browser_legs.append(
                replace(browser_leg, selection=selection) if selection is not None else browser_leg)
        targets = build_sip_contact_targets(
            (member,), roster_entries, policy=ring_policy or RingPolicy(),
            exclude_endpoint_id=source_endpoint_id,
        )
        # Compose actual transport offers. An HA offer contributes no native
        # attempt unless the same identity also supplied SIP Contact targets.
        if not targets and browser_leg is not None:
            continue
        logical_endpoint = (
            runtime.logical_endpoint_for_member(member, peers, roster_entries)
            if runtime.logical_endpoint_for_member is not None
            else None
        )
        logical_endpoint_id = str(
            getattr(logical_endpoint, "endpoint_id", "") or ""
        ).strip()
        if detailed_preflight and logical_endpoint_id == source_endpoint_id:
            continue
        if detailed_preflight:
            disposition = endpoint_preflight_disposition(
                logical_endpoint, call_id=call_id, browser=False
            )
            if disposition is not None:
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
            kwargs = {
                "member": member,
                "peers": peers,
                "roster_entries": roster_entries,
                "local_name": local_name,
                "local_rtp_port_index": 1,
                **(outbound_context or {}),
            }
            if detailed_preflight or target is not None:
                candidate_id = (
                    target.candidate_id
                    if target is not None
                    else f"sip:{member_order}:{contact_order}:{member}"
                )
                kwargs.update(
                    uri_override=target.uri if target is not None else "",
                    endpoint_id_override=getattr(target, "endpoint_id", ""),
                    peer_user_agent_override=getattr(target, "user_agent", ""),
                    roster_entry_override=getattr(target, "roster_entry", None),
                    candidate_id=candidate_id,
                    tier=target.tier if target is not None else member_tier,
                    order=(
                        target.order
                        if target is not None
                        else member_order * 1000 + contact_order
                    ),
                )
            try:
                leg = runtime.prepare_outbound_leg(**kwargs)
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
            if leg.endpoint_id == source_endpoint_id:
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
