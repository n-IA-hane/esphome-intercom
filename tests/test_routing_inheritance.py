"""Origin and authorization survive the retirement of a related source call."""

from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

import pytest


PACKAGE = "voip_stack_routing_inheritance_test"
package = ModuleType(PACKAGE)
package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack")]
sys.modules[PACKAGE] = package
phases = importlib.import_module(f"{PACKAGE}.pbx.call.phases")
runtime_module = importlib.import_module(f"{PACKAGE}.pbx.runtime.registry")
policy = importlib.import_module(f"{PACKAGE}.pbx.plan.trunk_policy")
trunk_access = importlib.import_module(f"{PACKAGE}.ha.sip.trunk_access")
session_module = importlib.import_module(f"{PACKAGE}.pbx.call.session")


@pytest.mark.asyncio
@pytest.mark.parametrize("registration_only", [False, True])
async def test_child_keeps_source_permissions_after_parent_has_ended(registration_only):
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    parent = calls.upsert("parent", state="in_call", owner="bridge",
        source_endpoint_id="restricted", ingress="trunk", origin="trunk",
        inbound_trunk_id="incoming",
        **({"registration_only_caller": "legacy"} if registration_only else {}))
    child = calls.upsert("child", state="in_call", owner="bridge", source_call_id="parent",
        dest_endpoint_id="conference-member")
    config = {} if registration_only else {policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["restricted"]}
    runtime = SimpleNamespace(transport_config=config, sip=calls)
    expected = "legacy" if registration_only else "restricted"
    assert trunk_access.call_external_call_denied(runtime, child.call_id) == expected
    await calls.terminate_call_wait(parent.call_id, intent=legacy_intent_for(calls.terminate_call_wait, "remote_hangup"))
    assert calls.get_session(parent.call_id) is None and child.live
    assert trunk_access.call_external_call_denied(runtime, child.call_id) == expected
    assert child.metadata["origin"] == "trunk"
    assert child.metadata["inbound_trunk_id"] == "incoming"
    if not registration_only:
        config[policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS] = []
        assert not trunk_access.call_external_call_denied(runtime, child.call_id)
    await calls.shutdown()


@pytest.mark.asyncio
async def test_live_parent_policy_changes_remain_effective_after_retirement():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    parent = calls.upsert("parent", state="in_call", owner="bridge", ingress="extension")
    child = calls.upsert("child", state="in_call", owner="bridge", source_call_id="parent")
    runtime = SimpleNamespace(transport_config={policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["restricted"]}, sip=calls)
    assert not trunk_access.call_external_call_denied(runtime, child.call_id)
    parent.set_routing(permissions=session_module.CallPermissions(("restricted",)))
    assert trunk_access.call_external_call_denied(runtime, child.call_id) == "restricted"
    await calls.terminate_call_wait(parent.call_id, intent=legacy_intent_for(calls.terminate_call_wait, "remote_hangup"))
    assert trunk_access.call_external_call_denied(runtime, child.call_id) == "restricted"
    runtime.transport_config[policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS] = []
    assert not trunk_access.call_external_call_denied(runtime, child.call_id)
    await calls.shutdown()


@pytest.mark.asyncio
async def test_wire_leg_keeps_the_canonical_calls_current_outbound_restriction():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    original = calls.upsert("C1", state="in_call", owner="bridge", source_endpoint_id="restricted")
    wire = calls.add_leg(original.call_id, "surviving-wire", kind=phases.LegKind.SIP, role="callee", state="in_call")
    runtime = SimpleNamespace(transport_config={policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["restricted"]}, sip=calls)
    try:
        assert calls.get_session(wire.leg_id) is None
        assert calls.control_session(wire.leg_id) is original
        assert trunk_access.call_external_call_denied(runtime, wire.leg_id) == "restricted"
        runtime.transport_config[policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS] = []
        assert trunk_access.call_external_call_denied(runtime, wire.leg_id) == ""
        assert calls.control_session(wire.leg_id) is original and original.live
    finally:
        await calls.shutdown()


@pytest.mark.asyncio
async def test_parent_wire_alias_is_rechecked_and_canonical_cycles_terminate():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    parent = calls.upsert("parent", state="in_call", owner="bridge")
    parent_wire = calls.add_leg(parent.call_id, "parent-wire", kind=phases.LegKind.SIP, role="caller", state="in_call")
    child = calls.upsert("child", state="in_call", owner="bridge", source_call_id=parent_wire.leg_id)
    child_wire = calls.add_leg(child.call_id, "child-wire", kind=phases.LegKind.SIP, role="callee", state="in_call")
    # The source acquires its restriction after the child has inherited the
    # original facts; policy must still inspect the live source through its wire.
    parent.set_routing(permissions=session_module.CallPermissions(("restricted",)))
    parent.relate_calls(source_call_id=child_wire.leg_id)
    runtime = SimpleNamespace(transport_config={policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["restricted"]}, sip=calls)
    try:
        assert not policy.external_call_denied(runtime.transport_config, session=child)
        assert trunk_access.call_external_call_denied(runtime, child.call_id) == "restricted"
        assert trunk_access.call_external_call_denied(runtime, child_wire.leg_id) == "restricted"
        runtime.transport_config[policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS] = []
        with patch.object(calls, "get_session", wraps=calls.get_session) as lookup:
            assert trunk_access.call_external_call_denied(runtime, child_wire.leg_id) == ""
        assert [call.args[0] for call in lookup.call_args_list] == [child.call_id, parent.call_id]
    finally:
        await calls.shutdown()


@pytest.mark.asyncio
async def test_policy_resolution_does_not_reenable_control_of_absorbed_consultation():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    original = calls.upsert("C1", state="in_call", owner="bridge", source_endpoint_id="restricted")
    consultation = calls.upsert("C2", state="in_call", owner="bridge")
    surviving = calls.add_leg(consultation.call_id, consultation.call_id, kind=phases.LegKind.SIP, role="callee", state="in_call")
    with session_module.SessionHandoff(calls, original, consultation):
        calls.remove_leg(consultation.call_id, surviving.leg_id)
        original.add_leg(surviving)
        calls.add_leg(original.call_id, surviving.leg_id, kind=phases.LegKind.SIP, role="callee", state="in_call")
        original.absorb_consultation(consultation)
    runtime = SimpleNamespace(transport_config={policy.EXTERNAL_CALL_BLOCKED_ENDPOINTS: ["restricted"]}, sip=calls)
    try:
        assert calls.resolve_session_id(consultation.call_id) == original.call_id
        assert calls.control_session(consultation.call_id) is None
        assert trunk_access.call_external_call_denied(runtime, consultation.call_id) == "restricted"
        await calls.request_termination(consultation.call_id, legacy_intent_from(session_module.TerminationIntent, "forwarded"))
        assert calls.get_session(consultation.call_id) is None
        assert calls.control_session(consultation.call_id) is None
        assert trunk_access.call_external_call_denied(runtime, consultation.call_id) == "restricted"
        assert calls.control_session(original.call_id) is original and original.live
    finally:
        await calls.shutdown()
