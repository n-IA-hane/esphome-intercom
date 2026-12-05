"""Behavioral tests for transport-independent PBX routing rules."""

from __future__ import annotations


import pytest

from .support.module_loader import load_voip_stack_module

phone_contract = load_voip_stack_module("pbx.account.phone_endpoint")
PhoneEndpoint = phone_contract.PhoneEndpoint


Peer = load_voip_stack_module("pbx.plan.peer").Peer


@pytest.fixture
def routing():
    return load_voip_stack_module("pbx.plan.pbx_routing")


def test_group_members_preserve_order_and_remove_case_duplicates(routing) -> None:
    assert routing.unique_group_members(" Casa, Test, casa, , WS3 ") == [
        "Casa",
        "Test",
        "WS3",
    ]




@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        (None, False),
        (PhoneEndpoint("online", "Online", "browser", availability="available"), True),
        (PhoneEndpoint("offline", "Offline", "browser", availability="offline"), False),
        (PhoneEndpoint("dnd", "DND", "browser", dnd=True, availability="available"), False),
        (PhoneEndpoint("disabled", "Disabled", "browser", availability="unavailable"), False),
    ],
)
def test_browser_ring_eligibility_requires_online_account_policy(
    routing,
    endpoint,
    expected,
) -> None:
    assert routing.browser_endpoint_can_ring(endpoint) is expected


def test_originating_endpoint_is_excluded_by_identity_before_transport(routing) -> None:
    peers = [
        Peer(name="Casa", host="10.0.0.5", endpoint_id="casa"),
        Peer(name="Test", host="10.0.0.5", endpoint_id="test"),
    ]

    assert routing.caller_matches_group_member("Casa", "", "casa", peers)
    assert routing.caller_matches_group_member(
        "anonymous",
        "10.0.0.5",
        "Test",
        peers,
        source_endpoint_id="test",
    )
    assert not routing.caller_matches_group_member(
        "anonymous",
        "10.0.0.5",
        "Test",
        peers,
    )


def test_unique_legacy_host_can_identify_originating_member(routing) -> None:
    peers = [Peer(name="WS3", host="10.0.0.7", endpoint_id="")]

    assert routing.caller_matches_group_member(
        "anonymous",
        "10.0.0.7",
        "WS3",
        peers,
    )
