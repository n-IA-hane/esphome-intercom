"""Seed real boundary violations in new files and alternate spellings."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("voip_architecture_audit", ROOT / "scripts/audit_architecture.py")
audit = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = audit
SPEC.loader.exec_module(audit)


@pytest.fixture
def source(tmp_path):
    policy = json.loads((ROOT / "docs/refactor/architecture-policy.json").read_text())
    policy["modules"] = {"__init__.py": {"layer": "ha", "component": "ha.composition", "target": "__init__.py"}}
    policy["owners"] = {name: {} for name in policy["owners"]}
    product = tmp_path / audit.PRODUCT
    product.mkdir(parents=True)
    (product / "__init__.py").write_text("")
    def write(path, text):
        target = product / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return tmp_path, policy, write


def findings(result, rule):
    return [item for item in result["findings"] if item["rule"] == rule]


@pytest.mark.architecture
@pytest.mark.timeout(120)
def test_product_component_dependencies_are_acyclic(product_architecture):
    """Include imports inside functions, type annotations and re-exported members."""
    assert not product_architecture["graphs"]["normalized_all"]["component_cycles"]


def test_checkpoint_counts_match_source_lines_and_split_driver_paths(source):
    root, policy, write = source
    write("legacy.py", "def read(metadata):\n    return metadata.get('a'), metadata.get('b')\n")
    write("drivers/sip/leg.py", "def ended(leg):\n    return leg.dialog is not None\n")
    write("pbx/leg.py", "def ended(leg):\n    return leg.dialog is None\n")
    checkpoint = audit.scan(root, policy)["checkpoint"]
    assert checkpoint["flat_paths"] == ["__init__.py", "legacy.py"]
    assert checkpoint["flat_python_files"] == 2
    assert checkpoint["flat_non_entry_points"] == ["legacy.py"]
    assert checkpoint["matching_source_lines"]["dialog_absence_or_presence"] == {
        "all": 2, "outside_drivers": 1
    }
    assert checkpoint["matching_source_lines"]["metadata_get"] == {"all": 1, "outside_drivers": 1}


def test_new_nested_application_cannot_import_driver_inside_a_function(source):
    root, policy, write = source
    write("drivers/sip/transport.py", "class Channel: pass\n")
    write("apps/queue/new/deep.py", "def open_offer():\n    from custom_components.voip_stack.drivers.sip.transport import Channel as Port\n    return Port()\n")
    result = audit.scan(root, policy)
    error = findings(result, "dependency")
    assert any(item["file"] == "apps/queue/new/deep.py" and item["symbol"] == "open_offer" for item in error)
    assert any(edge["local"] and edge["target"].endswith(".Channel") for edge in result["imports"])


def test_response_constructor_alias_and_reexport_retain_protocol_owner(source):
    root, policy, write = source
    write("drivers/sip/wire.py", "class SipInviteResult: pass\n")
    write("pbx/bridge/contracts.py", "from ...drivers.sip.wire import SipInviteResult as Accepted\n")
    write("apps/parking/policy.py", "from ...pbx.bridge.contracts import Accepted as Result\nanswer = Result\ndef start():\n    return answer()\n")
    result = audit.scan(root, policy)
    assert any(item["file"] == "apps/parking/policy.py" and item["symbol"] == "start"
               for item in findings(result, "wire_result_in_policy"))
    assert any(item["file"] == "apps/parking/policy.py" and "drivers.sip.wire" in item["detail"]
               for item in findings(result, "dependency"))


def test_type_checking_and_dynamic_import_aliases_are_reported_separately(source):
    root, policy, write = source
    write("drivers/sip/wire.py", "class Channel: pass\n")
    write("pbx/call/new.py", "from typing import TYPE_CHECKING as Check\nfrom importlib import import_module as load\nif Check:\n    from ...drivers.sip.wire import Channel\ndef dynamic():\n    return load('custom_components.voip_stack.drivers.sip.wire')\ndef opaque(name):\n    return load(name)\n")
    result = audit.scan(root, policy)
    assert any(edge["type_checking"] and edge["target"].endswith(".Channel") for edge in result["imports"])
    assert any(edge["dynamic"] and edge["local"] for edge in result["imports"])
    assert findings(result, "dynamic_import_unknown")
    assert any(item["type_checking"] for item in findings(result, "dependency"))


@pytest.mark.parametrize("expression", ["getattr(port, 'frame_' + 'transport')", "port.dialog", "port.browser_participant('account')"])
def test_transport_policy_gate_detects_attributes_without_variable_name_allowlists(source, expression):
    root, policy, write = source
    write("apps/parking/new.py", f"def select(port):\n    return {expression}\n")
    result = audit.scan(root, policy)
    assert findings(result, "transport_in_policy")


def test_mutation_alias_and_computed_metadata_key_do_not_escape_gate(source):
    root, policy, write = source
    write("pbx/call/new.py", "def corrupt(registry):\n    value = registry.get_session('C1')\n    another = value\n    setattr(another, 'pha' + 'se', 'busy')\n    attributes = another.metadata\n    key = 'source_' + 'endpoint_id'\n    return attributes.get(key)\n")
    result = audit.scan(root, policy)
    assert findings(result, "call_mutation")
    assert findings(result, "metadata_authority")
    assert result["summary"]["errors"] > 0


@pytest.mark.parametrize("class_name", ["EndpointCallSession", "CallSession"])
def test_call_type_rename_does_not_hide_mutations_in_a_new_feature(source, class_name):
    root, policy, write = source
    write("pbx/call/model.py", f"class {class_name}: pass\n")
    write("apps/queue/new.py",
          f"from ...pbx.call.model import {class_name} as Conversation\n"
          "def mutate(participant: Conversation):\n"
          "    renamed = participant\n"
          "    renamed.phase = 'busy'\n")
    result = audit.scan(root, policy)
    assert any(item["file"] == "apps/queue/new.py" and item["symbol"] == "mutate"
               for item in findings(result, "call_mutation"))


def test_package_member_resolution_has_a_separate_graph_and_denominator(source):
    root, policy, write = source
    write("pbx/call/__init__.py", "from . import first\n")
    write("pbx/call/first.py", "from . import second\n")
    write("pbx/call/second.py", "from . import first\n")
    result = audit.scan(root, policy)
    literal, normalized = result["graphs"]["literal_all"], result["graphs"]["normalized_all"]
    assert literal["files"] == normalized["files"] == 4
    assert literal["largest_scc"] == 1
    assert normalized["largest_scc"] == 2
    assert normalized["unique_edges"] > literal["unique_edges"]


def test_exact_owner_exception_does_not_authorize_another_function_in_same_file(source):
    root, policy, write = source
    path = "pbx/call/model.py"
    policy["owners"]["call_mutation"][path] = ["commit"]
    write(path, "def commit(registry):\n    target = registry.get_session('C1')\n    target.phase = 1\ndef sneak(registry):\n    renamed = registry.get_session('C1')\n    renamed.phase = 2\n")
    result = audit.scan(root, policy)
    mutations = findings(result, "call_mutation")
    assert {item["symbol"] for item in mutations} == {"sneak"}


def test_core_file_with_new_name_cannot_import_home_assistant(source):
    root, policy, write = source
    write("core/unexpected.py", "def compose():\n    import homeassistant.core as framework\n    return framework.Context()\n")
    result = audit.scan(root, policy)
    assert any(item["file"] == "core/unexpected.py" and "Home Assistant" in item["detail"]
               for item in findings(result, "dependency"))


def test_retaining_old_and_relocated_module_does_not_count_as_elimination(source):
    root, policy, write = source
    policy["modules"]["old.py"] = {"layer": "pbx", "component": "pbx.call", "target": "pbx/call/current.py"}
    write("old.py", "def decision(): return 1\n")
    write("pbx/call/current.py", "def decision(): return 1\n")
    result = audit.scan(root, policy)
    assert findings(result, "duplicate_migration")


def test_declared_mixed_file_is_still_checked_not_exempted(source):
    root, policy, write = source
    policy["modules"]["mixed.py"] = {"layer": "pbx", "component": "pbx.call", "target": "pbx/call/mixed.py", "review": "split required"}
    write("mixed.py", "import homeassistant.core\n")
    assert findings(audit.scan(root, policy), "dependency")


def test_longest_module_owner_respects_dotted_names_and_exports():
    from types import SimpleNamespace

    modules = {
        "pbx": SimpleNamespace(exports={"relay": "drivers.media"}),
        "pbx.calls": SimpleNamespace(exports={"start": "apps.dial.start"}),
        "pbx.calls.live": SimpleNamespace(exports={}),
        "apps.dial": SimpleNamespace(exports={}),
    }
    walker = audit.Walker(modules["pbx"], modules, {})
    assert walker.canonical("pbx.calls.start.now") == "apps.dial.start.now"
    assert walker.target_module("pbx.calls.live") == "pbx.calls.live"
    assert walker.target_module("pbx.calls.live.run") == "pbx.calls.live"
    assert walker.target_module("pbx.calls.liveview") == "pbx.calls"
    assert walker.target_module("other.module") == "other.module"
