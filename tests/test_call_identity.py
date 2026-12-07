"""Public call identity survives absorption without becoming a control alias."""


from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.support.module_loader import load_voip_stack_module as _load_occurrence_view
from tests.terminal_test_inputs import legacy_intent_from
import pytest
from unittest.mock import patch
from tests.support.module_loader import load_voip_stack_module

call_occurrence = _load_occurrence_view("ha.presentation.call_occurrence")


runtime_module = load_voip_stack_module('pbx.runtime.registry')
session_module = load_voip_stack_module('pbx.call.session')
state_module = load_voip_stack_module('pbx.call.snapshots')

pytestmark = pytest.mark.unit


def test_public_call_id_is_immutable():
    session = session_module.CallSession("conversation", 1)
    token = session.token
    with pytest.raises(AttributeError):
        session.call_id = "replacement"
    assert session.call_id == "conversation"
    assert session.token == token


@pytest.mark.asyncio
async def test_absorption_invalidates_consultation_control_without_renaming_either_call():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    original = calls.upsert("original", state="in_call", owner="bridge")
    consultation = calls.upsert("consultation", state="in_call", owner="bridge")
    accepted = state_module.CallPrecondition.capture(consultation)
    original.absorb_consultation(consultation)
    assert original.call_id == "original"
    assert consultation.call_id == "consultation"
    assert original.absorbed_call_ids == ("consultation",)
    assert consultation.absorbed_into_call_id == "original"
    assert not accepted.matches(consultation)
    assert calls.control_session("consultation") is None
    assert calls.control_session("original") is original
    assert call_occurrence.event_fields(calls, "original", "in_call")["absorbed_call_ids"] == ["consultation"]
    assert call_occurrence.event_fields(calls, "consultation", "in_call")["absorbed_into_call_id"] == "original"
    await calls.shutdown()


@pytest.mark.asyncio
async def test_retiring_consultation_preserves_surviving_wire_index_and_its_own_terminal_event():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    original = calls.upsert("original", state="in_call", owner="bridge")
    consultation = calls.upsert("consultation", state="in_call", owner="bridge",
                                source_endpoint_id="transferor", dest_endpoint_id="target")
    leg = calls.add_leg("consultation", "consultation", kind=LegKind.SIP, role="callee", state="in_call")
    with session_module.SessionHandoff(calls, original, consultation):
        calls.remove_leg("consultation", leg.leg_id)
        original.add_leg(leg)
        calls.add_leg("original", leg.leg_id, kind=LegKind.SIP, role="callee", state="in_call")
        original.absorb_consultation(consultation)
    assert calls.resolve_session_id("consultation") == "original"
    await calls.request_termination("consultation", legacy_intent_from(session_module.TerminationIntent, "forwarded"))
    assert calls.get_session("consultation") is None
    assert calls.resolve_session_id(leg.leg_id) == "original"
    assert original.legs[leg.leg_id] is leg and not leg.closed
    assert calls.control_session("consultation") is None
    assert calls.is_terminated_for_endpoint("consultation", "transferor")
    assert not calls.is_terminated_for_endpoint("consultation", "unrelated")
    fields = call_occurrence.event_fields(calls, "consultation", "idle")
    assert fields["absorbed_into_call_id"] == "original"
    assert fields["generation"] == consultation.generation
    assert fields["owner"] == "terminal"
    assert original.live
    await calls.shutdown()


@pytest.mark.asyncio
async def test_failed_handoff_restores_correlation_and_retired_signaling_fences():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    original = calls.upsert("original", state="in_call", owner="bridge")
    consultation = calls.upsert("consultation", state="in_call", owner="bridge")
    with pytest.raises(RuntimeError, match="publication failed"):
        with session_module.SessionHandoff(calls, original, consultation):
            original.absorb_consultation(consultation)
            original.retired_signaling_ids = frozenset({"old-referrer-wire-id"})
            raise RuntimeError("publication failed")
    assert original.absorbed_call_ids == ()
    assert consultation.absorbed_into_call_id == ""
    assert original.retired_signaling_ids == frozenset()
    assert calls.control_session("consultation") is consultation
    await calls.shutdown()


@pytest.mark.asyncio
async def test_absorption_rejects_reuse_and_carries_transitive_correlations():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    first, second, third = [calls.upsert(name, state="in_call", owner="bridge")
                            for name in ("first", "second", "third")]
    second.absorb_consultation(third)
    first.absorb_consultation(second)
    assert first.absorbed_call_ids == ("second", "third")
    with pytest.raises(ValueError):
        first.absorb_consultation(third)
    with pytest.raises(ValueError):
        first.absorb_consultation(first)
    await calls.shutdown()


@pytest.mark.asyncio
async def test_snapshot_failure_restores_both_sessions_without_publishing_a_partial_handoff():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    original, consultation = [calls.upsert(name, state="in_call", owner="bridge")
                              for name in ("original", "consultation")]
    before = [(session.committed_state, session.event_context.sequence, session.revision)
              for session in (original, consultation)]
    published = []
    calls.subscribe_state(published.append)
    snapshot = calls._state_snapshot

    def fail_second_session(session):
        if session is consultation and session.absorbed_into_call_id:
            raise RuntimeError("snapshot publication failed")
        return snapshot(session)

    with patch.object(calls, "_state_snapshot", side_effect=fail_second_session):
        with pytest.raises(RuntimeError, match="snapshot publication failed"):
            with session_module.SessionHandoff(calls, original, consultation):
                original.absorb_consultation(consultation)
                original.retired_signaling_ids = frozenset({"retired-wire"})
    assert not published
    assert not original.absorbed_call_ids and not consultation.absorbed_into_call_id
    assert not original.retired_signaling_ids
    assert [(session.committed_state, session.event_context.sequence, session.revision)
            for session in (original, consultation)] == before
    assert calls.control_session("consultation") is consultation
    await calls.shutdown()


@pytest.mark.asyncio
async def test_removing_an_old_endpoint_leg_cannot_erase_another_conversations_index():
    calls = runtime_module.CallRegistry(allow_dark_sessions=True)
    original, consultation = [calls.upsert(name, state="in_call", owner='browser_phone')
                              for name in ("original", "consultation")]
    first = calls.add_leg(original.call_id, "browser:operator", kind=LegKind.BROWSER, role='browser_phone',
                          state="held", endpoint_id="operator")
    second = calls.add_leg(consultation.call_id, "browser:operator", kind=LegKind.BROWSER, role='browser_phone',
                           state="in_call", endpoint_id="operator")
    assert calls.remove_leg(original.call_id, first.leg_id) is first
    assert calls.leg_index[second.leg_id] == consultation.call_id
    assert consultation.legs[second.leg_id] is second
    await first.close("forwarded")
    await calls.shutdown()
