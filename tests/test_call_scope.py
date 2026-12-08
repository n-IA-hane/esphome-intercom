"""Behavioral tests for logical PBX call scope."""

from __future__ import annotations

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.queries import has_ringing_destination

import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace
import types
import unittest


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"


def _load_call_scope():
    full_name = f"{PKG_NAME}.pbx.call.call_scope"
    temporary_names = (
        "homeassistant",
        "homeassistant.core",
        "custom_components",
        PKG_NAME,
        f"{PKG_NAME}.ha.runtime.entry",
        f"{PKG_NAME}.pbx.account.phone_endpoint",
        full_name,
    )
    missing = object()
    previous = {name: sys.modules.get(name, missing) for name in temporary_names}
    try:
        if "homeassistant" not in sys.modules:
            package = types.ModuleType("homeassistant")
            package.__path__ = []
            sys.modules["homeassistant"] = package
        if "homeassistant.core" not in sys.modules:
            core = types.ModuleType("homeassistant.core")
            core.HomeAssistant = type("HomeAssistant", (), {})
            sys.modules["homeassistant.core"] = core
        if "custom_components" not in sys.modules:
            root_package = types.ModuleType("custom_components")
            root_package.__path__ = [str(ROOT / "custom_components")]
            sys.modules["custom_components"] = root_package
        if PKG_NAME not in sys.modules:
            package = types.ModuleType(PKG_NAME)
            package.__path__ = [str(PKG_DIR)]
            sys.modules[PKG_NAME] = package

        lifecycle = types.ModuleType(f"{PKG_NAME}.ha.runtime.entry")
        lifecycle.call_runtime_artifacts = lambda hass: hass.registry
        sys.modules[lifecycle.__name__] = lifecycle
        phone_endpoint = types.ModuleType(f"{PKG_NAME}.pbx.account.phone_endpoint")
        phone_endpoint.DEFAULT_ENDPOINT_ID = "default"
        sys.modules[phone_endpoint.__name__] = phone_endpoint

        spec = importlib.util.spec_from_file_location(
            full_name,
            PKG_DIR / "pbx/call/call_scope.py",
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"cannot load {full_name}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        for name, original in previous.items():
            if original is missing:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


call_scope = _load_call_scope()

class CallScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        from .voip_phase1_support import _load_intercom_module
        self.registry = _load_intercom_module('pbx.runtime.registry').CallRegistry(allow_dark_sessions=True)
        self.endpoints = _load_intercom_module("pbx.account.endpoint_registry").EndpointRegistry()
        self.phone_type = _load_intercom_module("pbx.account.phone_endpoint").PhoneEndpoint
        self.registry.bind_endpoint_registry(self.endpoints)

    def add(self, call_id: str, *, claimed=(), kind="browser", state="ringing",
            claim_role="destination", **metadata) -> None:
        self.registry.upsert(call_id, state=state, owner="router", **metadata)
        for endpoint_id in claimed:
            if self.endpoints.get(endpoint_id) is None:
                self.endpoints.register(self.phone_type(endpoint_id=endpoint_id, name=endpoint_id, kind=kind))
            self.registry.claim_endpoint(call_id, endpoint_id, role=claim_role)
            self.registry.observe_leg(call_id, f"browser:{endpoint_id}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                endpoint_id=endpoint_id, state=state)

    def test_unscoped_call_does_not_invent_a_master_endpoint(self) -> None:
        self.add("legacy")
        self.assertEqual(
            call_scope.call_endpoint_ids(self.registry, "legacy"),
            frozenset(),
        )

    def test_local_call_is_controllable_by_both_endpoints(self) -> None:
        self.add(
            "local",
            claimed=("casa", "test"),
            endpoint_id="casa",
            source_endpoint_id="casa",
            dest_endpoint_id="test",
        )
        self.assertEqual(
            call_scope.call_endpoint_ids(self.registry, "local"),
            frozenset({"casa", "test"}),
        )
        self.assertTrue(
            call_scope.call_belongs_to_endpoint(self.registry, "local", "test")
        )

    def test_ring_group_exposes_every_ringing_endpoint(self) -> None:
        self.add(
            "group",
            claimed=("casa", "test"),
            endpoint_id="casa",
            ring_endpoint_ids=("casa", "test", ""),
        )
        self.assertEqual(
            call_scope.call_endpoint_ids(self.registry, "group"),
            frozenset({"casa", "test"}),
        )

    def test_leg_alias_resolves_to_authoritative_session(self) -> None:
        self.add("session", claimed=("test",), endpoint_id="test")
        self.registry.leg_index["leg"] = "session"
        self.assertEqual(call_scope.call_endpoint_id(self.registry, "leg"), "test")

    def test_single_pending_route_is_scoped_and_must_be_unambiguous(self) -> None:
        self.add("casa-call", claimed=("casa",), kind="sip_account", state="in_call",
            claim_role="source", endpoint_id="casa")
        self.add("test-call", claimed=("test",), endpoint_id="test")
        PendingRoute().publish(self.registry, "casa-call")
        PendingRoute().publish(self.registry, "test-call")
        _retained_hass = SimpleNamespace(registry=self.registry)

        self.assertEqual(
            call_scope.single_pending_route_call_id(self.registry, "casa"),
            "casa-call",
        )
        self.add("casa-call-2", claimed=("casa",), kind="sip_account",
            claim_role="source", endpoint_id="casa")
        PendingRoute().publish(self.registry, "casa-call-2")
        self.assertEqual(call_scope.single_pending_route_call_id(self.registry, "casa"), "")

    def test_metadata_does_not_grant_control_without_a_claim(self) -> None:
        self.add("history", endpoint_id="casa", source_endpoint_id="casa",
            dest_endpoint_id="test", ring_endpoint_ids=("casa", "test"))
        self.assertFalse(call_scope.call_endpoint_ids(self.registry, "history"))

    def test_released_claim_cannot_be_restored_by_a_still_owned_old_leg(self) -> None:
        self.add("history", claimed=("casa",), endpoint_id="casa")
        self.registry.release_endpoint_claim("history", "casa")
        self.assertIn("browser:casa", self.registry.get_session("history").legs)
        self.assertFalse(call_scope.call_belongs_to_endpoint(self.registry, "history", "casa"))

    def test_absorbed_consultation_has_no_answer_window_while_it_drains(self) -> None:
        self.add("C2", state="in_call", claimed=("desk",), kind="sip_account")
        consultation = self.registry.get_session("C2")
        self.registry.observe_leg("C2", "pending-peer", kind=LegKind.SIP, role="callee",
                                  endpoint_id="pending", state="ringing")
        self.assertTrue(has_ringing_destination(consultation, "pending"))
        retained = self.registry.upsert("C1", state="in_call", owner="bridge")
        retained.absorb_consultation(consultation)
        self.assertTrue(consultation.live)
        with self.assertRaisesRegex(RuntimeError, "control changed"):
            consultation.control.require_current()
        self.assertFalse(has_ringing_destination(consultation, "pending"))
        self.assertFalse(has_ringing_destination(consultation))


if __name__ == "__main__":
    unittest.main()
