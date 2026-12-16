# From https://github.com/n-IA-hane/esphome-intercom
# If my work has helped you, please consider a donation.
# Your support helps me maintain this project and build new ones.
# https://github.com/sponsors/n-IA-hane

"""Expand logical directory members into the currently admitted SIP Contacts."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace

from ...core.sip import SipError, SipUri, parse_sip_uri
from ...core.sip_contacts import SipContact
from ...pbx.plan.dial_plan import RingPolicy
from ...pbx.plan.roster import RosterEntry, find_entry


def explicit_udp_address_book_route(entry: RosterEntry | None, target: SipUri, *, trunk: bool) -> bool:
    """Only a saved, explicitly UDP address receives the static-contact size optimization."""
    if trunk or entry is None or not entry.sip_uri or entry.sip_contacts.registered:
        return False
    try:
        saved = parse_sip_uri(entry.sip_uri)
    except SipError:
        return False
    return (saved == target and saved.scheme == "sip"
            and any(key.lower() == "transport" and str(value).lower() == "udp" for key, value in saved.params))


@dataclass(frozen=True, slots=True)
class SipContactTarget:
    """One physical Contact belonging to a logical dial destination."""

    candidate_id: str
    endpoint_id: str
    member: str
    contact: SipContact
    tier: int
    order: int
    roster_entry: RosterEntry

    @property
    def uri(self) -> str:
        return str(self.contact.uri)

    @property
    def transport(self) -> str:
        return self.contact.transport

    @property
    def q(self) -> float:
        return self.contact.q

    @property
    def user_agent(self) -> str:
        return self.contact.media.user_agent


def _contact_rows(entry: RosterEntry) -> tuple[SipContact, ...]:
    return entry.sip_contacts.contacts()


def build_sip_contact_targets(
    members: Iterable[str],
    entries: list[RosterEntry],
    *,
    policy: RingPolicy,
    exclude_endpoint_id: str = "",
) -> tuple[SipContactTarget, ...]:
    """Expand logical members into q-ordered physical Contact branches."""

    targets: list[SipContactTarget] = []
    excluded = str(exclude_endpoint_id or "").strip()
    for member_order, member in enumerate(members):
        entry = find_entry(entries, str(member), include_number=False, include_internal_ids=True)
        if entry is None or not entry.enabled:
            continue
        identity = (entry.reference.endpoint_id or entry.id).strip()
        # A contact reference identifies a directory destination, not a phone
        # account that can own an endpoint claim.
        endpoint_id = identity if entry.addressing.managed_account else ""
        if excluded and identity == excluded:
            continue
        contacts = _contact_rows(entry)
        q_tiers = {
            q: index for index, q in enumerate(sorted({row.q for row in contacts}, reverse=True))
        }
        base_tier = policy.member_tiers.get(str(member).strip().lower(), 0)
        for contact_order, contact in enumerate(contacts):
            targets.append(
                SipContactTarget(
                    candidate_id=f"{identity}:contact:{contact_order}",
                    endpoint_id=endpoint_id,
                    member=str(member),
                    contact=contact, tier=base_tier + q_tiers[contact.q],
                    order=member_order * 1000 + contact_order,
                    roster_entry=replace(entry, sip_uri=str(contact.uri), metadata=contact.roster_fields()),
                )
            )
    if len({target.candidate_id for target in targets}) != len(targets):
        raise ValueError("dial plan contains duplicate logical endpoint members")
    return tuple(sorted(targets, key=lambda target: (target.tier, target.order)))
