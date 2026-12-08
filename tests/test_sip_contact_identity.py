"""SIP contact references are not claims on logical phone accounts."""

import pytest

from custom_components.voip_stack.drivers.sip.contact_targets import build_sip_contact_targets
from custom_components.voip_stack.pbx.plan.dial_plan import RingPolicy
from custom_components.voip_stack.pbx.plan.directory import DirectoryReference
from custom_components.voip_stack.pbx.plan.roster import RosterEntry


@pytest.mark.parametrize("kind,claims_account", [
    ("contact", False), ("sip_account", True), ("esphome", True),
    # The legacy account kind is supported; a role/origin is not an account kind.
    ("browser", True), ('browser_phone', False),
])
def test_contact_target_keeps_directory_identity_separate_from_phone_claim(kind, claims_account):
    identity = f"{kind}:independent-destination"
    entry = RosterEntry("Destination", sip_uri="sip:wire-user@192.0.2.1:5090",
        reference=DirectoryReference(endpoint_id=identity, endpoint_kind=kind))
    (target,) = build_sip_contact_targets(("Destination",), [entry], policy=RingPolicy())
    assert target.endpoint_id == (identity if claims_account else "")
    assert target.candidate_id == f"{identity}:contact:0"
    assert target.uri == entry.sip_uri
    assert target.roster_entry.reference == entry.reference


@pytest.mark.parametrize('kind', ['contact', 'sip_account'])
def test_source_exclusion_uses_stable_identity_for_contacts_and_accounts(kind):
    identity = f'{kind}:stable-source'
    source = RosterEntry('source-row', name='Source', sip_uri='sip:source@192.0.2.1:5090',
        reference=DirectoryReference(endpoint_id=identity, endpoint_kind=kind))
    other = RosterEntry('other-row', name='Other', sip_uri='sip:other@192.0.2.2:5090',
        reference=DirectoryReference(endpoint_id='contact:other', endpoint_kind='contact'))
    policy = RingPolicy()
    unexcluded = build_sip_contact_targets(('Source', 'Other'), [source, other], policy=policy)
    assert len(unexcluded) == 2
    assert unexcluded[0].candidate_id == f'{identity}:contact:0'
    assert unexcluded[0].endpoint_id == (identity if kind == 'sip_account' else '')
    assert build_sip_contact_targets(('Source',), [source], policy=policy,
        exclude_endpoint_id=identity) == ()
    (selected,) = build_sip_contact_targets(('Source', 'Other'), [source, other],
        policy=policy, exclude_endpoint_id=identity)
    assert selected.candidate_id == 'contact:other:contact:0'
    assert selected.endpoint_id == ''
    assert selected.uri == other.sip_uri and selected.tier == 0
    assert selected.roster_entry.reference == other.reference
