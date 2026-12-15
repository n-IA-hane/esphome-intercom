"""Behavioural tests for canonical in-dialog DTMF projection."""

from __future__ import annotations

import asyncio

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.dtmf import DtmfSource
import importlib.util
from pathlib import Path
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock


ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "custom_components" / "voip_stack" / "ha/presentation/dtmf_events.py"


def _load_dtmf_events(monkeypatch):
    from .voip_phase1_support import _load_intercom_module

    real_dtmf = _load_intercom_module("core.dtmf")
    homeassistant = types.ModuleType("homeassistant")
    homeassistant_core = types.ModuleType("homeassistant.core")
    homeassistant_core.HomeAssistant = object
    package = types.ModuleType("custom_components")
    package.__path__ = []
    voip_stack = types.ModuleType("custom_components.voip_stack")
    voip_stack.__path__ = [str(ROOT / "custom_components" / "voip_stack")]
    automation = types.ModuleType("custom_components.voip_stack.ha.automation.automation_routing")
    automation.CALL_EVENT_SCHEMA_VERSION = 1
    automation.canonical_call_origin = lambda origin, _route: origin or "extension"
    const = types.ModuleType("custom_components.voip_stack.ha.configuration.const")
    const.DOMAIN = "voip_stack"
    const.SIP_DTMF_EVENT = "voip_stack.dtmf"
    _load_intercom_module("ha.runtime.entry")
    trunk_events = types.ModuleType("custom_components.voip_stack.ha.presentation.trunk_events")
    trunk_events.add_trunk_names = lambda _hass, payload: payload.update({
        key.replace("_trunk_id", "_trunk_name"): "Home"
        for key in ("inbound_trunk_id", "outbound_trunk_id") if payload.get(key)
    })
    for name, module in {
        "custom_components.voip_stack.ha.presentation.trunk_events": trunk_events,
        "homeassistant": homeassistant,
        "homeassistant.core": homeassistant_core,
        "custom_components": package,
        "custom_components.voip_stack": voip_stack,
        "custom_components.voip_stack.ha.automation.automation_routing": automation,
        "custom_components.voip_stack.ha.configuration.const": const,
        "custom_components.voip_stack.core.dtmf": real_dtmf,
    }.items():
        monkeypatch.setitem(sys.modules, name, module)
    module_name = "custom_components.voip_stack.ha.presentation.dtmf_events"
    spec = importlib.util.spec_from_file_location(module_name, MODULE)
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, loaded)
    spec.loader.exec_module(loaded)
    return loaded


def bind_digits(hass, registry, projection):
    from custom_components.voip_stack.ha.sip.in_dialog import CallDigits

    from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
    from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry

    runtime = VoipStackRuntime(transport_config={}, assist_config={}, trunk_config={},
        endpoints=EndpointRegistry(), phones=None, sip=registry)
    hass.config_entries = SimpleNamespace(async_entries=lambda _domain: (SimpleNamespace(runtime_data=runtime, data={}),))
    receiver = CallDigits(hass, registry, projection.publish_dtmf_event)
    runtime.services.adopt("call_digits", receiver)
    return receiver


class _Bus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict, object | None]] = []

    def async_fire(self, event_type, payload, *, context=None) -> None:
        self.events.append((event_type, payload, context))


def _registry():
    from .voip_phase1_support import _load_intercom_module

    return _load_intercom_module("pbx.runtime.registry").CallRegistry(allow_dark_sessions=True)


def test_bridge_publishes_canonical_dtmf_and_translates_info(monkeypatch) -> None:
    dtmf_events = _load_dtmf_events(monkeypatch)
    bus = _Bus()
    hass = SimpleNamespace(bus=bus)
    registry = _registry()
    session = registry.upsert("source-call", state="in_call", ingress="trunk",
        direction="incoming", route_kind="ring_group", inbound_trunk_id="home")
    registry.bind_controller(session.call_id, context="ha-context")
    application = SimpleNamespace(session=session)
    session.install_application_control(application)
    acquisition = session.dtmf_input.acquire(application, source=DtmfSource.CALLER)
    digits = bind_digits(hass, registry, dtmf_events)

    relayed: list[tuple[str, str]] = []
    relay = SimpleNamespace(
        on_dtmf=None,
        relay_dtmf=lambda side, digit, *, duration_ms=160: relayed.append((side, digit)),
        stop=AsyncMock(),
    )
    registry.attach_relay(session.call_id, relay)
    client = SimpleNamespace(on_info_dtmf=None)
    callbacks = digits.bind_bridge(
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
    assert left["inbound_trunk_name"] == "Home"
    assert left["route_kind"] == "ring_group"
    assert left["automation_control"] == "ha_anchored"
    assert bus.events[0][2] == "ha-context"

    right = bus.events[1][1]
    assert right["source"] == "Casa"
    assert right["source_leg"] == "callee"
    assert right["side"] == "right"
    assert right["transport"] == "sip_info"
    assert asyncio.run(acquisition.next_digit(timeout=0.1)) == "6"
    assert not acquisition.pending
    # A retired relay callback cannot feed the successor's internal input or
    # publish another occurrence merely because the public call ID is equal.
    registry.release_resource(session.call_id, f"relay:{session.call_id}", value=relay)
    relay.on_dtmf("left", "8", "rfc4733")
    assert len(bus.events) == 2 and not acquisition.pending
    asyncio.run(registry.shutdown())


def test_bridge_falls_back_to_client_info_when_rtp_dtmf_is_unavailable(
    monkeypatch,
) -> None:
    dtmf_events = _load_dtmf_events(monkeypatch)
    hass = SimpleNamespace(bus=_Bus())
    registry = _registry()
    session = registry.upsert("source-call", state="in_call")
    digits = bind_digits(hass, registry, dtmf_events)

    sent: list[str] = []

    class _Client:
        on_info_dtmf = None

        async def send_dtmf_info(self, digit: str, *, duration_ms=160) -> bool:
            assert duration_ms == 160
            sent.append(digit)
            return True

    relay = SimpleNamespace(on_dtmf=None, relay_dtmf=lambda _side, _digit, **_kwargs: False,
                            stop=AsyncMock())
    registry.attach_relay(session.call_id, relay)
    digits.bind_bridge(
        relay,
        call_id="source-call",
        dest_call_id="dest-call",
        caller="Caller",
        callee="Callee",
        client=_Client(),
    )

    assert asyncio.run(relay.on_dtmf_fallback("left", "9", 160))
    assert sent == ["9"]
    asyncio.run(registry.shutdown())


def test_direct_outbound_client_projects_info_from_callee(monkeypatch) -> None:
    dtmf_events = _load_dtmf_events(monkeypatch)
    bus = _Bus()
    hass = SimpleNamespace(bus=bus)
    registry = _registry()
    session = registry.upsert("outbound-call", state="in_call", ingress="extension",
        direction="outgoing", route_kind="direct", caller="Casa", callee="Kitchen")
    leg = registry.add_leg(session.call_id, "outbound-peer", kind=LegKind.SIP, role="callee", state="in_call")
    _retained_digits = bind_digits(hass, registry, dtmf_events)
    from .voip_phase1_support import _load_intercom_module
    signaling = _load_intercom_module("ha.media.media_signaling")
    binding = SimpleNamespace(leg=leg,
        current=lambda: (session, None, None))
    callback = signaling._direct_info_event(hass, binding)
    callback("8", 160)

    payload = bus.events[0][1]
    assert payload["digit"] == "8"
    assert payload["source"] == "Kitchen"
    assert payload["source_leg"] == "callee"
    assert payload["side"] == "right"
    assert payload["transport"] == "sip_info"
    assert payload["direction"] == "outgoing"
    binding.current = lambda: (None, None, None)
    callback("9", 160)
    assert len(bus.events) == 1
    asyncio.run(registry.shutdown())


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
        on_dtmf=lambda side, digit, transport: received.append((side, digit, transport)),
        stop=AsyncMock(),
    )
    registry = _registry()
    session = registry.upsert("call-1", state="in_call")
    registry.attach_relay(session.call_id, relay)
    hass = SimpleNamespace(
        data={"voip_stack": {}},
        artifacts=SimpleNamespace(
            artifacts_for=lambda call_id: SimpleNamespace(trunk_info_queue=None)
        ),
    )

    digits = bind_digits(hass, registry, dtmf_events)
    asyncio.run(
        digits.handle_sip_info(
            _InfoRequest("call-1", "5"),
            ("192.0.2.10", 5060),
            "udp",
        )
    )

    assert received == [("left", "5", "sip_info")]
    registry.add_leg(session.call_id, "pickup", kind=LegKind.SIP, role="callee", state="in_call")
    asyncio.run(digits.handle_sip_info(
        _InfoRequest("pickup", "6"), ("192.0.2.11", 5060), "udp",
    ))
    assert received == [("left", "5", "sip_info"), ("right", "6", "sip_info")]
    registry.add_leg(session.call_id, "replacement", kind=LegKind.SIP, role="caller", state="in_call")
    session.retired_signaling_ids = frozenset({"call-1"})
    asyncio.run(digits.handle_sip_info(
        _InfoRequest("replacement", "7"), ("192.0.2.12", 5060), "udp",
    ))
    asyncio.run(digits.handle_sip_info(
        _InfoRequest("call-1", "8"), ("192.0.2.10", 5060), "udp",
    ))
    assert received == [("left", "5", "sip_info"), ("right", "6", "sip_info"),
                        ("left", "7", "sip_info")]
    asyncio.run(registry.shutdown())
