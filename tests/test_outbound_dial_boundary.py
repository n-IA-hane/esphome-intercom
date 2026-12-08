"""Feature policies do not own a parallel SIP INVITE/final-response loop."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"


def test_sip_attempt_execution_stays_in_shared_driver():
    """Every production feature must enter the same outgoing attempt owner."""
    violations = []
    for source in sorted(ROOT.rglob("*.py")):
        relative = source.relative_to(ROOT)
        # Wire transaction ownership belongs to the protocol implementation;
        # application attempt ownership belongs to this one driver. No feature
        # whitelist: new files, media commit and lifecycle paths are included.
        if relative.as_posix() in {"drivers/sip/outbound_dial.py", "drivers/sip/sip_client_invite.py"}:
            continue
        tree = ast.parse(source.read_text())
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "invite"):
                violations.append(f"{relative}:{node.lineno}: {node.func.attr}")
            elif isinstance(node, ast.Attribute) and node.attr == "wait_for_final":
                violations.append(f"{relative}:{node.lineno}: {node.attr}")
            elif isinstance(node, ast.Name) and node.id == "wait_for_ringing_result":
                violations.append(f"{relative}:{node.lineno}: {node.id}")
    assert not violations, "Competing SIP attempt owners:\n" + "\n".join(violations)
