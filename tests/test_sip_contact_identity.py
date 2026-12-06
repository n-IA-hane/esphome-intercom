"""SIP contact references are not claims on logical phone accounts."""

import pytest

from custom_components.voip_stack.drivers.sip.contact_targets import build_sip_contact_targets
from custom_components.voip_stack.pbx.plan.dial_plan import RingPolicy
from custom_components.voip_stack.pbx.plan.directory import DirectoryReference
from custom_components.voip_stack.pbx.plan.roster import RosterEntry


@pytest.mark.parametrize("kind,claims_account", [
    ("contact", False), ("sip_account", True), ("esphome", True),
    ("browser", True), ("ha_softphone", True),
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
