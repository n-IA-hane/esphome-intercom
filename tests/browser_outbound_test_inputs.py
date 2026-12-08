"""One HA boundary around the production outbound candidate/media builder.

Routing, source capabilities, codec planning and SIP construction are real.
Only configuration access, address allocation and the final constructor
observation are supplied by the test. No browser SIP source is constructed.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import importlib
from pathlib import Path
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from .voip_phase1_support import _load_intercom_module


PACKAGE = "voip_stack_browser_outbound_inputs"
ROOT = Path(__file__).resolve().parents[1] / "custom_components/voip_stack"


@dataclass
class ReservedPorts:
    ports: tuple[int, ...] = (40000,)
    bound: tuple[int, ...] = ()
    released: bool = False

    def bind_audio_sockets(self, *, ports):
        self.bound = tuple(ports)

    def release(self):
        self.released = True


class OutboundInputs:
    def __init__(self, module, runtime, hass, monkeypatch):
        self.module, self.runtime, self.hass = module, runtime, hass
        self.monkeypatch = monkeypatch
        self.video_allocations = []
        self.sip = importlib.import_module(f"{PACKAGE}.core.sip")
        self.roster = importlib.import_module(f"{PACKAGE}.pbx.plan.roster")
        self.phone = importlib.import_module(f"{PACKAGE}.pbx.account.phone_endpoint")
        self.media = importlib.import_module(f"{PACKAGE}.pbx.call.media_capabilities")
        self.formats = importlib.import_module(f"{PACKAGE}.core.audio_format")
        self.video = importlib.import_module(f"{PACKAGE}.drivers.ws.frame_video_port")
        self.config = importlib.import_module(f"{PACKAGE}.ha.configuration.const")
        bridge = importlib.import_module(f"{PACKAGE}.ha.media.sip_bridge")

        def allocate(_hass, call_id, leg_id):
            value = SimpleNamespace(local_port=40002, close=AsyncMock())
            self.video_allocations.append((call_id, leg_id, value))
            return value

        monkeypatch.setattr(bridge, "acquire_leg_video", allocate)

    def source_capabilities(self, *, send_video=False, receive_video=False):
        audio = self.formats.AudioFormat(48000, "s16le", 1, 10)
        video = tuple(self.video.FrameVideoFormat(value) for value in ("H264", "JPEG", "VP8"))
        return self.media.SourceMediaCapabilities(audio_send=(audio,), audio_receive=(audio,),
            video_send=video if send_video else (), video_receive=video if receive_video else ())

    def capture(self, *, metadata=None, kind="", peer_video=True, camera=False,
                source_video=True, global_video=True, camera_allowed=True,
                via_trunk=False, trunk_video=True, local_port=40000):
        self.video_allocations.clear()
        config = self.runtime.transport_config
        config[self.config.CONF_SIP_VIDEO] = global_video
        config[self.config.CONF_VIDEO_CAMERA_SEND] = camera_allowed
        self.runtime.trunk_config["trunk_video_codecs"] = ["H264"] if trunk_video else []
        self.runtime.trunk.config.video_codecs = ("H264",) if trunk_video else ()
        target = self.phone.PhoneEndpoint("destination", "Door", kind or "sip_account",
            availability="available", capabilities=frozenset({"audio", "dtmf"} | ({"video"} if peer_video else set())))
        self.runtime.endpoints.upsert(target)
        entry = self.roster.RosterEntry("door", name="Door",
            metadata=dict(metadata or {}), sip_uri="sip:door@127.0.0.1:5068")
        self.monkeypatch.setattr(self.module, "logical_endpoint_for_member", lambda *_: target)
        resolver = SimpleNamespace(hass=self.hass, local_ip="127.0.0.1",
            sip_port=int(config["sip_port"]), route=lambda *_: None)
        dialer = self.module.EndpointDialer(self.hass, "127.0.0.1", config, resolver,
            sip_uri_transport=lambda _uri: "UDP", enable_reused_tcp_connection=lambda *_a, **_kw: False)
        captured = {}

        class Constructed(Exception):
            pass

        def construct(**arguments):
            captured.update(arguments)
            raise Constructed

        self.monkeypatch.setattr(self.module, "SipCallClient", construct)
        reservation = ReservedPorts((local_port,))
        with pytest.raises(Constructed):
            dialer.prepare_outbound_leg(member="door", peers=[], roster_entries=[entry],
                local_name="Browser", source_call_id="source-call",
                source_capabilities=self.source_capabilities(
                    send_video=source_video and camera and camera_allowed,
                    receive_video=source_video), port_reservation=reservation,
                policy=self.module.OutboundLegPolicy(use_trunk_flow=via_trunk,
                    reuse_registered_flow=False, local_uri_user="caller"))
        assert reservation.bound == (local_port,)
        assert not reservation.released, "The caller retains its explicitly supplied reservation"
        return captured


@pytest.fixture
def browser_outbound(monkeypatch):
    # This fixture is isolated from other unit/HA module identities. Core
    # formats keep their canonical production classes across media helpers.
    package = types.ModuleType(PACKAGE)
    package.__path__ = [str(ROOT)]
    monkeypatch.setitem(sys.modules, PACKAGE, package)
    for name in ("core.audio_format", "core.sdp", "core.sip", "core.codec_policy"):
        _load_intercom_module(name)
    for name, value in tuple(sys.modules.items()):
        if name == "custom_components.voip_stack.core" or name.startswith("custom_components.voip_stack.core."):
            monkeypatch.setitem(sys.modules, PACKAGE + name[len("custom_components.voip_stack"):], value)
    core = sys.modules["homeassistant.core"]
    monkeypatch.setattr(core, "HomeAssistant", object, raising=False)
    exceptions = sys.modules.get("homeassistant.exceptions")
    if exceptions is None:
        exceptions = types.ModuleType("homeassistant.exceptions")
        monkeypatch.setitem(sys.modules, exceptions.__name__, exceptions)
    monkeypatch.setattr(exceptions, "ServiceValidationError", ValueError, raising=False)
    helpers = sys.modules.get("homeassistant.helpers")
    if helpers is None:
        helpers = types.ModuleType("homeassistant.helpers")
        helpers.__path__ = []
        monkeypatch.setitem(sys.modules, helpers.__name__, helpers)
    devices = types.ModuleType("homeassistant.helpers.device_registry")
    monkeypatch.setitem(sys.modules, devices.__name__, devices)
    config = {"sip_port": 0, "audio_rtcp_min_interval": 5}
    registry = _load_intercom_module("pbx.runtime.registry").CallRegistry(allow_dark_sessions=True)
    runtime = SimpleNamespace(transport_config=config,
        trunk_config={"trunk_enabled": True, "trunk_server": "provider.example",
            "trunk_username": "line", "trunk_port": 5060, "trunk_transport": "udp"},
        trunk_configs={}, default_trunk_id="", sip=registry,
        trunk=SimpleNamespace(ready=True, config=SimpleNamespace(video_codecs=None)),
        endpoints=_load_intercom_module("pbx.account.endpoint_registry").EndpointRegistry())
    runtime.services = _load_intercom_module("ha.runtime.services").RuntimeServices()
    runtime.services.attach("trunk", runtime.trunk)
    hass = SimpleNamespace(runtime=runtime)
    boundaries = {
        "ha.runtime.entry": {"require_runtime_data": lambda h: h.runtime,
            "call_runtime_artifacts": lambda h: h.runtime.sip,
            "runtime_data": lambda h: h.runtime,
            "endpoint_directory": lambda h: h.runtime.endpoints,
            "preferred_browser_phone": lambda _h: None,
            "sip_trunk": lambda h, *_a, **_kw: h.runtime.trunk},
        "ha.configuration.config": {"transport_config": lambda h: h.runtime.transport_config,
            "trunk_config": lambda h, *_a, **_kw: h.runtime.trunk_config,
            "assist_config": lambda _h: {}, "normalized_trunk_config": dict,
            "trunk_enabled": lambda cfg: cfg.get("trunk_enabled", False)},
        "ha.runtime.tasks": {"create_runtime_task": lambda _h, coro: asyncio.create_task(coro)},
        "ha.configuration.store": {"config_entry": lambda _h: None, "manual_roster_entries": lambda _h: []},
        "ha.configuration.trunk_config": {
            "trunk_subentries": lambda _entry: [],
            "trunk_identity": lambda _record: pytest.fail("No trunk subentries are configured in this fixture"),
        },
    }
    for name, values in boundaries.items():
        boundary = types.ModuleType(f"{PACKAGE}.{name}")
        vars(boundary).update(values)
        monkeypatch.setitem(sys.modules, boundary.__name__, boundary)
    try:
        module = importlib.import_module(f"{PACKAGE}.ha.composition.routing.endpoint_dialing")
        yield OutboundInputs(module, runtime, hass, monkeypatch)
    finally:
        for name in tuple(sys.modules):
            if name.startswith(PACKAGE + ".") and name not in {f"{PACKAGE}.{key}" for key in boundaries}:
                sys.modules.pop(name, None)
