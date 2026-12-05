"""Operation authority survives arbitration and retained physical participants."""

from dataclasses import FrozenInstanceError
import importlib
from pathlib import Path
import sys
from types import ModuleType
from types import SimpleNamespace

import pytest


PACKAGE = "voip_stack_routing_selection_test"
package = ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack")]
sys.modules[PACKAGE] = package
phases = importlib.import_module(f"{PACKAGE}.pbx.call.phases")
selection = importlib.import_module(f"{PACKAGE}.pbx.plan.routing")
route_selection = importlib.import_module(f"{PACKAGE}.pbx.call.route_selection")
precedence = importlib.import_module(f"{PACKAGE}.pbx.plan.route_precedence")
runtime = importlib.import_module(f"{PACKAGE}.pbx.runtime.registry")
sip_calls = importlib.import_module(f"{PACKAGE}.drivers.sip.calls")
session_types = importlib.import_module(f"{PACKAGE}.pbx.call.session")


def test_selection_binds_one_destination_and_immutable_authority():
    selected = route_selection.DestinationSelection.collected("111")
    assert selected.require_destination(" 111 ") is selected
    with pytest.raises(ValueError):
        selected.require_destination("12025550123")
    with pytest.raises(FrozenInstanceError):
        selected.destination = "12025550123"
    redirected = selected.redirected("12025550123")
    assert redirected.destination == "12025550123"
    assert redirected.scope is selected.scope
    assert redirected.source is selected.source
    configured = route_selection.DestinationSelection.configured("12025550123")
    assert configured.source is route_selection.DestinationSource.CONFIGURATION
    assert configured.scope is route_selection.DestinationScope.EXTERNAL_DESTINATIONS
    assert selected.destination == "111"


def test_proposals_retain_exact_selection_and_zero_timeout_without_metadata_copy():
    selected = route_selection.DestinationSelection.collected("111")
    choice = route_selection.RouteChoice(action="forward", selection=selected, ringing_timeout=0)
    assert route_selection.RouteChoice.from_payload(choice) is choice
    accepted = []
    window = precedence.RouteProposalWindow({"digits": {}}, valid=lambda: True,
        ambiguous=lambda: accepted.append("ambiguous"))
    window.submit("digits", choice, lambda: accepted.append(choice))
    assert accepted == [choice]
    assert accepted[0].selection is selected
    assert accepted[0].ringing_timeout == 0
    with pytest.raises(ValueError):
        route_selection.RouteChoice.from_payload({"destination": "222"}, selection=selected)


def test_identical_digits_with_different_exit_authority_are_not_equivalent_proposals():
    accepted = []
    window = precedence.RouteProposalWindow({"local": {}, "external": {}},
        valid=lambda: True, ambiguous=lambda: accepted.append("ambiguous"))
    for actor, allow_external in (("local", False), ("external", True)):
        choice = route_selection.RouteChoice(action="forward", selection=route_selection.DestinationSelection.collected(
            "111", allow_external_numbers=allow_external))
        window.submit(actor, choice, lambda value=choice: accepted.append(value))
    assert accepted == ["ambiguous"]


@pytest.mark.asyncio
async def test_sip_offer_identifies_selected_endpoint_before_answer_and_watcher_reattachment():
    calls = runtime.CallRegistry(allow_dark_sessions=True)
    session = calls.upsert("C1", state="ringing", owner="bridge")
    selected = route_selection.DestinationSelection.collected("111")
    client = SimpleNamespace(dialog_ids=SimpleNamespace(call_id="wire-C2"), close=lambda: None)
    try:
        sip_calls.attach_sip_client(calls, "C1", "wire-C2", client, state="calling",
            endpoint_id="111", selection=selected)
        leg = sip_calls.client_leg_for(calls, client)
        assert leg is session.legs["wire-C2"]
        assert leg.endpoint_id == "111" and leg.selection is selected
        sip_calls.attach_sip_client(calls, "C1", "wire-C2", client, state="ringing")
        assert sip_calls.client_leg_for(calls, client) is leg
        assert leg.endpoint_id == "111" and leg.selection is selected
    finally:
        # This test exercises registration, not a transport's close coroutine.
        calls.remove_leg("C1", "wire-C2")
        await calls.shutdown()


@pytest.mark.asyncio
async def test_retained_leg_keeps_selection_when_c2_is_absorbed_without_moving_operation_cache():
    calls = runtime.CallRegistry(allow_dark_sessions=True)
    first = calls.upsert("C1", state="in_call", owner="bridge", origin="trunk", inbound_trunk_id="incoming")
    second = calls.upsert("C2", state="in_call", owner="bridge", source_endpoint_id="restricted")
    selected = route_selection.DestinationSelection.collected("111")
    retained = calls.add_leg("C2", "C2", kind=phases.LegKind.SIP, role="callee", state="in_call", selection=selected)
    second.artifacts.routing_decisions[("initial", "C2")] = route_selection.RouteChoice(selection=selected)
    try:
        with session_types.SessionHandoff(calls, first, second):
            calls.remove_leg("C2", retained.leg_id)
            first.add_leg(retained)
            calls.add_leg("C1", retained.leg_id, kind=phases.LegKind.SIP, role="callee", state="in_call")
            first.inherit_routing(first, second)
            first.absorb_consultation(second)
        assert first.legs["C2"] is retained and retained.selection is selected
        assert first.routing_origin.origin == "trunk" and first.routing_origin.inbound_trunk_id == "incoming"
        assert "restricted" in first.routing_permissions.endpoint_ids
        assert first.artifacts.routing_decisions == {}
        assert "routing_decisions" not in first.metadata
        assert calls.control_session("C2") is None
        await calls.request_termination("C2", session_types.TerminationIntent(session_types.TerminalReason.FORWARDED))
        assert first.live and first.legs["C2"].selection is selected
        assert calls.control_session("C2") is None
    finally:
        await calls.shutdown()


@pytest.mark.asyncio
async def test_failed_handoff_restores_exact_selection_control_and_origin():
    calls = runtime.CallRegistry(allow_dark_sessions=True)
    session = calls.upsert("C1", state="in_call", owner="bridge",
        origin="trunk", inbound_trunk_id="provider", source_endpoint_id="restricted")
    selected = route_selection.DestinationSelection.collected("111")
    leg = calls.add_leg("C1", "callee", kind=phases.LegKind.SIP, role="callee", state="in_call", selection=selected)
    control, origin, permissions = session.control, session.routing_origin, session.routing_permissions
    try:
        with pytest.raises(RuntimeError, match="injected publication failure"):
            with session_types.SessionHandoff(calls, session):
                calls.add_leg("C1", "callee", kind=phases.LegKind.SIP, role="caller", state="in_call",
                              selection=route_selection.DestinationSelection.configured("222"))
                calls.transition("C1", owner="automation", state="in_call", origin="internal")
                raise RuntimeError("injected publication failure")
        assert session.legs[leg.leg_id] is leg
        assert leg.selection is selected and leg.role == "callee"
        assert session.control is control
        assert session.routing_origin == origin and session.routing_permissions == permissions
    finally:
        await calls.shutdown()
