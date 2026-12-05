"""Dial fallback policy consumes causes without importing a transport driver."""

from dataclasses import dataclass

import pytest

from tests.support.module_loader import load_voip_stack_module

causes = load_voip_stack_module("pbx.call.causes")
policy = load_voip_stack_module("pbx.account.phone_policy")
fallback = load_voip_stack_module("pbx.plan.failure_policy").phone_failure_for_cause


@dataclass(frozen=True)
class Account:
    policy: policy.PhonePolicy


@pytest.mark.parametrize("cause", list(causes.TerminalReason))
def test_fallback_keeps_no_answer_busy_and_unavailable_distinct(cause):
    targets = {
        "no_answer": policy.PhoneDestination(policy.DestinationKind.CONTACT, "timeout-destination"),
        "busy": policy.PhoneDestination(policy.DestinationKind.CONTACT, "busy-destination"),
        "unavailable": policy.PhoneDestination(policy.DestinationKind.CONTACT, "offline-destination"),
    }
    account = Account(policy.PhonePolicy(**targets))
    expected = {
        causes.TerminalReason.NO_ANSWER: "no_answer",
        causes.TerminalReason.TIMEOUT: "no_answer",
        causes.TerminalReason.BUSY: "busy",
        causes.TerminalReason.DND: "busy",
        causes.TerminalReason.UNAVAILABLE: "unavailable",
        causes.TerminalReason.TRANSPORT_UNREACHABLE: "unavailable",
    }.get(cause)
    assert fallback(account, cause) is (targets[expected] if expected else None)
    assert fallback(None, cause) is None


@pytest.mark.parametrize("diagnostic", ["busy", "sip_486", 486, None])
def test_free_diagnostic_cannot_select_an_account_fallback(diagnostic):
    with pytest.raises(TypeError):
        fallback(Account(policy.PhonePolicy()), diagnostic)
