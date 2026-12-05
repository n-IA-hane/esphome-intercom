"""Tests for the optional local Assist pipeline route."""

import importlib.util
from pathlib import Path
import sys
import types


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _load(name: str):
    if "custom_components" not in sys.modules:
        root = types.ModuleType("custom_components")
        root.__path__ = [str(ROOT / "custom_components")]
        sys.modules["custom_components"] = root
    if PKG_NAME not in sys.modules:
        package = types.ModuleType(PKG_NAME)
        package.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = package
    full_name = f"{PKG_NAME}.{name}"
    # Share production value/exception identities with the protocol fixtures.
    # Reloading roster after the SIP fixtures import it leaves PhoneDirectory
    # raising a different RosterError class under the same module name.
    if full_name in sys.modules:
        return sys.modules[full_name]
    spec = importlib.util.spec_from_file_location(full_name, PKG_DIR.joinpath(*name.split(".")).with_suffix(".py"))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    spec.loader.exec_module(module)
    return module


const = _load("ha.configuration.const")
validation = _load("ha.configuration.config_validation")
roster = _load("pbx.plan.roster")
router = _load("pbx.plan.router")


def test_virtual_assist_route_resolves_by_extension_and_name() -> None:
    entry = roster.RosterEntry(
        id="Assist",
        name="Voice Assistant",
        extension="7319",
        ha_bridge=True,
        metadata={"virtual_endpoint": "assist_pipeline"},
    )

    for target in ("7319", "Assist", "Voice Assistant"):
        decision = router.resolve_ha_router(target, [entry])
        assert decision.action is router.RouteAction.ASSIST
        assert not decision.sip_uri


def test_assist_extension_collision_checks_persisted_routes() -> None:
    existing = {
        "sip_accounts": [{"username": "200", "extension": "2200"}],
        "phonebook_contacts": [{"id": "desk", "extension": "3300"}],
    }

    assert validation.extension_conflicts("200", existing)
    assert validation.extension_conflicts("2200", existing)
    assert validation.extension_conflicts("3300", existing)
    assert not validation.extension_conflicts("7319", existing)
