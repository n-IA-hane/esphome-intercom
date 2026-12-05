"""Generated lifecycle sequences for the authoritative call registry."""

from __future__ import annotations

from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.support.module_loader import load_voip_stack_module as _load_registry_view
registry_snapshot = _load_registry_view("ha.diagnostics.registry_snapshot")


from tests.support.module_loader import load_voip_stack_module as _load_sip_adapter
sip_calls = _load_sip_adapter("drivers.sip.calls")


from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
from dataclasses import dataclass

from hypothesis import example, given, settings, strategies as st
import pytest

from tests.support.module_loader import load_voip_stack_module


pytestmark = pytest.mark.unit
pbx_runtime = load_voip_stack_module('pbx.runtime.registry')
observations = load_voip_stack_module('pbx.call.observations')


def _registry():
    return pbx_runtime.CallRegistry(allow_dark_sessions=True)


CALL_IDS = ("call-a", "call-b", "physical:esp")
STATES = ("ringing", "connecting", "in_call", "busy", "cancelled", "idle")


@dataclass(frozen=True, slots=True)
class Operation:
    action: str
    call_id: str
    value: str


operations = st.lists(
    st.builds(
        Operation,
        action=st.sampled_from(
            (
                "upsert",
                "transition",
                "add_leg",
                "remove_leg",
                "begin_termination",
                "finish",
                "late_participation",
            )
        ),
        call_id=st.sampled_from(CALL_IDS),
        value=st.sampled_from(STATES),
    ),
    min_size=1,
    max_size=60,
)


def _assert_indexes_are_consistent(registry) -> None:
    for leg_id, session_id in registry.leg_index.items():
        assert session_id in registry.sessions
        assert leg_id in registry.sessions[session_id].legs

    counts = registry_snapshot.snapshot(registry)["resource_counts"]
    assert counts["sessions"] == len(registry.sessions)
    assert counts["legs"] == sum(
        len(session.legs) for session in registry.sessions.values()
    )
    assert counts["sip_clients"] == len(sip_calls.sip_clients_snapshot(registry))
    assert counts["client_watchers"] == len(registry.client_watchers_snapshot())
    assert counts["relays"] == len(registry.relays_snapshot())
    assert counts["bridges"] == len(registry.bridge_links_snapshot())


@given(operations)
@example(sequence=[
    Operation("upsert", "call-a", "ringing"),
    Operation("late_participation", "call-a", "ringing"),
    Operation("late_participation", "call-a", "ringing"),
])
@settings(max_examples=150, deadline=None)
def test_generated_lifecycle_sequences_preserve_registry_invariants(
    sequence: list[Operation],
) -> None:
    registry = _registry()
    generations: dict[str, int] = {}

    for index, operation in enumerate(sequence):
        call_id = operation.call_id
        if operation.action == "upsert":
            previous = registry.get_session(call_id)
            if operation.value in observations.TERMINAL_STATES:
                before = registry_snapshot.snapshot(registry)
                with pytest.raises(ValueError, match="requires TerminationIntent"):
                    registry.upsert(call_id, state=operation.value, owner="router")
                assert registry.get_session(call_id) is previous
                assert registry_snapshot.snapshot(registry) == before
            else:
                session = registry.upsert(call_id, state=operation.value, owner="router")
                generations[call_id] = session.generation
        elif operation.action == "transition" and call_id in registry.sessions:
            session = registry.get_session(call_id)
            before = session.state, session.phase, session.control
            result = registry.transition(call_id, state=operation.value)
            if operation.value in observations.TERMINAL_STATES:
                assert result is None
                assert (session.state, session.phase, session.control) == before
        elif operation.action == "add_leg":
            session = registry.upsert(call_id, state="ringing", owner="router")
            generations[call_id] = session.generation
            registry.add_leg(
                call_id,
                f"{call_id}:leg:{index % 3}",
                kind=LegKind.SIP, role="callee",
                state=operation.value,
            )
        elif operation.action == "remove_leg":
            registry.remove_leg(call_id, f"{call_id}:leg:{index % 3}")
        elif operation.action == "begin_termination":
            registry.begin_termination(
                call_id, legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
            )
        elif operation.action == "finish":
            asyncio.run(
                registry.terminate_call_wait(call_id, intent=legacy_intent_for(registry.terminate_call_wait, "generated_terminal"))
            )
        elif operation.action == "late_participation" and call_id in generations:
            generation = generations[call_id]
            leg_id = f"{call_id}:late"
            session = registry.get_session(call_id, generation=generation)
            current = session.legs.get(leg_id) if session is not None and session.live else None
            client = object()
            if current is not None:
                original = current.dialog
                with pytest.raises(ValueError, match="cannot replace its SIP client"):
                    registry.observe_leg(call_id, leg_id, kind=LegKind.SIP, role="callee",
                        bind_signaling=SipClientBinding(client), state="connecting", generation=generation)
                assert session.legs[leg_id] is current and current.dialog is original
                client = original
            attached = registry.observe_leg(call_id, leg_id, kind=LegKind.SIP, role="callee",
                bind_signaling=SipClientBinding(client), state="connecting", generation=generation)
            if session is None or not session.live:
                assert attached is False
            else:
                assert attached and session.legs[leg_id].dialog is client

        _assert_indexes_are_consistent(registry)

        if call_id not in registry.sessions and call_id in generations:
            assert not registry.is_generation_current(
                call_id,
                generations[call_id],
            )

    asyncio.run(registry.shutdown())
    registry.clear_runtime()
    assert all(count == 0 for count in registry_snapshot.snapshot(registry)["resource_counts"].values())


@pytest.mark.mutation
@pytest.mark.fault
@pytest.mark.parametrize(
    "fault",
    (
        "duplicate_terminal",
        "late_transition",
        "late_participation",
        "reused_physical_id",
    ),
)
def test_terminal_faults_cannot_resurrect_or_duplicate_calls(fault: str) -> None:
    registry = _registry()
    session = registry.upsert("physical:esp", state="in_call", owner="bridge")
    generation = session.generation

    assert registry.begin_termination(
        "physical:esp", legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
    )
    asyncio.run(registry.terminate_call_wait("physical:esp", intent=legacy_intent_for(registry.terminate_call_wait, "remote_hangup")))

    if fault == "duplicate_terminal":
        assert not registry.begin_termination(
            "physical:esp", legacy_intent_from(pbx_runtime.TerminationIntent, "terminated")
        )
    elif fault == "late_transition":
        assert registry.transition("physical:esp", state="in_call") is None
    elif fault == "late_participation":
        assert registry.observe_leg("physical:esp", "late-leg", kind=LegKind.SIP, role="callee",
            bind_signaling=SipClientBinding(object()), state="connecting", generation=generation) is False
    else:
        replacement = registry.upsert(
            "physical:esp",
            state="ringing",
            owner="router",
        )
        assert replacement.generation > generation
        assert registry.is_generation_current(
            "physical:esp",
            replacement.generation,
        )

    _assert_indexes_are_consistent(registry)
