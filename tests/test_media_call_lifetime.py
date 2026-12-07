"""Media admission and lifetime follow the actual PBX participant, not its view."""

from __future__ import annotations

import asyncio

import importlib
import importlib.util
from custom_components.voip_stack.drivers.sip.calls import SipClientBinding
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "voip_stack"
MODULE = ROOT / "custom_components" / "voip_stack" / "ha/web/media_call_lifetime.py"


class _Bus:
    def __init__(self):
        self.listener = None

    def async_listen(self, _event_type, listener):
        self.listener = listener
        return lambda: None

    def fire(self, **payload):
        if self.listener is not None:
            self.listener(SimpleNamespace(data=payload))


@pytest.fixture
def media_call_lifetime(monkeypatch):
    package_name = "voip_stack_media_call_lifetime_test"
    package = ModuleType(package_name)
    package.__path__ = [str(COMPONENT)]
    monkeypatch.setitem(sys.modules, package_name, package)
    homeassistant = ModuleType("homeassistant")
    homeassistant.__path__ = []
    core = ModuleType("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})
    core.callback = lambda function: function
    monkeypatch.setitem(sys.modules, "homeassistant", homeassistant)
    monkeypatch.setitem(sys.modules, "homeassistant.core", core)
    dependencies = {
        "ha.runtime.entry": {"call_projection": lambda hass: hass.registry,
            "call_runtime_artifacts": lambda hass: hass.registry},
        "ha.presentation.browser_phone_data": {"_browser_phone_store": lambda hass, endpoint_id: hass.stores[endpoint_id]},
    }
    for name, values in dependencies.items():
        dependency = ModuleType(f"{package_name}.{name}")
        dependency.__dict__.update(values)
        monkeypatch.setitem(sys.modules, dependency.__name__, dependency)
    spec = importlib.util.spec_from_file_location(f"{package_name}.ha.web.media_call_lifetime", MODULE)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    module.registry_type = importlib.import_module(f"{package_name}.pbx.runtime.registry").CallRegistry
    module.endpoints_type = importlib.import_module(f"{package_name}.pbx.account.endpoint_registry").EndpointRegistry
    module.phone_type = importlib.import_module(f"{package_name}.pbx.account.phone_endpoint").PhoneEndpoint
    module.session_module = importlib.import_module(f"{package_name}.pbx.call.session")
    module.reason_type = importlib.import_module(f"{package_name}.pbx.call.causes").TerminalReason
    return module


def _hass(module, *, state="in_call", call_id="call-1"):
    registry = module.registry_type(allow_dark_sessions=True)
    endpoints = module.endpoints_type()
    endpoints.register(module.phone_type(endpoint_id="default", name="Browser", kind="browser"))
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert(call_id, state=state, owner='browser_phone', endpoint_id="default",
        source_endpoint_id="default", direction="outgoing")
    registry.claim_endpoint(call_id, "default", role="source")
    registry.observe_leg(call_id, "browser:default", kind=module.session_module.LegKind.BROWSER, role='browser_phone', projects_account=True, state=state, endpoint_id="default")
    hass = SimpleNamespace(registry=registry, bus=_Bus(), stores={"default": {"call_id": call_id, "state": state}})
    return hass, registry, session


@pytest.mark.parametrize("projection", [{}, {"call_id": "other", "state": "idle"}, {"state": "ringing"}])
def test_active_media_uses_current_participant_when_view_is_missing_or_stale(media_call_lifetime, projection):
    hass, registry, session = _hass(media_call_lifetime)
    hass.stores["default"] = projection
    active = media_call_lifetime.active_media_call(hass, "default")
    assert active is not None
    assert active.call_id == session.call_id
    assert active.registry is registry


def test_rendered_call_cannot_authorize_media_without_its_claim(media_call_lifetime):
    hass, registry, session = _hass(media_call_lifetime)
    registry.release_endpoint_claim(session.call_id, "default")
    assert media_call_lifetime.active_media_call(hass, "default") is None


def test_listener_ignores_public_terminal_event_but_observes_real_release(media_call_lifetime):
    hass, registry, session = _hass(media_call_lifetime)
    ended, remove = media_call_lifetime.listen_for_media_call_end(hass, session.call_id, "default")
    try:
        hass.stores["default"].update(call_id="old", state="idle")
        hass.bus.fire(call_id=session.call_id, endpoint_id="default", state="idle")
        assert not ended.is_set(), "A stale HA delivery cannot retire live media"
        registry.release_endpoint_claim(session.call_id, "default")
        assert ended.is_set(), "The actual participant release needs no HA event"
    finally:
        remove()


def test_sibling_leg_does_not_end_captured_participant(media_call_lifetime):
    hass, registry, session = _hass(media_call_lifetime)
    ended, remove = media_call_lifetime.listen_for_media_call_end(hass, session.call_id, "default")
    try:
        registry.observe_leg(session.call_id, "sibling", kind=media_call_lifetime.session_module.LegKind.SIP, role="callee", endpoint_id="sibling", state="ringing")
        registry.observe_leg(session.call_id, "sibling", kind=media_call_lifetime.session_module.LegKind.SIP, role="callee", state="cancelled")
        assert not ended.is_set()
        registry.observe_leg(session.call_id, "browser:default", kind=media_call_lifetime.session_module.LegKind.BROWSER, role='browser_phone', state="cancelled")
        assert ended.is_set()
    finally:
        remove()


def test_listener_and_reconnect_are_bound_to_exact_generation(media_call_lifetime):
    async def scenario():
        hass, registry, session = _hass(media_call_lifetime)
        ended, remove = media_call_lifetime.listen_for_media_call_end(hass, session.call_id, "default")
        token = session.token
        try:
            await registry.request_termination(session.call_id,
                media_call_lifetime.session_module.TerminationIntent(media_call_lifetime.reason_type.LOCAL_HANGUP))
            replacement = registry.upsert(session.call_id, state="in_call", owner='browser_phone', endpoint_id="default")
            registry.claim_endpoint(replacement.call_id, "default", role="source")
            registry.observe_leg(replacement.call_id, "browser:default", kind=media_call_lifetime.session_module.LegKind.BROWSER, role='browser_phone', projects_account=True, endpoint_id="default", state="in_call")
            assert replacement.token != token and ended.is_set()
            stale, unsubscribe = media_call_lifetime.listen_for_media_call_end(
                hass, replacement.call_id, "default", token=token)
            unsubscribe()
            assert stale.is_set()
            current, unsubscribe = media_call_lifetime.listen_for_media_call_end(
                hass, replacement.call_id, "default", token=replacement.token)
            assert not current.is_set()
            unsubscribe()
        finally:
            remove()
            await registry.shutdown()
    asyncio.run(scenario())


@pytest.mark.parametrize("selected", [False, True])
def test_only_selected_real_183_dialog_opens_provisional_media(media_call_lifetime, selected):
    hass, registry, session = _hass(media_call_lifetime, state="remote_ringing")
    dialog = SimpleNamespace(remote_rtp_port=9000, local_audio_direction="recvonly")
    client = SimpleNamespace(dialog=None, early_dialogs={"selected": dialog})
    registry.observe_leg(session.call_id, session.call_id, kind=media_call_lifetime.session_module.LegKind.SIP, role="callee", state="remote_ringing", bind_signaling=SipClientBinding(client))
    if selected:
        session.legs[session.call_id].observe_early_media("selected")
    # Deliberately contradict the committed branch in the renderer cache.
    hass.stores["default"].update(early_media=not selected, direction="outgoing")
    active = media_call_lifetime.active_media_call(hass, "default")
    assert (active is not None) is selected
