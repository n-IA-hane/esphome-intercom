"""Feature policies do not own a parallel SIP INVITE/final-response loop."""

import ast
from pathlib import Path

import pytest


@pytest.mark.parametrize("feature", [
    "automation_originate", "conference_ringing", "ring_group_fork", "forward_operation", "call_pickup",
])
def test_sip_attempt_execution_stays_in_shared_driver(feature):
    source = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack" / f"{feature}.py"
    tree = ast.parse(source.read_text())
    calls = [node.func for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assert not [node.attr for node in calls if isinstance(node, ast.Attribute)
                and node.attr in {"invite", "wait_for_final"}], source.name
    assert not [node.id for node in calls if isinstance(node, ast.Name)
                and node.id == "wait_for_ringing_result"], source.name
