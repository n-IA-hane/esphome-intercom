"""The caller policy preserves numbering and never doubles as credentials."""

import pytest

from custom_components.voip_stack.drivers.sip.outbound_identity import normalized_outbound_identity_config, resolve_trunk_caller
from custom_components.voip_stack.pbx.account.phone_policy import PhonePolicy


@pytest.mark.parametrize("mode,expected", [("caller", "sip:+39061234101@origin.example"),
                                          ("account", "sip:+39061234101@origin.example"),
                                          ("trunk", "sip:+3906123400@provider.example")])
def test_forwarded_originator_and_force_trunk_have_explicit_different_results(mode, expected):
    identity = resolve_trunk_caller({
        "trunk_caller_id_policy": mode, "trunk_username": "registration", "trunk_auth_username": "digest-login",
        "trunk_caller_id": "+3906123400", "trunk_caller_name": "Office",
        "trunk_domain": "provider.example", "trunk_server": "192.0.2.2",
    }, caller_user="+39061234101", caller_name="Remote caller", caller_uri="sip:+39061234101@origin.example")
    assert identity.uri == expected
    assert identity.name == ("Office" if mode == "trunk" else "Remote caller")
    assert identity.fixed is (mode == "trunk")


def test_outbound_account_number_does_not_change_account_or_trunk_selection():
    policy = PhonePolicy.from_data({"outbound_trunk_id": "office", "outbound_caller_id": "+39061234101", "outbound_caller_name": "Reception"})
    assert policy.as_data() == {"outbound_trunk_id": "office", "outbound_caller_id": "+39061234101", "outbound_caller_name": "Reception"}
    assert not policy.requires_ha_routing


@pytest.mark.parametrize("field,value", [("trunk_caller_id", "sip:101@example.org"),
                                        ("trunk_caller_name", "Reception\r\nContact: bad"),
                                        ("trunk_caller_id_policy", "guess")])
def test_invalid_persisted_identity_is_rejected(field, value):
    with pytest.raises(ValueError):
        normalized_outbound_identity_config({field: value})


def test_legacy_trunk_default_keeps_registration_user_and_domain_fallback():
    selected = resolve_trunk_caller({"trunk_username": "provider-user", "trunk_server": "pbx.example"},
        caller_user="101", caller_name="Reception")
    assert selected.uri == "sip:provider-user@pbx.example"
    assert selected.name == "provider-user"


def test_explicit_logical_domain_is_distinct_from_the_registrar_address():
    selected = resolve_trunk_caller({"trunk_username": "427", "trunk_domain": "voice.example", "trunk_server": "192.0.2.1"},
        caller_user="101", caller_name="Reception")
    assert selected.uri == "sip:427@voice.example"


DIRECT_LINE = {"trunk_caller_id_policy": "direct", "trunk_username": "registration", "trunk_caller_id": "0610203",
               "trunk_server": "pbx.example",
               "trunk_did_blocks": [{"prefix": "0610203", "digits": 2, "extension_prefix": "4"}],
               "trunk_did_exceptions": [{"number": "0610204", "destination": "401"}, {"number": "0610205", "reject": True}]}


@pytest.mark.parametrize(("number", "shown"), [
    ("061020310", "061020310"), ("0610204", "0610204"),
    ("0610205", "0610203"), ("06102031", "0610203"), ("0610203100", "0610203"), ("+39061020310", "0610203"), ("", "0610203"),
], ids=["block", "exact", "rejected", "short", "long", "other-format", "none"])
def test_direct_line_shows_only_the_account_numbers_it_owns(number, shown):
    identity = resolve_trunk_caller(DIRECT_LINE, caller_user="410", caller_name="Alex", account_username="alex",
                                    outbound_caller_id=number)
    assert identity.uri == f"sip:{shown}@pbx.example"
    assert identity.name == ("Alex" if shown == number else "0610203")
    assert identity.fixed


def test_direct_line_never_presents_a_forwarded_outside_caller():
    identity = resolve_trunk_caller(DIRECT_LINE, caller_user="061020310", caller_name="Customer",
                                    caller_uri="sip:061020310@origin.example", outbound_caller_id="061020310")
    assert identity.uri == "sip:0610203@pbx.example"
