"""Keep allocation ownership below host composition and mutable Call state."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from scripts import audit_architecture as audit


ROOT = Path(__file__).resolve().parents[1]
PREFIX = "custom_components.voip_stack."
OWNER = PREFIX + "core.media.ports"


def forbidden_allocator_dependencies(result):
    """Inspect the unchanged full graph, including local and dynamic imports."""
    violations = []
    for edge in result["imports"]:
        if edge["source"] != OWNER:
            continue
        target = edge["target"]
        if target == "homeassistant" or target.startswith("homeassistant."):
            violations.append(edge)
        elif target.startswith(PREFIX) and target != PREFIX + "core.media.sockets":
            violations.append(edge)
    violations.extend(
        item
        for item in result["findings"]
        if item["file"] == "core/media/ports.py"
        and item["rule"] == "dynamic_import_unknown"
    )
    return violations


@pytest.mark.architecture
@pytest.mark.timeout(120)
def test_allocator_has_one_definition_and_no_host_or_call_dependency():
    policy = json.loads((ROOT / "docs/refactor/architecture-policy.json").read_text())
    assert not forbidden_allocator_dependencies(audit.scan(ROOT, policy))
    definitions = {
        name: [] for name in ("RtpPortPool", "RtpPortLease", "RtpPortReservation")
    }
    for path in (ROOT / audit.PRODUCT).rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name in definitions:
                definitions[node.name].append(
                    str(path.relative_to(ROOT / audit.PRODUCT))
                )
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                assert node.name not in {
                    "allocate_sip_rtp_port_pair",
                    "release_sip_rtp_port_pair",
                }, str(path)
    assert definitions == {name: ["core/media/ports.py"] for name in definitions}


@pytest.mark.architecture
@pytest.mark.parametrize(
    "source",
    [
        "from homeassistant.core import HomeAssistant\n",
        "from ...ha.runtime import entry as current\n",
        "def close():\n    from ...pbx.runtime.registry import CallRegistry\n",
        "from typing import TYPE_CHECKING as Check\nif Check:\n    from ...ha.runtime.entry import VoipStackRuntime\n",
        "from importlib import import_module as load\ndef close():\n    return load('custom_components.voip_stack.ha.runtime.entry')\n",
        "from importlib import import_module as load\ndef close(name):\n    return load(name)\n",
    ],
    ids=("host", "relative_alias", "local", "type_checking", "dynamic", "unresolved"),
)
def test_allocator_reverse_dependency_cannot_hide_from_the_full_query(tmp_path, source):
    policy = json.loads((ROOT / "docs/refactor/architecture-policy.json").read_text())
    product = tmp_path / audit.PRODUCT
    (product / "core/media").mkdir(parents=True)
    (product / "pbx/runtime").mkdir(parents=True)
    (product / "ha/runtime").mkdir(parents=True)
    (product / "__init__.py").write_text("")
    (product / "core/media/ports.py").write_text(source)
    (product / "ha/runtime/entry.py").write_text("class VoipStackRuntime: pass\n")
    (product / "pbx/runtime/registry.py").write_text("class CallRegistry: pass\n")
    assert forbidden_allocator_dependencies(audit.scan(tmp_path, policy))
