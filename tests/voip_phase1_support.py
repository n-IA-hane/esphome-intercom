#!/usr/bin/env python3
"""Shared loaders and fixtures for SIP/SDP/RTP profile tests."""

from __future__ import annotations

import importlib.util
import asyncio
import contextlib
import os
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest.mock import patch
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "custom_components.voip_stack"
PKG_DIR = ROOT / "custom_components" / "voip_stack"
CORE_MODULES = {
    "audio_format", "audio_pcm", "codec_capabilities", "g711",
    "g722_codec", "opus_codec", "rtp", "sdp", "sip", "sip_auth",
    "sip_dialog", "sip_resolution", "sip_transaction", "sip_transfer",
    "video_rtcp", "video_rtp", "rtp_payload", "sdp_types",
}


def _install_runtime_data_ha_fakes() -> None:
    """Keep pure protocol tests independent from a Home Assistant install."""

    existing_core = sys.modules.get("homeassistant.core")
    if existing_core is not None and not hasattr(existing_core, "Context"):
        existing_core.Context = type("Context", (), {})
    if "homeassistant.config_entries" in sys.modules:
        return
    package = types.ModuleType("homeassistant")
    package.__path__ = []
    config_entries = types.ModuleType("homeassistant.config_entries")
    core = types.ModuleType("homeassistant.core")

    class ConfigEntry:
        @classmethod
        def __class_getitem__(cls, _item):
            return cls

    config_entries.ConfigEntry = ConfigEntry
    core.HomeAssistant = object
    core.Context = type("Context", (), {})
    sys.modules.setdefault("homeassistant", package)
    sys.modules["homeassistant.config_entries"] = config_entries
    sys.modules.setdefault("homeassistant.core", core)


_install_runtime_data_ha_fakes()


def _load_intercom_module(name: str):
    if "custom_components" not in sys.modules:
        root_pkg = types.ModuleType("custom_components")
        root_pkg.__path__ = [str(ROOT / "custom_components")]
        sys.modules["custom_components"] = root_pkg
    if PKG_NAME not in sys.modules:
        pkg = types.ModuleType(PKG_NAME)
        pkg.__path__ = [str(PKG_DIR)]
        sys.modules[PKG_NAME] = pkg

    is_core = name in CORE_MODULES
    if is_core and f"{PKG_NAME}.core" not in sys.modules:
        core_pkg = types.ModuleType(f"{PKG_NAME}.core")
        core_pkg.__path__ = [str(PKG_DIR / "core")]
        sys.modules[f"{PKG_NAME}.core"] = core_pkg
    full_name = f"{PKG_NAME}.{'core.' if is_core else ''}{name}"
    if full_name in sys.modules:
        return sys.modules[full_name]
    path = (PKG_DIR / ("core" if is_core else "")).joinpath(*name.split(".")).with_suffix(".py")
    spec = importlib.util.spec_from_file_location(full_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {full_name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        # A failed isolated import must never be reused as a half-built module.
        sys.modules.pop(full_name, None)
        raise
    return module


audio_format = _load_intercom_module("audio_format")
audio_pcm = _load_intercom_module("audio_pcm")
sip = _load_intercom_module("sip")
sip_transaction = _load_intercom_module("sip_transaction")
sip_resolution = _load_intercom_module("sip_resolution")
sdp = _load_intercom_module("sdp")
codec_capabilities = _load_intercom_module("codec_capabilities")
g722_codec = _load_intercom_module("g722_codec")
rtp = _load_intercom_module("rtp")
roster = _load_intercom_module("pbx.plan.roster")
router = _load_intercom_module("pbx.plan.router")
debug_capture = _load_intercom_module("core.utilities.debug_capture")
sip_client = _load_intercom_module("drivers.sip.sip_client")
sip_tcp_io = _load_intercom_module("drivers.sip.sip_tcp_io")
sip_listener = _load_intercom_module("drivers.sip.sip_listener")
sip_registrar = _load_intercom_module("drivers.sip.sip_registrar")
sip_auth = _load_intercom_module("sip_auth")
sip_transfer = _load_intercom_module("sip_transfer")
sip_runtime = _load_intercom_module("ha.sip.signaling")
sip_rtp_bridge = _load_intercom_module("drivers.sip.sip_rtp_bridge")
sip_bridge = _load_intercom_module("ha.media.sip_bridge")
sip_trunk = _load_intercom_module("drivers.sip.sip_trunk")
sip_endpoint = _load_intercom_module("drivers.sip.sip_endpoint")
dtmf = _load_intercom_module("core.dtmf")


def _alias_canonical_media_core(package_name):
    """Keep one set of production media values beneath isolated HA adapters."""
    # Isolating the HTTP adapters must not create another runtime dataclass,
    # port registry, or media owner under a second Python package identity.
    for name in ("ha.runtime.entry", "pbx.bridge.media_leg", "ha.media.media_ports", "drivers.sip.audio_media_leg",
                 "ha.media.local_call_media", "drivers.ws.media_session_updates", "pbx.runtime.registry",
                 "pbx.call.session", "ha.media.media_signaling"):
        sys.modules[f"{package_name}.{name}"] = _load_intercom_module(name)
    canonical = tuple(f"{PKG_NAME}.{name}" for name in ("core", "pbx", "drivers"))
    for name, module in tuple(sys.modules.items()):
        if any(name == prefix or name.startswith(prefix + ".") for prefix in canonical):
            sys.modules[package_name + name[len(PKG_NAME):]] = module


def _load_audio_ws_runtime_module():
    """Load audio_ws_view with minimal HA adapters and real media primitives."""

    package_name = "voip_stack_audio_runtime_test"
    module_name = f"{package_name}.ha.web.audio_ws_view"
    if module_name in sys.modules:
        return sys.modules[module_name]

    package = types.ModuleType(package_name)
    package.__path__ = [str(PKG_DIR)]
    sys.modules[package_name] = package
    dependencies = {
        "core.rtp": rtp,
        "core.media.audio_ws": _load_intercom_module("core.media.audio_ws"),
        "pbx.call.registry": _load_intercom_module('pbx.call.registry'),
        "ha.configuration.const": _load_intercom_module("ha.configuration.const"),
        "core.utilities.debug_capture": debug_capture,
        "core.dtmf": dtmf,
        "ha.diagnostics.media_debug": _load_intercom_module("ha.diagnostics.media_debug"),
        "core.utilities.queue_utils": _load_intercom_module("core.utilities.queue_utils"),
        "drivers.sip.sip_client": sip_client,
        "core.media.rtp_audio_receiver": _load_intercom_module("core.media.rtp_audio_receiver"),
        "ha.web.websocket_owner": _load_intercom_module("ha.web.websocket_owner"),
    }
    for name, module in dependencies.items():
        sys.modules[f"{package_name}.{name}"] = module
    _alias_canonical_media_core(package_name)

    browser_phone_data = types.ModuleType(f"{package_name}.ha.presentation.browser_phone_data")
    browser_phone_data._ha_softphone_store = (
        lambda hass, _endpoint_id="default": hass.store
    )
    browser_phone_runtime = types.ModuleType(f"{package_name}.ha.presentation.browser_phone_runtime")
    browser_phone_runtime._publish_ha_softphone_state = (
        lambda _hass, endpoint_id="default": None  # noqa: ARG005
    )
    sys.modules[browser_phone_data.__name__] = browser_phone_data
    sys.modules[browser_phone_runtime.__name__] = browser_phone_runtime
    homeassistant = sys.modules.setdefault("homeassistant", types.ModuleType("homeassistant"))
    if not hasattr(homeassistant, "__path__"):
        homeassistant.__path__ = []
    components = sys.modules.setdefault(
        "homeassistant.components", types.ModuleType("homeassistant.components")
    )
    if not hasattr(components, "__path__"):
        components.__path__ = []
    http = sys.modules.setdefault(
        "homeassistant.components.http", types.ModuleType("homeassistant.components.http")
    )
    http.HomeAssistantView = getattr(http, "HomeAssistantView", type("HomeAssistantView", (), {}))
    core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
    core.HomeAssistant = getattr(core, "HomeAssistant", type("HomeAssistant", (), {}))
    core.callback = getattr(core, "callback", lambda target: target)
    exceptions = sys.modules.setdefault(
        "homeassistant.exceptions", types.ModuleType("homeassistant.exceptions")
    )
    exceptions.Unauthorized = getattr(
        exceptions, "Unauthorized", type("Unauthorized", (Exception,), {})
    )
    exceptions.UnknownUser = getattr(
        exceptions, "UnknownUser", type("UnknownUser", (Exception,), {})
    )

    spec = importlib.util.spec_from_file_location(module_name, PKG_DIR / "ha/web/audio_ws_view.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        # A failed dynamic import must not poison later tests with a partially
        # initialized module from ``sys.modules``.
        sys.modules.pop(module_name, None)
        raise
    return module


def _load_video_ws_runtime_module():
    """Load video_ws_view with minimal HA adapters and real video primitives."""

    # Reuse the deterministic Home Assistant module stubs installed by the
    # audio runtime loader; the media views share the same HA surface.
    _load_audio_ws_runtime_module()
    core = sys.modules["homeassistant.core"]
    core.callback = getattr(core, "callback", lambda target: target)
    package_name = "voip_stack_video_runtime_test"
    module_name = f"{package_name}.ha.web.video_ws_view"
    if module_name in sys.modules:
        return sys.modules[module_name]

    package = types.ModuleType(package_name)
    package.__path__ = [str(PKG_DIR)]
    sys.modules[package_name] = package
    _alias_canonical_media_core(package_name)
    browser_phone_data = types.ModuleType(f"{package_name}.ha.presentation.browser_phone_data")
    browser_phone_data._ha_softphone_store = (
        lambda hass, _endpoint_id="default": hass.store
    )
    browser_phone_runtime = types.ModuleType(f"{package_name}.ha.presentation.browser_phone_runtime")
    browser_phone_runtime._publish_ha_softphone_state = (
        lambda _hass, endpoint_id="default": None  # noqa: ARG005
    )
    sys.modules[browser_phone_data.__name__] = browser_phone_data
    sys.modules[browser_phone_runtime.__name__] = browser_phone_runtime

    spec = importlib.util.spec_from_file_location(
        module_name, PKG_DIR / "ha/web/video_ws_view.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _load_sip_transport_with_homeassistant_stubs():
    if "homeassistant" not in sys.modules:
        ha_pkg = types.ModuleType("homeassistant")
        ha_pkg.__path__ = []
        sys.modules["homeassistant"] = ha_pkg
    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = object
    sys.modules["homeassistant.core"] = core
    components = types.ModuleType("homeassistant.components")
    components.__path__ = []
    sys.modules["homeassistant.components"] = components
    network = types.ModuleType("homeassistant.components.network")

    async def async_get_announce_addresses(_hass):
        return ["127.0.0.1"]

    network.async_get_announce_addresses = async_get_announce_addresses
    sys.modules["homeassistant.components.network"] = network
    return _load_intercom_module("drivers.sip.outcomes")


@contextlib.contextmanager
def optional_codec_backends(available):
    """Exercise the real directional probe with working or failing adapters."""
    payload = importlib.import_module(f"{PKG_NAME}.core.rtp_payload")
    classes = {"OPUS": ("OpusEncoder", "OpusDecoder"),
               "G722": ("G722Encoder", "G722Decoder")}
    available = frozenset(available)
    assert available <= classes.keys()
    def unavailable(*_args, **_kwargs):
        raise RuntimeError("Independent optional codec backend failure")
    with contextlib.ExitStack() as stack:
        for name, adapters in classes.items():
            if name not in available:
                for adapter in adapters:
                    stack.enter_context(patch.object(payload, adapter, unavailable))
        codec_capabilities.codec_available.cache_clear()
        try:
            for name in classes:
                for receive in (False, True):
                    assert codec_capabilities.codec_available(name, receive=receive) is (name in available)
            yield
        finally:
            codec_capabilities.codec_available.cache_clear()


@contextlib.contextmanager
def recorded_tcp_connections(sent):
    """Record real SIP/TCP writer calls when an INVITE outgrows UDP."""
    writers = []

    class Writer:
        def __init__(self, address):
            self.address = address
            self.closed = False
            self.writes = []

        def write(self, data):
            self.writes.append(data)
            sent.append((data, self.address))

        async def drain(self):
            return None

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

        async def wait_closed(self):
            return None

        def get_extra_info(self, name, default=None):
            return self.address if name == "peername" else default

    async def connect(host, port, **_kwargs):
        writer = Writer((host, port))
        writers.append(writer)
        return asyncio.StreamReader(), writer

    with patch.object(asyncio, "open_connection", side_effect=connect):
        try:
            yield writers
        finally:
            for writer in writers:
                writer.close()


@contextlib.contextmanager
def _reserved_udp_ports(count: int):
    sockets = []
    try:
        ports = []
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.bind(("127.0.0.1", 0))
            sockets.append(sock)
            ports.append(sock.getsockname()[1])
        yield ports
    finally:
        for sock in sockets:
            sock.close()


__all__ = [
    "PKG_DIR",
    "Path",
    "_load_audio_ws_runtime_module",
    "_load_intercom_module",
    "_load_sip_transport_with_homeassistant_stubs",
    "_load_video_ws_runtime_module",
    "_reserved_udp_ports",
    "recorded_tcp_connections",
    "asyncio",
    "audio_format",
    "audio_pcm",
    "codec_capabilities",
    "contextlib",
    "debug_capture",
    "dtmf",
    "g722_codec",
    "os",
    "patch",
    "roster",
    "router",
    "rtp",
    "sdp",
    "sip",
    "sip_auth",
    "sip_bridge",
    "sip_client",
    "sip_endpoint",
    "sip_listener",
    "sip_registrar",
    "sip_rtp_bridge",
    "sip_runtime",
    "sip_tcp_io",
    "sip_trunk",
    "socket",
    "sys",
    "tempfile",
    "threading",
    "time",
    "types",
    "unittest",
]
