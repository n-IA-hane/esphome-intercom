"""Behavioral tests for outbound softphone call routing."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from .support.module_loader import load_voip_stack_module

legacy_pcm_compatibility = load_voip_stack_module("peer_media_profile").legacy_pcm_compatibility
PhonePolicy = load_voip_stack_module("phone_policy").PhonePolicy
initialize_duration_config = load_voip_stack_module("duration_config").initialize_duration_config
phone_contract = load_voip_stack_module("phone_endpoint")
PhoneEndpoint = phone_contract.PhoneEndpoint
_Availability = phone_contract.EndpointAvailability
_EndpointKind = phone_contract.EndpointKind
_RouteAction = load_voip_stack_module("router").RouteAction
RosterEntry = load_voip_stack_module("roster").RosterEntry
CallState = load_voip_stack_module("fsm").CallState
local_bridge_contract = load_voip_stack_module("local_softphone_bridge")


ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "custom_components" / "voip_stack" / "softphone_originate.py"


class _ServiceValidationError(Exception):
    def __init__(self, message: str, **kwargs) -> None:
        super().__init__(message)
        self.translation_domain = kwargs.get("translation_domain")
        self.translation_key = kwargs.get("translation_key")
        self.translation_placeholders = kwargs.get("translation_placeholders")


@pytest.fixture
def softphone_originate(monkeypatch):
    session_contract = load_voip_stack_module("endpoint_session")
    package_name = "voip_stack_softphone_originate_test"
    package = types.ModuleType(package_name)
    package.__path__ = [str(MODULE.parent)]
    monkeypatch.setitem(sys.modules, package_name, package)

    homeassistant = types.ModuleType("homeassistant")
    homeassistant.__path__ = []
    core = types.ModuleType("homeassistant.core")
    core.HomeAssistant = type("HomeAssistant", (), {})
    core.ServiceCall = type("ServiceCall", (), {})
    exceptions = types.ModuleType("homeassistant.exceptions")
    exceptions.ServiceValidationError = _ServiceValidationError
    monkeypatch.setitem(sys.modules, "homeassistant", homeassistant)
    monkeypatch.setitem(sys.modules, "homeassistant.core", core)
    monkeypatch.setitem(sys.modules, "homeassistant.exceptions", exceptions)
    helpers = types.ModuleType("homeassistant.helpers")
    helpers.__path__ = []
    devices = types.ModuleType("homeassistant.helpers.device_registry")
    monkeypatch.setitem(sys.modules, helpers.__name__, helpers)
    monkeypatch.setitem(sys.modules, devices.__name__, devices)

    dependencies = {
        # Transport-fork policy is qualified with the real HA runtime separately.
        "account_dialing": {"account_dial_decision": lambda _hass, decision: decision},
        "directory_runtime": {"routing_snapshot": lambda runtime: list(runtime.directory.snapshot())},
        "entity_identity": {"phonebook_state": lambda hass: hass.states.get("sensor.voip_phonebook")},
        "trunk_selection": {
            "select_call_trunk": lambda hass, **_kwargs: SimpleNamespace(
                identity="", config=sys.modules[f"{module.__package__}.config"].trunk_config(hass), client=sys.modules[f"{module.__package__}.runtime_data"].sip_trunk(hass),
            ),
        },
        "inbound_routing.targets": {
            # This suite isolates origination; real registry/dial-plan policy
            # decisions are exercised by test_phone_routing_ha.py.
            "resolve_phone_target": lambda **kwargs: SimpleNamespace(
                decision=kwargs["decision"], endpoint=None, failure=None,
            ),
        },
        "call_projection": {},
        "audio_format": {"HA_TRUNK_AUDIO_FORMATS": []},
        "authorization": {"async_require_service_admin": AsyncMock()},
            "config": {
                "transport_config": Mock(return_value=initialize_duration_config({})),
                "trunk_config": Mock(return_value={}),
                "trunk_enabled": Mock(return_value=False),
                "normalized_trunk_config": Mock(),
            },
        "trunk_config": {"trunk_subentries": Mock()},
        "const": {
            "CONF_SIP_VIDEO": "sip_video",
            "CONF_TRUNK_AUTH_USERNAME": "trunk_auth_username",
            "CONF_TRUNK_DOMAIN": "trunk_domain",
            "CONF_TRUNK_OUTBOUND_PROXY": "trunk_outbound_proxy",
            "CONF_TRUNK_PASSWORD": "trunk_password",
            "CONF_TRUNK_PORT": "trunk_port",
            "CONF_TRUNK_SERVER": "trunk_server",
            "CONF_TRUNK_TRANSPORT": "trunk_transport",
            "CONF_TRUNK_USERNAME": "trunk_username",
            "CONF_VIDEO_CAMERA_SEND": "video_camera_send",
            "DOMAIN": "voip_stack",
            "HA_PEER_FALLBACK_NAME": "Home Assistant",
            "HA_SOFTPHONE_DEVICE_ID": "ha-device",
        },
        "endpoint_lifecycle": {
            "call_registry": Mock(),
            "create_runtime_task": Mock(),
        },
        "endpoint_termination": {"EndpointTerminationHandler": Mock()},
        "endpoint_session": {
            "TerminationInitiator": session_contract.TerminationInitiator,
            "TerminationIntent": session_contract.TerminationIntent,
        },
        "endpoint_registry": {
            "EndpointBusyError": type("EndpointBusyError", (Exception,), {})
        },
        "endpoint_routing": {
            "EndpointRouteResolver": lambda hass, _ip, _port, **options: SimpleNamespace(
                route=lambda target, entries: module.ha_router_decision(hass, target, entries, **options)),
            "ha_router_decision": Mock(),
            "peer_video_codec": lambda _peer, entry: getattr(entry, "metadata", {}).get("sip_video_codec")
                or ("" if getattr(entry, "metadata", {}).get("capabilities") else None),
            "device_formats": Mock(return_value=[]),
            "roster_entry_formats": Mock(return_value=[]),
        },
        "esphome_actions": {
            "async_call_action": AsyncMock(),
            "async_resolve_source_device": AsyncMock(return_value=None),
            "async_resolve_target_device": AsyncMock(return_value=None),
        },
        "fsm": {
            "CallState": SimpleNamespace(
                IDLE=SimpleNamespace(value="idle"),
                IN_CALL=SimpleNamespace(value="in_call"),
            ),
            "TerminalReason": load_voip_stack_module("fsm").TerminalReason,
            "sip_public_state": Mock(),
            "sip_terminal_reason": Mock(),
        },
        "media_ports": {
            "allocate_sip_rtp_port": Mock(return_value=40000),
            "bind_sip_rtp_socket": Mock(),
            "reserve_sip_video_media": Mock(),
        },
            "outbound_lifecycle": {
                "observe_outbound_call_result": lambda registry, call_id, **kwargs: registry.upsert(call_id, owner="ha_softphone", **kwargs),
                "HA_SOFTPHONE_ACTIVE_STATES": frozenset({"calling", "in_call"}),
                "attach_outbound_connected_identity_state": Mock(),
                "async_prepare_ha_outbound_call": AsyncMock(),
                "async_track_outbound_sip_client": AsyncMock(),
            },
        "peer_snapshot": {"async_advertise_host": AsyncMock(return_value="127.0.0.1")},
        "router": {
            "RouteAction": _RouteAction,
            "RouteReason": SimpleNamespace(DIRECT_URI="direct_uri", TRUNK_UNAVAILABLE="trunk_unavailable"),
            "ha_uri_for": Mock(),
            "resolve_ha_router": Mock(),
        },
            "runtime_data": {
                "call_runtime_artifacts": lambda hass: hass.artifacts,
            "endpoint_directory": lambda hass: hass.data.get("voip_stack", {}).get(
                "endpoint_registry",
                SimpleNamespace(get=lambda _endpoint_id: None),
            ),
            "sip_registrar": lambda hass: hass.data.get("voip_stack", {}).get(
                "sip_registrar"
            ),
            "sip_endpoint_manager": lambda hass: hass.data.get("voip_stack", {}).get(
                "sip_endpoint_manager"
            ),
            "sip_trunk": lambda hass: hass.data.get("voip_stack", {}).get(
                "sip_trunk"
            ),
            "require_runtime_data": lambda hass: hass.runtime,
        },
        "service_endpoints": {
            "async_require_phone_service_control": AsyncMock(),
            "browser_endpoint_name": Mock(return_value="Casa"),
            "service_browser_endpoint": Mock(return_value=("default", None)),
        },
        "sip_runtime": {
            "enable_reused_tcp_connection": Mock(),
            "uri_transport": Mock(),
        },
        "softphone_commands": {"bind_service_call_controller": Mock()},
        "call_events": {"fire_call_event": Mock()},
        "browser_phone_data": {"_ha_softphone_store": Mock(return_value={})},
        "browser_phone_runtime": {"_set_ha_softphone_call_state": Mock()},
        "roster": {"parse_roster_json": Mock(return_value=[])},
        "sip": {"parse_sip_uri": Mock()},
        "sip_client": {"SIP_TIMER_B": 32.0, "SipCallClient": object},
        "local_softphone_bridge": {
            "LocalBridgeError": type("LocalBridgeError", (Exception,), {})
        },
        "local_softphone_runtime": {"start_local_softphone_call": Mock()},
    }
    for name, values in dependencies.items():
        dependency = types.ModuleType(f"{package_name}.{name}")
        for key, value in values.items():
            setattr(dependency, key, value)
        monkeypatch.setitem(sys.modules, dependency.__name__, dependency)
    # Routing and HA-client adaptation consume the complete immutable endpoint
    # contract, including its identity, capabilities and transport properties.
    monkeypatch.setitem(sys.modules, f"{package_name}.phone_endpoint", phone_contract)

    def production_module(name, filename):
        fullname = f'{package_name}.{name}'
        spec = importlib.util.spec_from_file_location(fullname, MODULE.parent / filename)
        value = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, fullname, value)
        spec.loader.exec_module(value)
        return value

    roster_contract = production_module('roster_contract', 'roster.py')
    roster_adapter = sys.modules[f'{package_name}.roster']
    for name in ('RosterEntry', 'RosterError', 'find_entry', 'normalize_roster_key', 'duplicate_numeric_extensions', 'entry_matches_extension'):
        setattr(roster_adapter, name, getattr(roster_contract, name))
    router_contract = production_module('router_contract', 'router.py')
    sys.modules[f'{package_name}.router'].RouteDecision = router_contract.RouteDecision
    sys.modules[f'{package_name}.config'].assist_config = lambda _hass: {}
    runtime_adapter = sys.modules[f'{package_name}.runtime_data']
    runtime_adapter.preferred_browser_phone = lambda _hass: None
    runtime_adapter.runtime_data = lambda hass: getattr(hass, 'runtime', None)
    store_adapter = types.ModuleType(f'{package_name}.store')
    store_adapter.manual_roster_entries = lambda _hass: []
    store_adapter.config_entry = Mock()
    monkeypatch.setitem(sys.modules, store_adapter.__name__, store_adapter)
    trunk_contract = production_module("trunk_selection_contract", "trunk_selection.py")
    sys.modules[f"{package_name}.trunk_selection"].trunk_destination_uri = trunk_contract.trunk_destination_uri
    routing_contract = production_module('routing_contract', 'endpoint_routing.py')
    routing_adapter = sys.modules[f'{package_name}.endpoint_routing']
    routing_adapter.sip_target_rtp_audio_profile = routing_contract.sip_target_rtp_audio_profile
    routing_adapter.peer_video_codec = routing_contract.peer_video_codec

    call_projection = sys.modules[f"{package_name}.call_projection"]

    def publish_phone_projection(hass, session, endpoint_id, **details) -> bool:
        sys.modules[f"{package_name}.browser_phone_runtime"]._set_ha_softphone_call_state(
            hass,
            session.state,
            endpoint_id=endpoint_id,
            caller=session.caller,
            callee=session.callee,
            call_id=session.call_id,
            **details,
        )
        return True

    call_projection.publish_phone_projection = publish_phone_projection

    module_name = f"{package_name}.softphone_originate"
    spec = importlib.util.spec_from_file_location(module_name, MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


def _call(hass, **data):
    if not hasattr(hass, "runtime"):
        hass.runtime = SimpleNamespace()
    if not hasattr(hass.runtime, "directory"):
        hass.runtime.directory = SimpleNamespace(snapshot=lambda: ())
    if not hasattr(hass.runtime, "endpoints"):
        hass.runtime.endpoints = SimpleNamespace(get=lambda _identity: None, by_username=lambda _username: None)
    return SimpleNamespace(hass=hass, data=data, context=object())


@pytest.mark.parametrize("camera", [False, True])
def test_browser_to_browser_uses_local_bridge_before_network(
    softphone_originate, camera,
) -> None:
    hass = SimpleNamespace(
        data={"voip_stack": {}},
        config=SimpleNamespace(location_name="Casa"),
        states=SimpleNamespace(get=Mock(return_value=None)),
    )
    source_endpoint = PhoneEndpoint(
        endpoint_id="casa",
        kind=_EndpointKind.BROWSER,
        device_id="device-casa",
        name="Casa",
        availability=_Availability.AVAILABLE,
        capabilities={"audio", "dtmf", "video"},
    )
    destination_endpoint = PhoneEndpoint("test", "Test", _EndpointKind.BROWSER)
    route = sys.modules[f"{softphone_originate.__package__}.router"].RouteDecision(
        action=_RouteAction.ANSWER_HA,
        entry=RosterEntry("test", name="Test", metadata={
            "endpoint_id": "test", "endpoint_kind": "browser",
        }), reason=None)
    softphone_originate._require_phone_service_control = AsyncMock()
    softphone_originate._get_transport_config = Mock(
        return_value=initialize_duration_config({"video_camera_send": True})
    )
    softphone_originate.ha_router_decision = Mock(return_value=route)
    softphone_originate._async_resolve_browser_destination = AsyncMock(
        return_value=(route, "Test", destination_endpoint)
    )
    softphone_originate._async_prepare_ha_outbound_call = AsyncMock()
    snapshot = local_bridge_contract.LocalCallSnapshot(
        call_id="local-1", caller_endpoint_id="casa", callee_endpoint_id="test",
        caller_state=CallState.CALLING, callee_state=CallState.RINGING,
        video_requested=True, video_enabled=True,
        caller_video_send=camera, callee_video_send=False,
        answer_owner_id="", caller_media_owner_id="browser-casa", callee_media_owner_id="",
        caller_media=local_bridge_contract.LocalEndpointMediaSnapshot("casa", 0, 0, 0, 0),
        callee_media=local_bridge_contract.LocalEndpointMediaSnapshot("test", 0, 0, 0, 0),
    )
    local_runtime = sys.modules[
        f"{softphone_originate.__package__}.local_softphone_runtime"
    ]
    local_runtime.start_local_softphone_call = Mock(return_value=snapshot)
    call = _call(
        hass,
        destination="Test",
        media_client_id="browser-casa",
        send_video=camera,
        receive_video=True,
    )

    result = asyncio.run(
        softphone_originate.async_originate_browser_call(
            call,
            endpoint_id="casa",
            browser_endpoint=source_endpoint,
        )
    )

    local_runtime.start_local_softphone_call.assert_called_once_with(
        hass,
        "casa",
        "test",
        request_video=True,
        enable_caller_video_send=camera,
        caller_owner_id="browser-casa",
        context=call.context,
        selection=route.selection,
    )
    assert result.call_id == snapshot.call_id
    assert result.state == snapshot.state_for("casa").value
    softphone_originate._ha_advertise_host.assert_not_awaited()


def test_offline_browser_phone_remains_a_local_ringing_destination(
    softphone_originate,
) -> None:
    destination = PhoneEndpoint(
        endpoint_id="casa",
        kind=_EndpointKind.BROWSER,
        name="Casa",
        availability=_Availability.OFFLINE,
        dnd=False,
        active_call_id="",
    )
    endpoint_registry = SimpleNamespace(get=Mock(return_value=destination))
    hass = SimpleNamespace(data={"voip_stack": {"endpoint_registry": endpoint_registry}})
    route = sys.modules[f"{softphone_originate.__package__}.router"].RouteDecision(
        action=_RouteAction.ANSWER_HA,
        entry=RosterEntry("casa", name="Casa", metadata={
            "endpoint_id": "casa", "endpoint_kind": "browser",
        }),
    )

    resolved = asyncio.run(
        softphone_originate._async_resolve_browser_destination(
            hass,
            route=route,
            target="Casa",
            source_endpoint_id="test",
        )
    )

    assert resolved == (route, "Casa", destination)


@pytest.mark.parametrize(
    ('profile', 'camera', 'global_video', 'source_video', 'kind', 'peer_video', 'camera_allowed', 'expected'),
    [
        ('dahua', False, True, True, '', True, True, 'recvonly_mode0'),
        ('dahua', False, True, True, 'sip_account', True, True, 'recvonly_mode0'),
        ('dahua', True, True, True, '', True, True, 'sendrecv_mode1'),
        ('', False, True, True, '', True, True, 'recvonly_mode1'),
        ('', True, True, True, '', True, True, 'sendrecv_mode1'),
        ('dahua', False, False, True, '', True, True, 'audio_only'),
        ('dahua', False, True, False, '', True, True, 'audio_only'),
        ('dahua', False, True, True, 'sip_account', False, True, 'audio_only'),
        ('', True, True, True, 'esphome', False, True, 'audio_only'),
        ('', True, True, True, 'esphome', True, True, 'sendrecv_mode1'),
        # Diagnostic device kind cannot override an explicit peer profile.
        ('dahua', False, True, True, 'esphome', True, True, 'recvonly_mode0'),
        ('dahua', False, True, True, '', True, False, 'recvonly_mode0'),
        ('', True, True, True, '', True, False, 'recvonly_mode1'),
    ],
)
@pytest.mark.parametrize("video_codec", ["h264", "jpeg"])
def test_outgoing_peer_video_offer_respects_camera_and_capabilities(
    softphone_originate, profile, camera, global_video, source_video,
    kind, peer_video, camera_allowed, expected, video_codec,
):
    module = softphone_originate
    endpoint = PhoneEndpoint(
        endpoint_id='caller', name='Browser', kind=_EndpointKind.BROWSER,
        device_id='browser', extension='browser',
        availability=_Availability.AVAILABLE,
        capabilities={'audio', 'dtmf'} | ({'video'} if source_video else set()),
    )
    metadata = {'sip_profile': profile, 'sip_video_codec': video_codec if peer_video else '',
                'registered': True, 'capabilities': ['audio', 'dtmf'] + (['video'] if peer_video else [])}
    if kind:
        metadata['endpoint_kind'] = kind
        metadata['endpoint_id'] = 'destination'
    target = PhoneEndpoint(
        endpoint_id='destination', name='Door', kind=kind or _EndpointKind.SIP_ACCOUNT,
        availability=_Availability.AVAILABLE, device_id='peer',
        capabilities={'audio', 'dtmf'} | ({'video'} if peer_video else set()),
    )
    hass = SimpleNamespace(
        data={'voip_stack': {'endpoint_registry': SimpleNamespace(get=lambda _: target if kind else None)}},
        states=SimpleNamespace(get=lambda _: None),
    )
    entry = RosterEntry('door', name='Door', metadata=metadata, sip_uri='sip:door@192.0.2.10')
    route = sys.modules[f"{module.__package__}.router"].RouteDecision(
        action=_RouteAction.DIRECT, reason=None, entry=entry, sip_uri=entry.sip_uri)
    module.ha_router_decision = Mock(return_value=route)
    module._async_resolve_browser_destination = AsyncMock(return_value=(route, 'Door', None))
    module._get_transport_config = Mock(return_value=initialize_duration_config({
        'sip_port': 5060, 'sip_video': global_video, 'video_camera_send': camera_allowed,
    }))
    module.reserve_sip_video_media = Mock(return_value=(SimpleNamespace(ports=(40000, 40002)), object(), object()))
    captured = {}
    class OfferCaptured(Exception):
        pass
    def capture(**kwargs):
        captured.update(kwargs)
        raise OfferCaptured
    sys.modules[f'{module.__package__}.sip_client'].SipCallClient = capture
    with pytest.raises(OfferCaptured):
        asyncio.run(module.async_originate_browser_call(
            _call(hass, destination='Door', send_video=camera, receive_video=True),
            endpoint_id='caller', browser_endpoint=endpoint,
        ))
    if expected == 'audio_only':
        assert captured['video_formats'] == ()
        assert captured['local_video_rtp_port'] == 0
        module.reserve_sip_video_media.assert_not_called()
    else:
        fmt, = captured['video_formats']
        assert captured['local_video_rtp_port'] == 40002
        assert fmt.encoding == video_codec.upper()
        assert captured['video_direction'] == ('sendrecv' if expected == 'sendrecv_mode1' else 'recvonly')
        if video_codec == 'jpeg':
            assert fmt.payload_type == 26
        elif expected == 'recvonly_mode0':
            assert captured['video_direction'] == 'recvonly'
            assert fmt.packetization_mode == 0
            assert fmt.profile_level_id == '42001f'
            assert not fmt.level_asymmetry_allowed
        else:
            assert captured['video_direction'] == ('recvonly' if expected == 'recvonly_mode1' else 'sendrecv')
            assert fmt.packetization_mode == 1


@pytest.mark.parametrize("action,uri", [
    (_RouteAction.TRUNK, ""),
    (_RouteAction.DIRECT, "sip:441234567890@provider.example"),
])
def test_restricted_browser_rejects_trunk_before_call_start(softphone_originate, action, uri):
    module = softphone_originate
    hass = SimpleNamespace(data={"voip_stack": {}}, states=SimpleNamespace(get=lambda _: None))
    source = SimpleNamespace(endpoint_id="caller", device_id="browser", availability=_Availability.AVAILABLE)
    route = sys.modules[f"{module.__package__}.router"].RouteDecision(action=action, sip_uri=uri, entry=None, reason=None)
    module._get_transport_config = Mock(return_value=initialize_duration_config({"external_call_blocked_endpoints": ["caller"]}))
    sys.modules[f"{module.__package__}.config"].trunk_config = Mock(return_value={"trunk_server": "provider.example"})
    hass.runtime = SimpleNamespace(trunk_configs={}, trunk_config=sys.modules[f"{module.__package__}.config"].trunk_config(hass), sip=None)
    module.ha_router_decision = Mock(return_value=route)
    module._async_resolve_browser_destination = AsyncMock(return_value=(route, "441234567890", None))
    module._async_prepare_ha_outbound_call = AsyncMock()
    with pytest.raises(_ServiceValidationError) as caught:
        asyncio.run(module.async_originate_browser_call(
            _call(hass, destination="441234567890"), endpoint_id="caller", browser_endpoint=source,
        ))
    assert caught.value.translation_key == "external_calls_disabled"
    module._async_prepare_ha_outbound_call.assert_not_awaited()


@pytest.mark.parametrize("via_trunk", [False, True])
@pytest.mark.parametrize("audio_choice,expect_pcm", [("auto", False), ("standard", False), ("pcm", True)])
def test_static_dahua_contact_builds_full_offer_for_direct_and_trunk(
    softphone_originate, via_trunk, audio_choice, expect_pcm,
):
    """Real SDP generation proves persisted contact choices survive routing."""
    module = softphone_originate
    endpoint = SimpleNamespace(
        endpoint_id="caller", device_id="browser", sip_uri_user="browser",
        username="browser", policy=PhonePolicy(),
        availability=_Availability.AVAILABLE, supports=lambda _cap: True,
    )
    hass = SimpleNamespace(
        data={"voip_stack": {"sip_trunk": SimpleNamespace(ready=True)}},
        states=SimpleNamespace(get=lambda _: None),
    )
    metadata = {"sip_profile": "dahua", "dahua_audio": audio_choice}
    entry = SimpleNamespace(metadata=metadata, sip_uri="" if via_trunk else "sip:8001@192.0.2.10", display_name="Door")
    route = sys.modules[f"{module.__package__}.router"].RouteDecision(
        action=_RouteAction.TRUNK if via_trunk else _RouteAction.DIRECT,
        reason=None, entry=entry, sip_uri=entry.sip_uri, target="8001",
    )
    module.ha_router_decision = Mock(return_value=route)
    module._async_resolve_browser_destination = AsyncMock(return_value=(route, "8001", None))
    module._get_transport_config = Mock(return_value=initialize_duration_config({"sip_port": 5060, "sip_video": True, "video_camera_send": True}))
    sys.modules[f"{module.__package__}.config"].trunk_config = Mock(return_value={
        "trunk_server": "pbx.example.test", "trunk_port": 5060, "trunk_transport": "udp", "trunk_username": "ha",
    })
    module._trunk_enabled = Mock(return_value=True)
    module.reserve_sip_video_media = Mock(return_value=(SimpleNamespace(ports=(40000, 40002)), object(), object()))
    captured = {}

    class OfferCaptured(Exception):
        pass

    def capture(**kwargs):
        captured.update(kwargs)
        raise OfferCaptured

    sys.modules[f"{module.__package__}.sip_client"].SipCallClient = capture
    with pytest.raises(OfferCaptured):
        asyncio.run(module.async_originate_browser_call(
            _call(hass, destination="8001", send_video=False, receive_video=True), endpoint_id="caller", browser_endpoint=endpoint,
        ))
    assert captured["include_dahua_pcm"] is expect_pcm
    assert captured["supported_send_rtp_formats"]
    assert captured["supported_recv_rtp_formats"]
    assert any(fmt.sample_rate == 16000 and fmt.frame_ms == 20
               for fmt in captured["supported_send_formats"])
    assert captured["peer_user_agent"] == ""  # No fabricated registration/User-Agent.
    media = importlib.import_module(f"{module.__package__}.core.sdp")
    offer = media.build_offer_directional(
        captured["local_ip"], captured["local_ip"], captured["local_rtp_port"],
        captured["supported_send_formats"], captured["supported_recv_formats"],
        send_rtp_formats=captured["supported_send_rtp_formats"],
        recv_rtp_formats=captured["supported_recv_rtp_formats"],
        include_common_codecs=captured["include_common_codecs"],
        compatibility=legacy_pcm_compatibility(captured["include_dahua_pcm"]),
        video_port=captured["local_video_rtp_port"], video_formats=captured["video_formats"],
        video_direction=captured["video_direction"],
    )
    audio = media.offered_pcm_formats(offer, optional_mappings=legacy_pcm_compatibility(True).optional_mappings)
    assert any(fmt.encoding == "PCMU" for fmt in audio)
    assert any(fmt.encoding == "PCMA" for fmt in audio)
    assert any(fmt.encoding == "L16" and fmt.sample_rate == 16000 for fmt in audio)
    assert any(fmt.encoding == "PCM" for fmt in audio) is expect_pcm
    assert "a=ptime:20\r\n" in offer
    video = media.parse_video_sdp(offer)
    assert video["direction"] == "recvonly"
    assert "packetization-mode=0" in offer
    assert "profile-level-id=42001f" in offer


@pytest.mark.parametrize("allow_video", [True, False])
def test_trunk_video_reception_is_independent_from_camera_capture(softphone_originate, allow_video):
    module = softphone_originate
    endpoint = SimpleNamespace(
        endpoint_id="caller", device_id="browser", sip_uri_user="browser",
        username="browser", policy=PhonePolicy(),
        availability=_Availability.AVAILABLE, supports=lambda _cap: True,
    )
    hass = SimpleNamespace(
        data={"voip_stack": {"sip_trunk": SimpleNamespace(ready=True)}},
        states=SimpleNamespace(get=lambda _: None),
    )
    route = sys.modules[f"{module.__package__}.router"].RouteDecision(
        action=_RouteAction.TRUNK, reason=None, entry=None, sip_uri="", target="441234567890")
    module.ha_router_decision = Mock(return_value=route)
    module._async_resolve_browser_destination = AsyncMock(return_value=(route, route.target, None))
    module._get_transport_config = Mock(return_value=initialize_duration_config({"sip_port": 5060, "sip_video": True, "video_camera_send": True}))
    sys.modules[f"{module.__package__}.config"].trunk_config = Mock(return_value={"trunk_server": "pbx.example.test", "trunk_port": 5060, "trunk_transport": "udp", "trunk_username": "ha", "trunk_video_codecs": ["H264"] if allow_video else []})
    module._trunk_enabled = Mock(return_value=True)
    module.reserve_sip_video_media = Mock(return_value=(SimpleNamespace(ports=(40000, 40002)), object(), object()))
    captured = {}

    class OfferCaptured(Exception):
        pass

    def capture(**kwargs):
        captured.update(kwargs)
        raise OfferCaptured

    sys.modules[f"{module.__package__}.sip_client"].SipCallClient = capture
    with pytest.raises(OfferCaptured):
        asyncio.run(module.async_originate_browser_call(
            _call(hass, destination=route.target, send_video=False, receive_video=True), endpoint_id="caller", browser_endpoint=endpoint,
        ))
    assert bool(captured["video_formats"]) is allow_video
    assert captured["local_video_rtp_port"] == (40002 if allow_video else 0)
    assert captured["video_direction"] == ("recvonly" if allow_video else "inactive")
    assert captured["include_dahua_pcm"] is False
    assert captured["supported_send_rtp_formats"]
    assert captured["supported_recv_rtp_formats"]
    assert any(fmt.sample_rate == 16000 and fmt.frame_ms == 20
               for fmt in captured["supported_send_formats"])
    if not allow_video:
        module.reserve_sip_video_media.assert_not_called()


@pytest.mark.parametrize("action", [_RouteAction.ASSIST, _RouteAction.AUTOMATION, _RouteAction.VOICEMAIL, _RouteAction.PARKING])
def test_every_local_application_uses_configured_pbx_listener_without_phonebook_hack(softphone_originate, action):
    import importlib

    module = softphone_originate
    route = sys.modules[f"{module.__package__}.router"].RouteDecision(
        action, target="application", entry=SimpleNamespace(display_name="Application", metadata={}, sip_uri=""))
    hass = SimpleNamespace(data={"voip_stack": {}}, states=SimpleNamespace(get=lambda _: None))
    endpoint = SimpleNamespace(endpoint_id="caller", device_id="browser", sip_uri_user="browser",
                               availability=_Availability.AVAILABLE, supports=lambda _: False)
    module.ha_router_decision = Mock(return_value=route)
    module._async_resolve_browser_destination = AsyncMock(return_value=(route, route.target, None))
    module._get_transport_config = Mock(return_value=initialize_duration_config({"sip_port": 15060}))
    core = importlib.import_module(f"{module.__package__}.core.sip")
    original = core.parse_sip_uri
    class Resolved(Exception):
        pass
    def capture(value):
        assert value == "sip:application@127.0.0.1:15060"
        raise Resolved
    core.parse_sip_uri = capture
    try:
        with pytest.raises(Resolved):
            asyncio.run(module.async_originate_browser_call(
                _call(hass, destination="application"), endpoint_id="caller", browser_endpoint=endpoint,
            ))
    finally:
        core.parse_sip_uri = original
    module.ha_router_decision.assert_called_once_with(hass, "application", [], source_endpoint_id="caller", trunk_id="")
