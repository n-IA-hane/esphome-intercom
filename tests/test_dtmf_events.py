"""Behavioural tests for canonical in-dialog DTMF projection."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import types
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "custom_components" / "voip_stack" / "dtmf_events.py"


def _load_dtmf_events(monkeypatch):
    from .voip_phase1_support import _load_intercom_module

    real_dtmf = _load_intercom_module("dtmf")
    homeassistant = types.ModuleType("homeassistant")
    homeassistant_core = types.ModuleType("homeassistant.core")
    homeassistant_core.HomeAssistant = object
    package = types.ModuleType("custom_components")
    package.__path__ = []
    voip_stack = types.ModuleType("custom_components.voip_stack")
    voip_stack.__path__ = [str(MODULE.parent)]
    automation = types.ModuleType("custom_components.voip_stack.automation_routing")
    automation.CALL_EVENT_SCHEMA_VERSION = 1
    automation.canonical_call_origin = lambda origin, _route: origin or "extension"
    const = types.ModuleType("custom_components.voip_stack.const")
    const.DOMAIN = "voip_stack"
    const.SIP_DTMF_EVENT = "voip_stack.dtmf"
    lifecycle = types.ModuleType("custom_components.voip_stack.endpoint_lifecycle")
    lifecycle.call_registry = lambda _hass: None
    fsm = types.ModuleType("custom_components.voip_stack.fsm")
    fsm.CallState = SimpleNamespace(IN_CALL=SimpleNamespace(value="in_call"))
    runtime_data = types.ModuleType("custom_components.voip_stack.runtime_data")
    runtime_data.call_runtime_artifacts = lambda hass: hass.artifacts
    runtime_data.sip_endpoint_manager = lambda _hass: None
    for name, module in {
        "homeassistant": homeassistant,
        "homeassistant.core": homeassistant_core,
        "custom_components": package,
        "custom_components.voip_stack": voip_stack,
        "custom_components.voip_stack.automation_routing": automation,
        "custom_components.voip_stack.const": const,
        "custom_components.voip_stack.dtmf": real_dtmf,
        "custom_components.voip_stack.endpoint_lifecycle": lifecycle,
        "custom_components.voip_stack.fsm": fsm,
        "custom_components.voip_stack.runtime_data": runtime_data,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    module_name = "custom_components.voip_stack.dtmf_events"
    spec = importlib.util.spec_from_file_location(module_name, MODULE)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, loaded)
    spec.loader.exec_module(loaded)
    return loaded


class _Bus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict, object | None]] = []

    def async_fire(self, event_type, payload, *, context=None) -> None:
        self.events.append((event_type, payload, context))


def test_bridge_publishes_canonical_dtmf_and_translates_info(monkeypatch) -> None:
    dtmf_events = _load_dtmf_events(monkeypatch)
    bus = _Bus()
    hass = SimpleNamespace(bus=bus)
    session = SimpleNamespace(
        metadata={"ingress": "trunk", "direction": "incoming"},
        route_kind="ring_group",
    )
    registry = SimpleNamespace(
        event_context=lambda _call_id: SimpleNamespace(state="in_call"),
        sessions={"source": session},
        resolve_session_id=lambda _call_id: "source",
        event_fields=lambda call_id, state: {
            "session_id": "source",
            "revision": 4,
            "canonical_call_id": call_id,
            "canonical_state": state,
        },
        ha_context=lambda _call_id: "ha-context",
    )
    monkeypatch.setattr(dtmf_events, "call_registry", lambda _hass: registry)

    relayed: list[tuple[str, str]] = []
    relay = SimpleNamespace(
        on_dtmf=None,
        relay_dtmf=lambda side, digit, *, duration_ms=160: relayed.append((side, digit)),
    )
    client = SimpleNamespace(on_info_dtmf=None)
    callbacks = dtmf_events.attach_dtmf_event_bridge(
        hass,
        relay,
        call_id="source-call",
        dest_call_id="dest-call",
        caller="428",
        callee="Casa",
        client=client,
    )

    relay.on_dtmf("left", "6", "rfc4733")
    callbacks["right"][0]("7", 160)
    assert client.on_info_dtmf is None

    assert relayed == [("right", "7")]
    assert [event[0] for event in bus.events] == [
        dtmf_events.SIP_DTMF_EVENT,
        dtmf_events.SIP_DTMF_EVENT,
    ]
    left = bus.events[0][1]
    assert left["source"] == "428"
    assert left["source_leg"] == "caller"
    assert left["side"] == "left"
    assert left["transport"] == "rfc4733"
    assert left["ingress"] == "trunk"
    assert left["origin"] == "trunk"
    assert left["route_kind"] == "ring_group"
    assert left["automation_control"] == "ha_anchored"
    assert bus.events[0][2] == "ha-context"

    right = bus.events[1][1]
    assert right["source"] == "Casa"
    assert right["source_leg"] == "callee"
    assert right["side"] == "right"
    assert right["transport"] == "sip_info"


def test_bridge_falls_back_to_client_info_when_rtp_dtmf_is_unavailable(
    monkeypatch,
) -> None:
    dtmf_events = _load_dtmf_events(monkeypatch)
    hass = SimpleNamespace(bus=_Bus())
    registry = SimpleNamespace(
        event_context=lambda _call_id: None,
        sessions={},
        resolve_session_id=lambda call_id: call_id,
        event_fields=lambda _call_id, _state: {},
        ha_context=lambda _call_id: None,
    )
    monkeypatch.setattr(dtmf_events, "call_registry", lambda _hass: registry)

    sent: list[str] = []

    class _Client:
        on_info_dtmf = None

        async def send_dtmf_info(self, digit: str, *, duration_ms=160) -> bool:
            assert duration_ms == 160
            sent.append(digit)
            return True

    relay = SimpleNamespace(on_dtmf=None, relay_dtmf=lambda _side, _digit, **_kwargs: False)
    dtmf_events.attach_dtmf_event_bridge(
        hass,
        relay,
        call_id="source-call",
        dest_call_id="dest-call",
        caller="Caller",
        callee="Callee",
        client=_Client(),
    )

    assert asyncio.run(relay.on_dtmf_fallback("left", "9", 160))
    assert sent == ["9"]


def test_direct_outbound_client_projects_info_from_callee(monkeypatch) -> None:
    dtmf_events = _load_dtmf_events(monkeypatch)
    bus = _Bus()
    hass = SimpleNamespace(bus=bus)
    session = SimpleNamespace(
        metadata={"ingress": "extension", "direction": "outgoing"},
        route_kind="direct",
        call_id="outbound-call", caller="Casa", callee="Codex",
    )
    registry = SimpleNamespace(
        event_context=lambda _call_id: SimpleNamespace(state="in_call"),
        sessions={"outbound": session},
        resolve_session_id=lambda _call_id: "outbound",
        event_fields=lambda call_id, state: {
            "session_id": "outbound",
            "canonical_call_id": call_id,
            "canonical_state": state,
        },
        ha_context=lambda _call_id: None,
    )
    monkeypatch.setattr(dtmf_events, "call_registry", lambda _hass: registry)
    from .voip_phase1_support import _load_intercom_module
    signaling = _load_intercom_module("media_signaling")
    binding = SimpleNamespace(leg=SimpleNamespace(role="callee"),
        current=lambda: (session, None, None))
    callback = signaling._direct_info_event(hass, binding)
    callback("8", 160)

    payload = bus.events[0][1]
    assert payload["digit"] == "8"
    assert payload["source"] == "Codex"
    assert payload["source_leg"] == "callee"
    assert payload["side"] == "right"
    assert payload["transport"] == "sip_info"
    assert payload["direction"] == "outgoing"
    binding.current = lambda: (None, None, None)
    callback("9", 160)
    assert len(bus.events) == 1


class _InfoRequest:
    def __init__(self, call_id: str, digit: str) -> None:
        self.call_id = call_id
        self.body = f"Signal={digit}\r\nDuration=160\r\n".encode()

    def header(self, name: str) -> str:
        if name == "Call-ID":
            return self.call_id
        if name == "Content-Type":
            return "application/dtmf-relay"
        return ""


def test_sip_info_prefers_the_live_relay_callback(monkeypatch) -> None:
    dtmf_events = _load_dtmf_events(monkeypatch)
    received: list[tuple[str, str, str]] = []
    relay = SimpleNamespace(
        on_dtmf=lambda side, digit, transport: received.append((side, digit, transport))
    )
    registry = SimpleNamespace(
        relays={"call-1": relay},
        softphone_media={},
        sessions={},
        bridge_clients={},
        resolve_session_id=lambda call_id: call_id,
    )
    registry.get_session = registry.sessions.get
    registry.resource_for = lambda call_id, kind: (
        registry.relays if kind == "relay" else registry.softphone_media
    ).get(call_id)
    registry.bridge_link_for = lambda call_id: registry.bridge_clients.get(call_id, "")
    monkeypatch.setattr(dtmf_events, "call_registry", lambda _hass: registry)
    hass = SimpleNamespace(
        data={"voip_stack": {}},
        artifacts=SimpleNamespace(
            artifacts_for=lambda call_id: SimpleNamespace(trunk_info_queue=None)
        ),
    )

    asyncio.run(
        dtmf_events.handle_sip_info(
            hass,
            _InfoRequest("call-1", "5"),
            ("192.0.2.10", 5060),
            "udp",
        )
    )

    assert received == [("left", "5", "sip_info")]
    registry.resolve_session_id = lambda call_id: "call-1" if call_id == "pickup" else call_id
    asyncio.run(dtmf_events.handle_sip_info(
        hass, _InfoRequest("pickup", "6"), ("192.0.2.11", 5060), "udp",
    ))
    assert received == [("left", "5", "sip_info"), ("right", "6", "sip_info")]
    registry.sessions["call-1"] = SimpleNamespace(
        legs={"replacement": SimpleNamespace(role="caller")},
        retired_signaling_ids=frozenset({"call-1"}), absorbed_into_call_id="",
    )
    registry.resolve_session_id = lambda _call_id: "call-1"
    asyncio.run(dtmf_events.handle_sip_info(
        hass, _InfoRequest("replacement", "7"), ("192.0.2.12", 5060), "udp",
    ))
    asyncio.run(dtmf_events.handle_sip_info(
        hass, _InfoRequest("call-1", "8"), ("192.0.2.10", 5060), "udp",
    ))
    assert received == [("left", "5", "sip_info"), ("right", "6", "sip_info"),
                        ("left", "7", "sip_info")]
