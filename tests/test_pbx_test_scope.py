"""PBX selection cannot lose custom_components/voip_stack path loaders."""

import importlib.util
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location(
    "pbx_test_scope", Path(__file__).resolve().parents[1] / "scripts" / "pbx_test_scope.py"
)
scope = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scope)


@pytest.mark.parametrize("reference", [
    'from custom_components.voip_stack.pbx.call.session import CallSession',
    'source = "custom_components/voip_stack/pbx/call/session.py"',
    'source = ROOT / "custom_components" / "voip_stack" / "ha/web/websocket_owner.py"',
    'load_voip_stack_module("pbx.call.session")',
])
def test_product_reference_selects_contract_and_helper_dependants(tmp_path, reference):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "support.py").write_text(reference + "\n")
    (tests / "test_contract.py").write_text("from tests import support\n")
    (tests / "test_dependant.py").write_text("from .test_contract import fixture\n")
    (tests / "test_unrelated.py").write_text("value = 1\n")
    assert scope.select(tmp_path) == ["tests/test_contract.py", "tests/test_dependant.py"]


def test_compiler_exclusion_keeps_product_contracts_and_excludes_build_dependants(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_contract.py").write_text(
        'source = ROOT / "custom_components" / "voip_stack" / "pbx/bridge/media_leg.py"\n'
    )
    (tests / "build_helper.py").write_text(
        'from tests.test_contract import fixture\ncommand = ["g++", "runtime.cpp"]\n'
    )
    (tests / "test_firmware.py").write_text("from tests.build_helper import compile\n")
    assert scope.select(tmp_path) == ["tests/test_contract.py"]
