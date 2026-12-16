# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Connect the current account offer to authenticated registration changes."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING
from uuid import uuid4

from ....drivers.sip.contact_targets import build_sip_contact_targets
from ....drivers.sip.outbound_attempts import async_close_outbound_leg
from ....pbx.dial.offers import DialDisposition, DialOutcome
from ....pbx.dial.preflight import endpoint_preflight_disposition
from ....pbx.plan.dial_plan import RingPolicy
from ....pbx.plan.errors import PlanAdmissionError
from .group_candidates import (
    MAX_GROUP_ATTEMPTS,
    GroupCandidates,
    GroupOfferSource,
    prepare_group_contact,
)
from .live_contacts import LiveContacts, ProbeTasks

if TYPE_CHECKING:
    from ....core.sip import SipUri
    from ....drivers.sip.outbound_attempts import OutboundLeg
    from ....drivers.sip.sip_registrar import SipRegistrar, SipRegistration
    from ....pbx.dial.offers import DialCandidate, LegCloseMode
    from ....pbx.plan.roster import RosterEntry
    from .forward_group import ForwardGroup

_LOGGER = logging.getLogger(__name__)


def _current_bindings(registrar: SipRegistrar, uri: SipUri | None, username: str) -> tuple[SipRegistration, ...]:
    """A GRUU selects a single instance even when the account has more devices."""
    if uri is not None and any(key.casefold() == "gr" for key, _ in uri.params):
        return tuple(item for item in registrar.resolve_gruu(uri) or ()
                     if item.username.casefold() == username.casefold())
    return registrar.registered_contacts(username)


def _registered_entry(registrar: SipRegistrar, original: RosterEntry,
                      bindings: tuple[SipRegistration, ...]) -> RosterEntry:
    """Retain the directory identity but route only to the selected bindings."""
    account = registrar.accounts[bindings[0].username.casefold()]
    fresh = registrar.entry_for_bindings(account, bindings)
    return replace(original, sip_uri=fresh.sip_uri, contact_leases=fresh.contact_leases,
                   metadata={**original.metadata, **fresh.metadata})


def redirect_instance_entry(
    registrar: SipRegistrar | None, uri: SipUri, entries: list[RosterEntry],
) -> RosterEntry | None:
    """Resolve a local public or temporary GRUU without falling back to the full account."""
    if registrar is None or not registrar.enabled:
        return None
    bindings = registrar.resolve_gruu(uri)
    if not bindings:
        return None
    username = bindings[0].username.casefold()
    account = registrar.accounts.get(username)
    if account is None or not account.enabled:
        return None
    for entry in entries:
        if (entry.enabled and entry.addressing.managed_account and entry.account_username.casefold() == username
                and entry.sip_contacts.declared != ()):
            return _registered_entry(registrar, entry, bindings)
    return None


@dataclass(frozen=True, slots=True)
class RedirectOffers:
    """A 302 has its own inventory and Contact ranks under the original queue ticket."""

    candidates: GroupCandidates
    policy: RingPolicy
    queue_identity: str
    registration_tiers: dict[int, int]
    # Two GRUUs of one account may be offered at different Contact priorities.
    instance_targets: dict[str, SipUri] = field(default_factory=dict)


async def async_prepare_live_leg(
    *, group: ForwardGroup, endpoint_id: str, binding: SipRegistration,
    active: tuple[DialCandidate, ...], registrar: SipRegistrar, redirect: RedirectOffers | None = None,
) -> OutboundLeg | None:
    """Add a fresh physical offer under the current subscriber reservation."""
    operation = group.operation
    plan, source = operation.plan, operation.source
    inventory = redirect.candidates if redirect else group.candidates
    claim = inventory.claims.get(endpoint_id)
    endpoint = group.endpoints.get(endpoint_id)
    dial = group.dial_attempt
    account = registrar.accounts.get(binding.username.casefold())
    if (not registrar.enabled or account is None or not account.enabled or endpoint is None
            or endpoint.username.casefold() != account.username.casefold()
            or endpoint_id == source.driver.endpoint_id or claim is None
            or claim.session is not group.session or dial is None
            or len(inventory.attempts) + len(inventory.preparing) >= MAX_GROUP_ATTEMPTS):
        return None

    def current() -> bool:
        return (claim.current and dial.accepting and dial.has_claim(endpoint_id)
                and group.endpoints.get(endpoint_id) is endpoint
                and endpoint_preflight_disposition(endpoint, call_id=source.call_id) is None)

    if not current():
        return None
    ids = {candidate.candidate_id for candidate in active if candidate.endpoint_id == endpoint_id}
    if redirect and redirect.instance_targets:
        ids = {key for key in ids if key not in redirect.instance_targets or any(
            item is binding for item in registrar.resolve_gruu(redirect.instance_targets[key]) or ())}
    # A branch following a 302 remains scheduled while its physical leg is closed.
    # A still-active sibling, but never the redirected leg itself, can admit a Contact.
    sibling = inventory.active_sip_leg(ids)
    if sibling is None:
        # A second move can invalidate an admitted replacement before its INVITE.
        # The scheduler keeps its slot active for this refresh only.
        sibling = next((leg for key, leg in inventory.preparing.items() if key in ids), None)
    if sibling is None:
        sibling = next((leg for leg in inventory.browser_legs
                        if leg.endpoint_id == endpoint_id and leg.candidate_id in ids), None)
    if sibling is None:
        return None
    original = next((entry for entry in plan.roster_entries
                     if entry.reference.endpoint_id == endpoint_id), None)
    if (original is None or not original.enabled or not original.addressing.managed_account
            or original.sip_contacts.declared == ()
            or (not redirect and plan.decision.account is not None and group.entry.sip_contacts.declared == ())):
        return None

    uri = (redirect.instance_targets.get(sibling.candidate_id) if redirect
           else getattr(operation.invite, "request_uri", None))
    bindings = _current_bindings(registrar, uri, account.username)
    if not any(item is binding for item in bindings):
        return None
    entry = _registered_entry(registrar, original, bindings)
    targets = build_sip_contact_targets(
        (sibling.member,), [entry], policy=redirect.policy if redirect else plan.ring_policy or RingPolicy(),
        exclude_endpoint_id=source.driver.endpoint_id,
    )
    target = next((item for item in targets
                   if item.endpoint_id == endpoint_id and item.uri == binding.contact_uri
                   and item.contact.lease is not None
                   and item.contact.lease.generation == binding.capability_generation), None)
    tier = redirect.registration_tiers[sibling.tier] if redirect else sibling.tier
    if target is None or target.tier > tier:
        return None

    capabilities = source.media_capabilities
    offer = GroupOfferSource(operation.invite, source.call_id, capabilities, 0 if capabilities is not None else 1)
    local_name = operation.invite.caller
    if not local_name:
        from ...runtime.local_identity import home_phone_name
        local_name = home_phone_name(operation.runtime.hass)
    leg = None
    admitted = False
    try:
        leg = prepare_group_contact(
            group.preparation, offer, target=target, member=sibling.member, peers=plan.peers,
            roster_entries=[entry if row is original else row for row in plan.roster_entries],
            local_name=local_name, candidate_id=f"{endpoint_id}:live:{uuid4().hex}",
            tier=sibling.tier, order=sibling.order,
        )
        if leg is None or leg.endpoint_id != endpoint_id:
            return None
        leg.selection = sibling.selection
        leg.claim_receipt = claim
        if not redirect and plan.decision.account is not None:
            leg.target_display_name = plan.destination
        if await operation._validate_source_for_destination(leg) is False:
            return None
        if not current() or not any(item is binding for item in _current_bindings(
                registrar, uri, account.username)):
            return None
        if redirect and uri is not None:
            redirect.instance_targets[leg.candidate_id] = uri
        admitted = True
        return leg
    except (PlanAdmissionError, RuntimeError, OSError, ValueError):
        _LOGGER.debug("Could not prepare additional SIP contact for %s", endpoint_id, exc_info=True)
        return None
    finally:
        if leg is not None and not admitted:
            await async_close_outbound_leg(leg)


def live_account_contacts(
    group: ForwardGroup,
    add_contact: Callable[[OutboundLeg], DialCandidate],
    get_registrar: Callable[[], SipRegistrar | None],
    *,
    redirect: RedirectOffers | None = None,
    probes: ProbeTasks | None = None,
) -> LiveContacts | None:
    """Retain the original account claim, Dial operation and queue reservation."""
    registrar = get_registrar()
    if registrar is None or not registrar.enabled or group.operation.pickup_claim is not None:
        return None
    inventory = redirect.candidates if redirect else group.candidates
    accounts = {
        identity: endpoint.username for identity in inventory.claims
        if (endpoint := group.endpoints.get(identity)) is not None
        and endpoint.username and endpoint.username.casefold() in registrar.accounts
    }
    if not accounts:
        return None

    def current(identity: str) -> bool:
        dial = group.dial_attempt
        claim = inventory.claims.get(identity)
        queue = group.operation.queue_offer
        return (dial is not None and dial.accepting and not group.route_future.done()
                and not group.session.termination_started.is_set()
                and claim is not None and claim.current and dial.has_claim(identity)
                and group.operation.registry.is_generation_current(
                    group.operation.source.call_id, group.generation)
                and (queue is None or queue.owns_reservation(redirect.queue_identity if redirect else identity))
                and get_registrar() is registrar and registrar.enabled)

    async def prepare(
        identity: str, binding: SipRegistration, active: tuple[DialCandidate, ...],
    ) -> DialCandidate | None:
        leg = await async_prepare_live_leg(group=group, endpoint_id=identity, binding=binding,
                                           active=active, registrar=registrar, redirect=redirect)
        if leg is None:
            return None
        try:
            if not current(identity):
                await async_close_outbound_leg(leg)
                return None
            candidate = add_contact(leg)

            async def dial_current() -> DialOutcome:
                # A registration or a queue reservation may change after preparation.
                uri = (redirect.instance_targets.get(leg.candidate_id) if redirect
                       else getattr(group.operation.invite, "request_uri", None))
                if (not current(identity) or not any(
                        row.contact_uri == binding.contact_uri and row.transport == binding.transport
                        and row.instance_id == binding.instance_id and row.reg_id == binding.reg_id
                        for row in _current_bindings(registrar, uri, binding.username))):
                    return DialOutcome(DialDisposition.CANCELLED)
                inventory.preparing.pop(candidate.candidate_id, None)
                return await candidate.dial()

            guarded = replace(candidate, dial=dial_current)
            owner = group.dial_attempt
            if redirect:
                bound = owner.extension_candidate(guarded, leg)
            else:
                bound, = owner.bind_candidates(
                    [guarded], {guarded.candidate_id: leg}, group.adopt_winner, owner.owns_adoption)

            async def close(mode: LegCloseMode) -> None:
                # The redirect's inner offer can close before the scheduler
                # releases its slot. Only the latter ends this preparation.
                try:
                    await bound.close(mode)
                finally:
                    inventory.preparing.pop(bound.candidate_id, None)
                    if redirect:
                        redirect.instance_targets.pop(bound.candidate_id, None)

            # Count prepared legs against the limit without exposing them as queue attempts.
            inventory.preparing[bound.candidate_id] = leg
            return replace(bound, close=close)
        except BaseException:
            await async_close_outbound_leg(leg)
            raise

    registered = frozenset(
        (lease.account_username.casefold(), lease.uri)
        for entry in group.operation.plan.roster_entries for lease in entry.contact_leases
    )
    # Check again at cancellation time. A superseded SIP leg may now be
    # hosting an independent redirected fork under the same scheduler task.
    return LiveContacts(registrar, accounts, inventory.attempts, prepare, current, registered=registered, probes=probes,
                        try_retire=inventory.try_retire_superseded)
