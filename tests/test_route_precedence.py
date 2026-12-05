"""Overlapping initial routes are ordered independently of async completion."""

import importlib
from itertools import permutations
from pathlib import Path
import sys
from types import ModuleType

import pytest


PACKAGE = "voip_stack_route_precedence_test"
package = ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack")]
sys.modules[PACKAGE] = package
module = importlib.import_module(f"{PACKAGE}.pbx.plan.route_precedence")
matching = importlib.import_module(f"{PACKAGE}.ha.automation.automation_routing")


@pytest.mark.parametrize("options", [
    {"destination": "123", "priority": -1000},
    {"destination_number": "123", "destination_match": "exact"},
    {"destination_account": "account-device"},
    {"destination_entity": "event.phone"},
    {"called_number": "123"},
    {"destination_number": "123", "destination_range_end": "123", "destination_match": "range"},
])
def test_exact_destination_beats_broad_rule_even_with_higher_priority(options):
    broad = {"destination": ".*", "destination_match": "pattern", "priority": 1000}
    assert module.route_precedence(options) > module.route_precedence(broad)


def test_specificity_and_then_priority_order_overlapping_filters():
    rules = [
        {},
        {"destination": "[0-9]+", "destination_match": "pattern"},
        {"destination": "1", "destination_range_end": "99999", "destination_match": "range"},
        {"destination": "100", "destination_range_end": "199", "destination_match": "range"},
        {"destination": "1", "destination_match": "prefix"},
        {"destination": "12", "destination_match": "prefix"},
        {"destination": "123"},
        {"destination": "123", "caller": "4", "caller_match": "prefix"},
        {"destination": "123", "caller": "45"},
        {"destination": "123", "caller": "45", "ingress": "trunk"},
        {"destination": "123", "caller": "45", "ingress": "trunk", "priority": 1},
    ]
    assert all(module.route_precedence(left) < module.route_precedence(right)
               for left, right in zip(rules, rules[1:]))
    assert module.route_precedence({"destination": ".*", "destination_match": "pattern"}) == (
        module.route_precedence({"destination": "[0-9]{3}", "destination_match": "pattern"}))


def test_priority_is_not_an_event_filter():
    assert matching.matches_call({"callee": "123"}, {"destination": "123", "priority": 50})


@pytest.mark.parametrize("order", list(permutations(("broad", "prefix", "exact"))))
def test_all_submission_orders_select_only_the_highest_destination(order):
    accepted = []
    window = module.RouteProposalWindow({
        "broad": {"destination": ".*", "destination_match": "pattern"},
        "prefix": {"destination": "1", "destination_match": "prefix"},
        "exact": {"destination": "123"},
    }, valid=lambda: True, ambiguous=lambda: accepted.append("ambiguous"))
    for actor in order:
        window.submit(actor, {"destination": actor}, lambda actor=actor: accepted.append(actor))
    assert accepted == ["exact"] and window.closed


def test_false_condition_and_observational_rules_release_lower_proposal():
    accepted = []
    window = module.RouteProposalWindow({
        "conditional": {"destination": "123"},
        "observer": {"destination": "12", "destination_match": "prefix"},
        "fallback": {},
    }, valid=lambda: True, ambiguous=lambda: accepted.append("ambiguous"))
    window.submit("fallback", {"destination": "reception"}, lambda: accepted.append("reception"))
    assert not accepted
    window.complete("conditional")
    assert not accepted
    window.complete("observer")
    assert accepted == ["reception"]


@pytest.mark.parametrize("order", [("first", "second"), ("second", "first")])
@pytest.mark.parametrize("same_choice", [False, True])
def test_equal_rank_deduplicates_same_choice_or_rejects_conflict(order, same_choice):
    accepted = []
    window = module.RouteProposalWindow({"first": {}, "second": {}},
        valid=lambda: True, ambiguous=lambda: accepted.append("ambiguous"))
    for actor in order:
        destination = "same" if same_choice else actor
        window.submit(actor, {"destination": destination}, lambda value=destination: accepted.append(value))
    assert accepted == (["same"] if same_choice else ["ambiguous"])


def test_explicit_priority_resolves_equal_specificity_and_lower_rules_do_not_delay():
    accepted = []
    window = module.RouteProposalWindow({"first": {"priority": 1}, "second": {}},
        valid=lambda: True, ambiguous=lambda: accepted.append("ambiguous"))
    window.submit("first", {"destination": "chosen"}, lambda: accepted.append("chosen"))
    assert accepted == ["chosen"] and window.closed
    window.submit("second", {"destination": "late"}, lambda: accepted.append("late"))
    assert accepted == ["chosen"]


def test_existing_deadline_selects_best_available_choice_without_waiting_for_observer():
    accepted = []
    window = module.RouteProposalWindow({"slow_observer": {"destination": "123"}, "fallback": {}},
        valid=lambda: True, ambiguous=lambda: accepted.append("ambiguous"))
    window.submit("fallback", {"destination": "reception"}, lambda: accepted.append("reception"))
    assert not accepted
    window.expire()
    assert accepted == ["reception"]
    window.submit("slow_observer", {"destination": "too late"}, lambda: accepted.append("too late"))
    assert accepted == ["reception"]


def test_deadline_without_proposals_and_retired_call_never_commit_a_route():
    accepted, live = [], [True]
    window = module.RouteProposalWindow({"rule": {}}, valid=lambda: live[0],
        ambiguous=lambda: accepted.append("ambiguous"))
    window.expire()
    window.submit("rule", {}, lambda: accepted.append("late"))
    assert not accepted
    window = module.RouteProposalWindow({"rule": {}, "observer": {}}, valid=lambda: live[0],
        ambiguous=lambda: accepted.append("ambiguous"))
    window.submit("rule", {}, lambda: accepted.append("retired"))
    live[0] = False
    window.complete("observer")
    window.expire()
    assert not accepted
