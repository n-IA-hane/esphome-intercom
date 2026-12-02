#!/usr/bin/env python3
"""Conference mixer contract tests."""

from __future__ import annotations

import asyncio
from array import array
import importlib.util
import socket
import sys
import types
import unittest
from unittest.mock import patch
from pathlib import Path
from uuid import uuid4

import voluptuous as vol


ROOT = Path(__file__).resolve().parents[1]
PKG_NAME = "voip_stack_conference_test"
PKG_DIR = ROOT / "custom_components" / "voip_stack"
CORE_MODULES = {"rtp", "sdp", "sip"}


class _FakeUnauthorized(Exception):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args)
        self.details = kwargs


class _FakeServiceValidationError(ValueError):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args)
        self.details = kwargs


class _FakeContext:
    def __init__(self, id=None, user_id=None, parent_id=None):
        self.id = id or uuid4().hex
        self.user_id, self.parent_id = user_id, parent_id


def _install_ha_fakes() -> None:
    ha = sys.modules.get("homeassistant")
    if ha is None:
        ha = types.ModuleType("homeassistant")
        sys.modules["homeassistant"] = ha
    if not hasattr(ha, "__path__"):
        ha.__path__ = []

    components = sys.modules.setdefault("homeassistant.components", types.ModuleType("homeassistant.components"))
    if not hasattr(components, "__path__"):
        components.__path__ = []
    helpers = sys.modules.setdefault("homeassistant.helpers", types.ModuleType("homeassistant.helpers"))
    if not hasattr(helpers, "__path__"):
        helpers.__path__ = []
    core = sys.modules.setdefault("homeassistant.core", types.ModuleType("homeassistant.core"))
    exceptions = sys.modules.setdefault(
        "homeassistant.exceptions", types.ModuleType("homeassistant.exceptions")
    )
    config_entries = sys.modules.setdefault("homeassistant.config_entries", types.ModuleType("homeassistant.config_entries"))
    device_registry = sys.modules.setdefault("homeassistant.helpers.device_registry", types.ModuleType("homeassistant.helpers.device_registry"))
    entity_registry = sys.modules.setdefault("homeassistant.helpers.entity_registry", types.ModuleType("homeassistant.helpers.entity_registry"))
    websocket_api = sys.modules.setdefault("homeassistant.components.websocket_api", types.ModuleType("homeassistant.components.websocket_api"))
    sys.modules.setdefault("voluptuous", vol)

    core.HomeAssistant = getattr(core, "HomeAssistant", type("HomeAssistant", (), {}))
    core.Context = getattr(core, "Context", _FakeContext)
    core.ServiceCall = getattr(core, "ServiceCall", type("ServiceCall", (), {}))
    core.callback = getattr(core, "callback", lambda fn: fn)
    exceptions.Unauthorized = getattr(
        exceptions, "Unauthorized", _FakeUnauthorized
    )
    exceptions.UnknownUser = getattr(exceptions, "UnknownUser", _FakeUnauthorized)
    exceptions.ServiceValidationError = getattr(
        exceptions, "ServiceValidationError", _FakeServiceValidationError
    )
    exceptions.ConfigEntryError = getattr(exceptions, "ConfigEntryError", type("ConfigEntryError", (Exception,), {}))
    config_entries.ConfigEntry = getattr(config_entries, "ConfigEntry", type("ConfigEntry", (), {}))
    config_entries.ConfigSubentry = getattr(
        config_entries, "ConfigSubentry", type("ConfigSubentry", (), {})
    )
    device_registry.async_get = getattr(device_registry, "async_get", lambda _hass: None)
    entity_registry.async_get = getattr(entity_registry, "async_get", lambda _hass: None)
    websocket_api.async_register_command = getattr(websocket_api, "async_register_command", lambda *args, **kwargs: None)
    websocket_api.websocket_command = getattr(websocket_api, "websocket_command", lambda _schema: (lambda fn: fn))
    websocket_api.async_response = getattr(websocket_api, "async_response", lambda fn: fn)
    vol.Required = getattr(vol, "Required", lambda key: key)
    vol.Optional = getattr(vol, "Optional", lambda key, default=None: key)


def _load_module(name: str):
    _install_ha_fakes()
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
    path = PKG_DIR / ("core" if is_core else "") / f"{name}.py"
    spec = importlib.util.spec_from_file_location(full_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {full_name}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(full_name, None)
        raise
    return module


conference = _load_module("conference")
endpoint_lifecycle = _load_module("endpoint_lifecycle")


def _test_runtime_component(hass, key):
    runtime = getattr(hass, "runtime", None)
    sip = getattr(runtime, "sip", None)
    if sip is not None:
        component = sip.component(key)
        if component is not None:
            return component
    return hass.data.get("voip_stack", {}).get(key)


conference.conference_component = lambda hass: _test_runtime_component(
    hass, "conference_manager"
)
endpoint_lifecycle.conference_component = lambda hass: _test_runtime_component(
    hass, "conference_manager"
)
endpoint_lifecycle.sip_endpoint_manager = lambda hass: _test_runtime_component(
    hass, "sip_endpoint"
)
endpoint_registry_module = _load_module("endpoint_registry")
phone_endpoint = _load_module("phone_endpoint")
runtime_data_module = _load_module("runtime_data")
pbx_runtime_module = _load_module("pbx_runtime")
trunk_runtime = _load_module("trunk_runtime")
trunk_runtime.sip_trunk = lambda hass: _test_runtime_component(hass, "sip_trunk")
sip_listener = _load_module("sip_listener")
sip_client = _load_module("sip_client")
sdp = _load_module("sdp")
rtp = _load_module("rtp")
voip_sip = _load_module("sip")
const = _load_module("const")
audio_media_leg = _load_module("audio_media_leg")
media_leg = _load_module("media_leg")
local_call_media = _load_module("local_call_media")


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.contexts: list[object | None] = []

    def async_fire(self, event_type: str, event: dict, *, context=None) -> None:
        self.events.append((event_type, dict(event)))
        self.contexts.append(context)


class _FakeHass:
    def __init__(self, *, activate_calls: bool = True) -> None:
        self.loop = asyncio.get_running_loop()
        endpoints = endpoint_registry_module.EndpointRegistry()
        endpoints.register(
            phone_endpoint.PhoneEndpoint(
                endpoint_id="default",
                name="HA",
                kind=phone_endpoint.EndpointKind.BROWSER,
                device_id="ha-softphone",
                availability=phone_endpoint.EndpointAvailability.AVAILABLE,
            )
        )
        self.data: dict = {const.DOMAIN: {"transport_config": {"sip_port": 5060, "rtp_port": _free_rtp_base()}}}
        self.config = types.SimpleNamespace(location_name="HA")
        self.bus = _FakeBus()
        self.config_entries = types.SimpleNamespace(async_entries=lambda _domain: [])
        self.runtime = types.SimpleNamespace(
            transport_config=self.data[const.DOMAIN]["transport_config"],
            trunk_configs={}, default_trunk_id="",
            tasks=set(),
            calls=None,
            endpoints=endpoints,
            directory=None,
            preferred_phone_device_id="ha-softphone",
            ha_bindings=None,
            sip=None,
            shutdown_task=None,
            rtp_port_pool={},
            next_rtp_port=0,
            softphones={},
            softphone_presence={},
            sip_bridge_state={},
            media=types.SimpleNamespace(
                sessions_for=lambda _channel: {},
                owners_for=lambda _channel: {},
                identity_locks={},
                transcoder=None,
            ),
            call_artifacts=types.SimpleNamespace(
                named_task_count=lambda name: 0,
            ),
        )
        if activate_calls:
            endpoint_lifecycle.call_registry(self).activate()

    def async_create_task(self, coro):
        return asyncio.create_task(coro)

    def async_create_background_task(self, coro, name, eager_start=True):
        return asyncio.create_task(coro, name=name, eager_start=eager_start)


def _test_runtime(hass):
    return hass.runtime


runtime_data_module.require_runtime_data = _test_runtime
runtime_data_module.runtime_data = _test_runtime
endpoint_lifecycle.require_runtime_data = _test_runtime


def _free_rtp_base() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    finally:
        sock.close()
    base = max(10000, port - 2)
    return base if base % 2 == 0 else base - 1


def _frame(value: int) -> bytes:
    return array("h", [value] * (conference.CONFERENCE_FRAME_BYTES // 2)).tobytes()


def _first_sample(frame: bytes) -> int:
    pcm = array("h")
    pcm.frombytes(frame[:2])
    return pcm[0]


def _install_browser_endpoints(hass: _FakeHass, *endpoint_ids: str):
    registry = endpoint_registry_module.EndpointRegistry()
    for endpoint_id in endpoint_ids:
        registry.register(
            phone_endpoint.PhoneEndpoint(
                endpoint_id=endpoint_id,
                name=endpoint_id.title(),
                kind=phone_endpoint.EndpointKind.BROWSER,
                device_id=f"device-{endpoint_id}",
                availability=phone_endpoint.EndpointAvailability.AVAILABLE,
                capabilities={"audio", "video"},
            )
        )
    hass.runtime.endpoints = registry
    endpoint_lifecycle.call_registry(hass).bind_endpoint_registry(registry)
    return registry


def _browser_lease(media, *, client_id="test-document"):
    owner = _load_module("websocket_owner").MediaWebSocketOwner(client_id=client_id)
    return media.acquire_document(owner, is_current=lambda: True)


async def _wait_for_sample(lease, expected: int) -> bytes:
    async with asyncio.timeout(1.0):
        while True:
            frame = await lease.receive()
            if _first_sample(frame) == expected:
                return frame


async def _wait_call_cleanup(registry) -> None:
    sessions = tuple(registry.sessions.values())
    if sessions:
        await asyncio.gather(*(session.terminated.wait() for session in sessions))


class _MemoryDatagramTransport:
    """Only the socket boundary is synthetic in mixer scheduling tests."""

    def __init__(self) -> None:
        self.sent: list[tuple[bytes, tuple[str, int]]] = []
        self.closed = False

    def sendto(self, packet: bytes, address: tuple[str, int]) -> None:
        self.sent.append((packet, address))

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


def _add_sip_member(room, call_id, *, fmt=None, recv_formats=(),
                    direction="sendrecv", held=False, client=None,
                    lease=None, transport=None):
    """Attach the real media engine and call owner without starting a clock.

    Tests which exercise UDP use ``room.join``. These focused clock/cleanup
    cases retain the actual codecs, RTP admission, attachment and CallLeg
    lifetime while controlling only the datagram transport and mixer task.
    """
    fmt = fmt or sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    contract = local_call_media.LocalAudioContract(
        call_id=call_id, remote_rtp_host="127.0.0.1", remote_rtp_port=40000,
        source_host="127.0.0.1", send_format=fmt, recv_format=fmt,
        recv_formats=recv_formats, local_audio_direction=direction,
        remote_audio_connection_held=held,
    )
    stream = media_leg.MediaStream(40002, lease=lease)
    stream.rtp_transport = transport or _MemoryDatagramTransport()
    media = audio_media_leg.AudioMediaLeg(contract, stream)
    stream.prepare_consumer(media, media.receive_rtp, media.receive_rtcp).commit()
    session = room._admit_session(call_id)
    room._own_media(call_id, media, control=session.control, client=client)
    member = conference._ConferenceLeg(
        call_id=call_id, caller="Desk", role="manual", media=media, control=session.control,
    )
    member.attachment = media.connect_pcm(
        member, lambda pcm, _format: room._receive_pcm(member, pcm),
        pcm_format=conference.CONFERENCE_FORMAT,
        on_discontinuity=lambda: room._clear_input(member),
    )
    room.legs[call_id] = member
    return member


class ConferenceMixerTest(unittest.TestCase):
    def test_mix_frames_is_n_minus_one(self) -> None:
        out = conference.mix_frames([_frame(1000), _frame(2000), _frame(-500)])
        self.assertEqual([_first_sample(frame) for frame in out], [1500, 500, 3000])

    def test_mix_frames_scales_only_when_sum_exceeds_int16(self) -> None:
        out = conference.mix_frames([_frame(30000), _frame(30000), _frame(30000)])
        self.assertEqual([_first_sample(frame) for frame in out], [32767, 32767, 32767])

    def test_mix_frames_clips_two_participant_sum(self) -> None:
        out = conference.mix_frames([_frame(32767), _frame(-32768)])
        self.assertEqual([_first_sample(frame) for frame in out], [-32768, 32767])

    def test_mix_frames_single_talker_is_unity_gain(self) -> None:
        out = conference.mix_frames([_frame(30000), _frame(0), _frame(0)])
        self.assertEqual([_first_sample(frame) for frame in out], [0, 30000, 30000])

    def test_bad_length_is_silence(self) -> None:
        out = conference.mix_frames([_frame(1000), b""])
        self.assertEqual([_first_sample(frame) for frame in out], [0, 1000])


class ConferenceRuntimeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        registry = sys.modules["homeassistant.helpers.entity_registry"]
        self.enterContext(patch.object(registry, "async_get", return_value=types.SimpleNamespace(
            async_get_entity_id=lambda *_args: None)))
        self.enterContext(patch.object(sys.modules["homeassistant.helpers"], "entity_registry", registry, create=True))

    async def test_membership_occurrences_do_not_fail_a_live_browser_call(self) -> None:
        hass = _FakeHass()
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        call_id, _media = manager.start_ha_softphone("Conference")
        registry = endpoint_lifecycle.call_registry(hass)
        session = registry.get_session(call_id)
        try:
            occurrences = [payload for event_type, payload in hass.bus.events
                if event_type == const.CALL_EVENT and payload.get("event", "").startswith("conference_")]
            self.assertEqual([event["event"] for event in occurrences],
                ["conference_started", "conference_participant_joined"])
            self.assertTrue(all(event["type"] == event["event"] for event in occurrences))
            self.assertTrue(all(_load_module("automation_routing").automation_event_type(event)
                == "application_occurrence" for event in occurrences))
            self.assertTrue(all(event["state"] == "in_call" for event in occurrences))
            self.assertTrue(all(event["generation"] == session.generation for event in occurrences))
            self.assertTrue(session.live)
            self.assertFalse(session.event_context.terminal_summary_claimed)
            self.assertFalse(any(event_type == const.SIP_CALL_ENDED_EVENT for event_type, _ in hass.bus.events))
            self.assertFalse(any(payload.get("state") == "transport_unreachable"
                for _, payload in hass.bus.events))
        finally:
            await manager.close()
        ended = [payload for event_type, payload in hass.bus.events
            if event_type == const.CALL_EVENT and payload.get("event") == "conference_ended"]
        self.assertEqual(len(ended), 1)
        self.assertNotIn("state", ended[0])
        self.assertNotIn("call_id", ended[0])
        self.assertNotIn("terminal_reason", ended[0])
        self.assertEqual(_load_module("automation_routing").automation_event_type(ended[0]),
            "application_occurrence")

    async def test_lifecycle_publisher_rejects_application_labels_before_side_effects(self) -> None:
        hass = _FakeHass()
        registry = endpoint_lifecycle.call_registry(hass)
        session = registry.upsert("still-live", state="ringing", owner="router")
        events = _load_module("call_events")
        before = list(hass.bus.events)
        snapshot = session.committed_state
        for label in ("conference_participant_joined", "arbitrary_application_event"):
            with self.subTest(label=label), self.assertRaisesRegex(ValueError, "canonical"):
                events.fire_call_event(hass, {"call_id": session.call_id, "state": label}, "sip")
        self.assertEqual(hass.bus.events, before)
        self.assertIs(session.committed_state, snapshot)
        self.assertFalse(session.event_context.terminal_summary_claimed)
        await registry.request_termination(session.call_id,
            _load_module("endpoint_session").TerminationIntent(conference.TerminalReason.LOCAL_HANGUP))

    async def test_application_occurrence_reads_committed_leg_after_batch(self) -> None:
        hass = _FakeHass()
        registry = endpoint_lifecycle.call_registry(hass)
        session = registry.upsert("member", state="ringing", owner="router")
        registry.observe_leg(session.call_id, "browser:default", role="callee",
            endpoint_id="default", state="ringing", generation=session.generation)
        events = _load_module("call_events")
        before = len(hass.bus.events)
        policy = _load_module("phone_policy_runtime")
        with patch.object(policy, "apply_phone_policy_state") as apply_policy:
            with registry.state_operation():
                events.fire_call_occurrence(hass, "membership_changed", scope="application",
                    call_id=session.call_id, endpoint_id="default", details={"room": "Conference"})
                self.assertEqual(len(hass.bus.events), before)
                registry.observe_leg(session.call_id, "browser:default", role="callee",
                    endpoint_id="default", state="in_call", generation=session.generation)
            self.assertFalse(any(call.args[1].get("event") == "membership_changed"
                for call in apply_policy.call_args_list))
        published = [payload for event_type, payload in hass.bus.events[before:]
            if event_type == const.CALL_EVENT and payload.get("event") == "membership_changed"]
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]["state"], "in_call")
        self.assertEqual(published[0]["endpoint_id"], "default")
        self.assertEqual(published[0]["revision"], session.committed_state.revision)
        self.assertEqual(published[0]["sequence"], session.committed_state.sequence)
        self.assertFalse(session.event_context.terminal_summary_claimed)
        await registry.request_termination(session.call_id,
            _load_module("endpoint_session").TerminationIntent(conference.TerminalReason.LOCAL_HANGUP))

    @staticmethod
    def _invite(*, call_id: str = "source-call"):
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        return sip_listener.SipInvite(
            source_host="127.0.0.1",
            source_port=5060,
            request_uri=voip_sip.parse_sip_uri(
                "sip:Conference@127.0.0.1"
            ),
            caller_uri=voip_sip.parse_sip_uri("sip:Door@127.0.0.1"),
            target="Conference",
            caller="Door",
            call_id=call_id,
            cseq="1 INVITE",
            remote_sdp=b"",
            send_format=fmt,
            recv_format=fmt,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=45690,
        )

    async def test_conference_reservation_failure_rolls_back_prior_phone(self) -> None:
        hass = _FakeHass()
        endpoints = _install_browser_endpoints(hass, "kitchen", "hall")
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        original_reserve = manager._reserve_ha_call
        reservations = 0

        def fail_second_reservation(*args, **kwargs):
            nonlocal reservations
            reservations += 1
            if reservations == 2:
                raise RuntimeError("simulated reservation failure")
            return original_reserve(*args, **kwargs)

        manager._reserve_ha_call = fail_second_reservation
        with self.assertRaisesRegex(RuntimeError, "reservation failure"):
            await manager.join(
                self._invite(),
                types.SimpleNamespace(name="Conference", id="Conference"),
                ring_endpoint_ids=("kitchen", "hall"),
            )

        registry = endpoint_lifecycle.call_registry(hass)
        await _wait_call_cleanup(registry)
        self.assertFalse(manager.rooms)
        self.assertFalse(manager.ha_calls)
        self.assertFalse(registry.sessions)
        self.assertFalse(registry.endpoint_claims_snapshot())
        self.assertFalse(endpoints.require("kitchen").active_call_id)
        self.assertFalse(endpoints.require("hall").active_call_id)

    async def test_conference_state_publication_failure_releases_all_claims(self) -> None:
        hass = _FakeHass()
        endpoints = _install_browser_endpoints(hass, "kitchen", "hall")
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        room = conference.ConferenceRoom(
            hass,
            name="Conference",
            local_ip="127.0.0.1",
        )
        manager.rooms[room.name] = room
        original_publish = room._set_softphone_ringing
        publications = 0

        def fail_second_publication(*args, **kwargs):
            nonlocal publications
            publications += 1
            if publications == 2:
                raise RuntimeError("simulated state publication failure")
            return original_publish(*args, **kwargs)

        room._set_softphone_ringing = fail_second_publication
        with self.assertRaisesRegex(RuntimeError, "state publication failure"):
            manager.ring_ha_endpoints(
                "Conference",
                ("kitchen", "hall"),
                caller="Door",
            )

        registry = endpoint_lifecycle.call_registry(hass)
        await _wait_call_cleanup(registry)
        self.assertFalse(manager.ha_calls)
        self.assertFalse(registry.sessions)
        self.assertFalse(registry.endpoint_claims_snapshot())
        self.assertFalse(room._ha_softphone_announced)
        self.assertFalse(endpoints.require("kitchen").active_call_id)
        self.assertFalse(endpoints.require("hall").active_call_id)
        self.assertEqual(
            hass.runtime.softphones["kitchen"]["state"],
            "idle",
        )

    async def test_conference_leg_failure_does_not_leave_empty_room_or_claim(self) -> None:
        hass = _FakeHass()
        endpoints = _install_browser_endpoints(hass, "kitchen")
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        room = conference.ConferenceRoom(
            hass,
            name="Conference",
            local_ip="127.0.0.1",
        )
        manager.rooms[room.name] = room

        def fail_add(*args, **kwargs):
            raise RuntimeError("simulated HA leg failure")

        room.add_browser_leg = fail_add
        with self.assertRaisesRegex(RuntimeError, "HA leg failure"):
            manager.start_ha_softphone("Conference", endpoint_id="kitchen")

        registry = endpoint_lifecycle.call_registry(hass)
        await _wait_call_cleanup(registry)
        self.assertFalse(manager.rooms)
        self.assertFalse(manager.ha_calls)
        self.assertFalse(registry.sessions)
        self.assertFalse(registry.endpoint_claims_snapshot())
        self.assertFalse(endpoints.require("kitchen").active_call_id)

    async def test_dtx_silence_keeps_the_participant_until_dialog_termination(self) -> None:
        hass = _FakeHass()
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        media = room.add_browser_leg(call_id="silent", endpoint_id="default")
        output = _browser_lease(media)
        now = 1.0

        def clock():
            nonlocal now
            now += 11.0
            return now

        with patch.object(conference, "time", types.SimpleNamespace(monotonic=clock)):
            mixer = room._task
            try:
                for _ in range(3):
                    self.assertEqual(await asyncio.wait_for(output.receive(), .5), bytes(conference.CONFERENCE_FRAME_BYTES))
                self.assertGreater(now, 30)
                self.assertIn("silent", room.legs)
                self.assertFalse(room._closed)
            finally:
                mixer.cancel()
                await asyncio.gather(mixer, return_exceptions=True)
        await room.close(reason=conference.TerminalReason.COMPLETED)

    async def test_legacy_connection_hold_suppresses_conference_tx_and_keeps_clock(self) -> None:
        hass = _FakeHass()
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        transport = _MemoryDatagramTransport()
        leg = _add_sip_member(room, "held", fmt=fmt, held=True, transport=transport)
        leg.media.sender.timestamp = 100

        task = asyncio.create_task(room._mix_loop())
        await asyncio.sleep(0.03)
        room.legs.clear()
        await asyncio.wait_for(task, timeout=1)

        self.assertEqual(transport.sent, [])
        self.assertEqual(leg.tx_packets, 0)
        self.assertGreater(leg.tx_suppressed, 0)
        self.assertTrue(leg.connection_held)
        self.assertGreater(leg.media.sender.timestamp, 100)
        await room._dispose_leg(leg, reason=conference.TerminalReason.COMPLETED)

    async def test_mixer_advances_negotiated_rtp_clock_when_one_send_fails(
        self,
    ) -> None:
        hass = _FakeHass()
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        fmt = sdp.RtpPcmFormat(9, "G722", 8000, 1, 20)

        leg = _add_sip_member(room, "drop", fmt=fmt)
        leg.media.sender.timestamp = 100

        def fail_encode(_frame: bytes) -> bytes:
            # End the loop after this one mixer quantum.
            room.legs.clear()
            raise RuntimeError("simulated encoder failure")

        with patch.object(leg.media.encoder, "encode", side_effect=fail_encode):
            await room._mix_loop()

        self.assertEqual(leg.media.sender.timestamp, 100 + 160)
        self.assertEqual(leg.media.counters["tx_error"], 1)
        await room._dispose_leg(leg, reason=conference.TerminalReason.COMPLETED)

    async def test_leg_disposal_closes_client_even_when_terminate_fails(self) -> None:
        hass = _FakeHass()
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        calls: list[str] = []

        class Client:
            async def terminate(self) -> None:
                calls.append("terminate")
                raise RuntimeError("signaling path failed")

            async def close(self) -> None:
                calls.append("close")

        class Reservation:
            def __init__(self) -> None:
                self.released = False

            def release(self) -> None:
                self.released = True
                calls.append("release")

        leg = _add_sip_member(room, "outbound", client=Client(), lease=Reservation())

        await room._dispose_leg(leg, reason=conference.TerminalReason.LOCAL_HANGUP)

        self.assertEqual(calls, ["terminate", "close", "release"])

    async def test_inbound_cleanup_uses_the_dialog_owner_before_releasing_the_port(self) -> None:
        hass = _FakeHass(activate_calls=False)
        calls = []

        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")

        class Reservation:
            def __init__(self) -> None:
                self.released = False

            def release(self):
                self.released = True
                calls.append("release")

        test = self

        class Listener:
            async def async_send_bye(self, call_id):
                calls.append(f"signal:{call_id}")
                test.assertFalse(leg.media.closed)
                test.assertIsNone(leg.media.attachment)
                test.assertNotIn("release", calls)
                return True

        registry = endpoint_lifecycle.call_registry(hass)
        registry.attach_component("udp_listener", Listener())
        registry.activate()
        leg = _add_sip_member(room, "inbound", lease=Reservation())
        await room._dispose_leg(leg, reason=conference.TerminalReason.LOCAL_HANGUP)
        self.assertEqual(calls, ["signal:inbound", "release"])
        self.assertTrue(leg.media.closed)

    async def test_cancelled_room_close_finishes_client_and_releases_port(self) -> None:
        hass = _FakeHass()
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        terminate_entered = asyncio.Event()
        release_terminate = asyncio.Event()
        calls: list[str] = []

        class Client:
            async def terminate(self) -> None:
                calls.append("terminate")
                terminate_entered.set()
                await release_terminate.wait()

            async def close(self) -> None:
                calls.append("close")

        class Reservation:
            def __init__(self) -> None:
                self.released = False

            def release(self) -> None:
                self.released = True
                calls.append("release")

        class Transport(_MemoryDatagramTransport):
            def close(self) -> None:
                super().close()
                calls.append("transport")

        leg = _add_sip_member(room, "outbound", transport=Transport(),
            client=Client(), lease=Reservation())
        attachment = leg.attachment
        real_detach = audio_media_leg.AudioAttachment.detach

        def detach(current):
            if current is attachment and current.current:
                calls.append("detach")
            return real_detach(current)

        with patch.object(audio_media_leg.AudioAttachment, "detach", detach):
            close_task = asyncio.create_task(room.close(reason=conference.TerminalReason.LOCAL_HANGUP))
            try:
                await asyncio.wait_for(terminate_entered.wait(), timeout=1)
                self.assertEqual(calls, ["detach", "terminate"])
                self.assertFalse(leg.media.closed)
                self.assertFalse(attachment.current)
                close_task.cancel()
                await asyncio.sleep(0)
                close_task.cancel()
                await asyncio.sleep(0)
                self.assertFalse(close_task.done())
            finally:
                release_terminate.set()
            with self.assertRaises(asyncio.CancelledError):
                await close_task

        self.assertEqual(calls, ["detach", "terminate", "close", "transport", "release"])
        self.assertTrue(room._closed)
        self.assertFalse(room.legs)

    async def test_manager_rejects_new_rooms_while_close_is_in_progress(self) -> None:
        hass = _FakeHass()
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        room = conference.ConferenceRoom(
            hass,
            name="Existing",
            local_ip="127.0.0.1",
        )
        manager.rooms[room.name] = room
        terminate_entered = asyncio.Event()
        release_terminate = asyncio.Event()

        class Client:
            async def terminate(self) -> None:
                terminate_entered.set()
                await release_terminate.wait()

            async def close(self) -> None:
                return

        _add_sip_member(room, "existing", client=Client())

        close_task = asyncio.create_task(manager.close())
        await asyncio.wait_for(terminate_entered.wait(), timeout=1)
        self.assertIsNone(manager.start_ha_softphone("New"))
        self.assertNotIn("New", manager.rooms)
        release_terminate.set()
        await asyncio.wait_for(close_task, timeout=1)

        self.assertTrue(manager._closed)
        self.assertFalse(manager.rooms)

    async def test_empty_mixer_exits_while_last_leave_owns_close(self) -> None:
        hass = _FakeHass()
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        scheduled = asyncio.Event()
        finish_close = asyncio.Event()
        close = room._close

        async def delayed_close(**kwargs):
            # The last leave scheduled the closer but its body has not run.
            scheduled.set()
            await finish_close.wait()
            await close(**kwargs)

        async def final_mix_tick():
            await scheduled.wait()
            await room._mix_loop()

        with patch.object(room, "_close", delayed_close):
            mixer = room._task = asyncio.create_task(final_mix_tick())
            leave = asyncio.create_task(room.close(reason=conference.TerminalReason.LOCAL_HANGUP))
            try:
                done, _ = await asyncio.wait({mixer}, timeout=1)
                self.assertIn(mixer, done, "Mixer waited for the closer that must join it")
                mixer.result()
            finally:
                # On regression, unwind the barrier without hanging the test runner.
                if not mixer.done() and room._close_task:
                    room._close_task.cancel()
                finish_close.set()
                await asyncio.gather(leave, mixer, return_exceptions=True)
            self.assertTrue(room._closed)
            self.assertIsNone(room._task)

    async def test_room_that_closes_itself_is_removed_from_manager(self) -> None:
        hass = _FakeHass()
        manager = conference.conference_manager(hass, local_ip="127.0.0.1")
        room = conference.ConferenceRoom(hass, name="Transient", local_ip="127.0.0.1")
        manager.rooms[room.name] = room

        await room.close(reason=conference.TerminalReason.COMPLETED)

        self.assertNotIn(room.name, manager.rooms)

    async def test_manager_close_waits_for_mixer_and_terminates_client_legs(self) -> None:
        hass = _FakeHass()
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        manager.rooms[room.name] = room
        calls: list[str] = []

        class Client:
            async def terminate(self) -> None:
                calls.append("terminate")

            async def close(self) -> None:
                calls.append("close")

        class Reservation:
            def __init__(self) -> None:
                self.released = False

            def release(self) -> None:
                self.released = True
                calls.append("release")

        _add_sip_member(room, "outbound", client=Client(), lease=Reservation())
        mixer = asyncio.create_task(asyncio.Event().wait())
        room._task = mixer

        await manager.close()

        self.assertEqual(calls, ["terminate", "close", "release"])
        self.assertTrue(mixer.done())
        self.assertFalse(manager.rooms)

    async def test_endpoint_shutdown_closes_resources_before_clearing_registry(self) -> None:
        hass = _FakeHass(activate_calls=False)
        registry = endpoint_lifecycle.call_registry(hass)
        calls: list[str] = []

        class Relay:
            async def stop(self) -> None:
                calls.append("relay_stop")

        class Client:
            async def terminate(self) -> None:
                calls.append("client_terminate")

            async def close(self) -> None:
                calls.append("client_close")

        class Manager:
            async def close(self, *, reason: str = "local_hangup") -> None:
                calls.append(f"conference_{reason}")

        class Reservation:
            def __init__(self, name: str) -> None:
                self.name = name

            def release(self) -> None:
                calls.append(f"release_{self.name}")

        class VideoSocket:
            def close(self) -> None:
                calls.append("video_socket_close")

        class Endpoint:
            def send_final_response(self, call_id, status, reason, **kwargs):
                decline_reason = kwargs.get("decline_reason", "")
                calls.append(f"final_{call_id}_{status}_{decline_reason}")
                return call_id == "preanswered"

            def send_bye(self, call_id):
                if call_id not in {"call", "inbound"}:
                    return False
                calls.append(f"bye_{call_id}")
                return True

            async def stop(self) -> None:
                calls.append("endpoint_stop")

        watcher = asyncio.create_task(asyncio.Event().wait())
        runtime_task = endpoint_lifecycle.create_runtime_task(hass, asyncio.Event().wait())
        endpoint = Endpoint()
        manager = Manager()
        owner = registry
        owner.attach_component("conference_manager", manager, closer=manager.close)
        owner.attach_component("udp_listener", endpoint, closer=endpoint.stop)
        owner.activate()
        hass.runtime.sip = owner
        endpoint_lifecycle.sip_endpoint_manager = lambda _hass: endpoint
        registry.upsert("call", state="in_call")
        registry.upsert("inbound", state="in_call")
        registry.upsert("preanswered", state="ringing")
        registry.attach_relay("call", Relay())
        registry.attach_sip_client("call", "call", Client())
        registry.attach_client_watcher("call", watcher)
        self.assertIs(owner.client_watchers_snapshot().get("call"), watcher)
        registry.attach_media("inbound", {
            "rtp_reservation": Reservation("inbound"),
            "video_rtp_socket": VideoSocket(),
        })
        registry.attach_media("preanswered", {
            "rtp_reservation": Reservation("preanswered"),
        }, provisional=True)
        await endpoint_lifecycle.async_stop_sip_endpoint(hass)

        self.assertTrue(watcher.cancelled())
        self.assertTrue(runtime_task.cancelled())
        self.assertIn("conference_local_hangup", calls)
        self.assertIn("relay_stop", calls)
        self.assertIn("client_terminate", calls)
        self.assertIn("client_close", calls)
        self.assertIn("video_socket_close", calls)
        self.assertIn("release_inbound", calls)
        self.assertIn("release_preanswered", calls)
        self.assertEqual(calls[-1], "endpoint_stop")
        self.assertFalse(registry.sessions)
        self.assertFalse(registry.relays_snapshot())
        self.assertFalse(registry.sip_clients_snapshot())

    async def test_endpoint_shutdown_mapping_survives_until_cancel_safe_stop(self) -> None:
        hass = _FakeHass()

        class Endpoint:
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self.stopped = False

            def snapshot(self):
                return types.SimpleNamespace(
                    pending_call_ids=(),
                    active_call_ids=(),
                )

            async def stop(self) -> None:
                self.entered.set()
                await self.release.wait()
                self.stopped = True

        endpoint = Endpoint()
        owner = pbx_runtime_module.SipEndpointRuntime()
        owner.attach_component("udp_listener", endpoint, closer=endpoint.stop)
        owner.activate()
        hass.runtime.sip = owner
        endpoint_lifecycle.sip_endpoint_manager = lambda _hass: endpoint
        stopping = asyncio.create_task(
            endpoint_lifecycle.async_stop_sip_endpoint(hass)
        )
        await asyncio.wait_for(endpoint.entered.wait(), timeout=1)
        stopping.cancel()
        await asyncio.sleep(0)
        stopping.cancel()
        await asyncio.sleep(0)

        self.assertFalse(stopping.done())
        self.assertIs(hass.runtime.sip, owner)
        self.assertIs(owner.component("udp_listener"), endpoint)

        endpoint.release.set()
        with self.assertRaises(asyncio.CancelledError):
            await stopping

        self.assertTrue(endpoint.stopped)
        self.assertIsNone(hass.runtime.sip)

    async def test_trunk_shutdown_mapping_survives_until_cancel_safe_stop(self) -> None:
        hass = _FakeHass()

        class Trunk:
            def __init__(self) -> None:
                self.entered = asyncio.Event()
                self.release = asyncio.Event()
                self.stopped = False

            async def stop(self) -> None:
                self.entered.set()
                await self.release.wait()
                self.stopped = True

        trunk = Trunk()
        owner = pbx_runtime_module.SipEndpointRuntime()
        owner.attach_component("trunk", trunk, closer=trunk.stop)
        owner.activate()
        hass.runtime.sip = owner
        stopping = asyncio.create_task(trunk_runtime.async_stop_sip_trunk(hass))
        await asyncio.wait_for(trunk.entered.wait(), timeout=1)
        stopping.cancel()
        await asyncio.sleep(0)
        stopping.cancel()
        await asyncio.sleep(0)

        self.assertFalse(stopping.done())
        self.assertIs(owner.component("trunk"), trunk)

        trunk.release.set()
        with self.assertRaises(asyncio.CancelledError):
            await stopping

        self.assertTrue(trunk.stopped)
        self.assertIsNone(owner.component("trunk"))

    async def test_outbound_and_ha_legs_cannot_exceed_room_capacity(self) -> None:
        hass = _FakeHass()
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        room.legs.update({f"leg-{index}": object() for index in range(conference.MAX_CONFERENCE_LEGS)})

        class Reservation:
            def __init__(self) -> None:
                self.released = False

            def release(self) -> None:
                self.released = True

        reservation = Reservation()
        client = types.SimpleNamespace(dialog=object())
        added = await room.add_client_leg(
            call_id="overflow",
            caller="Overflow",
            client=client,
            port_reservation=reservation,
        )
        self.assertFalse(added)
        self.assertTrue(reservation.released)
        self.assertIsNone(
            room.add_browser_leg(
                call_id="conference:overflow",
                endpoint_id="default",
            )
        )

    async def test_remote_rtp_reaches_ha_softphone_participant(self) -> None:
        hass = _FakeHass()
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        invite = sip_listener.SipInvite(
            source_host="127.0.0.1",
            source_port=5060,
            request_uri=voip_sip.parse_sip_uri("sip:Conference@127.0.0.1"),
            caller_uri=voip_sip.parse_sip_uri("sip:Kitchen@127.0.0.1"),
            target="Conference",
            caller="Kitchen",
            call_id="call-1",
            cseq="1 INVITE",
            remote_sdp=(
                b"v=0\r\n"
                b"c=IN IP4 127.0.0.1\r\n"
                b"t=0 0\r\n"
                b"m=audio 45678 RTP/AVP 96\r\n"
                b"a=rtpmap:96 L16/16000/1\r\n"
                b"a=ptime:20\r\n"
                b"m=video 45680 RTP/AVP 102\r\n"
                b"a=rtpmap:102 H264/90000\r\n"
                b"a=fmtp:102 profile-level-id=42e01f;packetization-mode=1\r\n"
            ),
            send_format=fmt,
            recv_format=fmt,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=45678,
        )
        entry = types.SimpleNamespace(name="Conference", id="Conference")
        result = await manager.join(
            invite,
            entry,
            ring_endpoint_ids=("default",),
        )
        self.assertEqual(result.status, 200)
        self.assertIn("m=audio", result.answer_sdp)
        self.assertIn("m=video 0 RTP/AVP 102", result.answer_sdp)

        joined = manager.join_ha_softphone(
            "Conference",
            call_id=next(iter(manager.ha_calls)),
        )
        self.assertIsNotNone(joined)
        assert joined is not None
        softphone_call_id, media = joined
        output = _browser_lease(media)
        room = manager.rooms["Conference"]
        payload = _frame(1200)
        encoded = sip_client.RtpPayloadEncoder(fmt).encode(payload)
        room.legs["call-1"].media.stream.receive(
            rtp.build_packet(rtp.RtpPacket(payload_type=97, sequence=0, timestamp=0, ssrc=1, payload=encoded)),
            ("127.0.0.1", 46000),
        )
        room.legs["call-1"].media.stream.receive(
            rtp.build_packet(rtp.RtpPacket(payload_type=96, sequence=1, timestamp=0, ssrc=1, payload=encoded)),
            ("127.0.0.1", 46000),
        )
        self.assertEqual(room.legs["call-1"].media.remote_port, 46000)
        self.assertEqual(room.legs["call-1"].rx_packets, 1)
        heard = await asyncio.wait_for(output.receive(), timeout=1.0)
        self.assertEqual(_first_sample(heard), 1200)
        store = hass.runtime.softphones["default"]
        self.assertEqual(store["state"], "in_call")
        self.assertEqual(store["call_id"], softphone_call_id)

        await manager.leave_ha_softphone(
            "Conference",
            call_id=softphone_call_id,
        )
        await manager.leave_call("call-1", reason=conference.TerminalReason.REMOTE_HANGUP)
        self.assertNotIn("Conference", manager.rooms)
        pool = hass.runtime.rtp_port_pool
        self.assertFalse(pool["used"])

    async def test_preanswered_uas_joins_on_its_existing_codecs_and_udp_pair(self) -> None:
        hass = _FakeHass()
        registry = endpoint_lifecycle.call_registry(hass)
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        invite = sip_listener.SipInvite(source_host="127.0.0.1", source_port=5060,
            request_uri=voip_sip.parse_sip_uri("sip:Conference@127.0.0.1"),
            caller_uri=voip_sip.parse_sip_uri("sip:Kitchen@127.0.0.1"),
            target="Conference", caller="Kitchen", call_id="preanswered-member", cseq="1 INVITE",
            remote_sdp="", send_format=fmt, recv_format=fmt,
            remote_rtp_host="127.0.0.1", remote_rtp_port=peer.getsockname()[1])
        session = registry.upsert(invite.call_id, state="in_call", owner="bridge")
        session.answer_committed = True
        reservation = conference.RtpPortReservation.allocate(hass)
        owner = audio_media_leg.acquire_audio_leg(hass, invite, reservation.ports[0], reservation=reservation)
        room._own_media(invite.call_id, owner, control=session.control)
        reservation.release()
        heard_before = []
        previous = owner.connect_pcm("answered browser", lambda pcm, _fmt: heard_before.append(pcm))
        try:
            await owner.start()
            identity = (owner, owner.receiver, owner.encoder, owner.sender,
                owner.transport, owner.stream.rtcp_transport,
                owner.stream.rtp_socket.fileno(), owner.stream.rtcp_socket.fileno())
            ports = set(hass.runtime.rtp_port_pool["used"])
            packet = rtp.RtpPacket(96, 1, 320, 77, b"\x04\xb0" * 320)
            await hass.loop.sock_sendto(peer, rtp.build_packet(packet), ("127.0.0.1", owner.local_port))
            async with asyncio.timeout(1):
                while not heard_before:
                    await asyncio.sleep(0)
            result = await room.join(invite)
            self.assertEqual(result.status, 200)
            self.assertIn(f"m=audio {owner.local_port} ", result.answer_sdp)
            member = room.legs[invite.call_id]
            self.assertIs(member.media, owner)
            self.assertFalse(previous.current)
            self.assertEqual(identity, (member.media, owner.receiver, owner.encoder, owner.sender,
                owner.transport, owner.stream.rtcp_transport,
                owner.stream.rtp_socket.fileno(), owner.stream.rtcp_socket.fileno()))
            self.assertEqual(set(hass.runtime.rtp_port_pool["used"]), ports)
            self.assertEqual(owner.receiver.source_ssrc, 77)
            listener = _browser_lease(room.add_browser_leg(call_id="conference:listener", endpoint_id="default"))
            packet = rtp.RtpPacket(96, 2, 640, 77, b"\x04\xb0" * 320)
            await hass.loop.sock_sendto(peer, rtp.build_packet(packet), ("127.0.0.1", owner.local_port))
            await _wait_for_sample(listener, 1200)
            self.assertEqual(owner.counters["rtp_rx"], 2)
        finally:
            await room.close()
            await registry.shutdown()
            peer.close()
        self.assertTrue(owner.closed)
        self.assertFalse(hass.runtime.rtp_port_pool["used"])

    async def test_outgoing_member_uses_the_clients_already_bound_rtp_and_rtcp(self) -> None:
        hass = _FakeHass()
        registry = endpoint_lifecycle.call_registry(hass)
        room = conference.ConferenceRoom(hass, name="Conference", local_ip="127.0.0.1")
        reservation = conference.RtpPortReservation.allocate(hass)
        reservation.bind_audio_sockets()
        port = reservation.ports[0]
        client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="Conference",
            local_sip_port=5060, local_rtp_port=port, call_id="outgoing-member",
            media_reservation=reservation)
        client.audio_rtp_socket = reservation.take_audio_socket(port)
        client.audio_rtcp_socket = reservation.take_audio_socket(port + 1)
        data_socket, control_socket = client.audio_rtp_socket, client.audio_rtcp_socket
        descriptors = data_socket.fileno(), control_socket.fileno()
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        peer.bind(("127.0.0.1", 0))
        peer.setblocking(False)
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        client.dialog = sip_client.SipDialog(target="Desk", remote_host="127.0.0.1",
            remote_sip_port=5060, remote_rtp_host="127.0.0.1", remote_rtp_port=peer.getsockname()[1],
            local_rtp_port=port, call_id=client.dialog_ids.call_id,
            local_uri="sip:Conference@127.0.0.1", remote_uri="sip:Desk@127.0.0.1",
            send_format=fmt, recv_format=fmt)
        terminated = []
        async def terminate(timeout=1.5):
            terminated.append((data_socket.fileno(), control_socket.fileno(), client.audio_media.stream.quiesced))
            client.dialog = None
            return "terminated"
        client.terminate = terminate
        try:
            added = await room.add_client_leg(call_id=client.dialog_ids.call_id, caller="Desk",
                client=client, port_reservation=reservation)
            self.assertTrue(added)
            owner = room.legs[client.dialog_ids.call_id].media
            self.assertIs(owner, client.audio_media)
            self.assertIs(owner.stream.rtp_socket, data_socket)
            self.assertIs(owner.stream.rtcp_socket, control_socket)
            self.assertEqual((data_socket.fileno(), control_socket.fileno()), descriptors)
            self.assertTrue(reservation.released)
            self.assertEqual(set(hass.runtime.rtp_port_pool["used"]), {port})
            listener = _browser_lease(room.add_browser_leg(call_id="conference:listener", endpoint_id="default"))
            await hass.loop.sock_sendto(peer, rtp.build_packet(rtp.RtpPacket(96, 1, 320, 88,
                b"\x04\xb0" * 320)), ("127.0.0.1", port))
            await _wait_for_sample(listener, 1200)
            listener.send(_frame(-1800))
            async with asyncio.timeout(1):
                while True:
                    packet = rtp.parse_packet(await hass.loop.sock_recv(peer, 4096))
                    if packet.payload == b"\xf8\xf8" * 320:
                        break
            self.assertEqual(packet.ssrc, owner.sender.ssrc)
            self.assertIsNotNone(client.on_media_update)
        finally:
            await room.close()
            await registry.shutdown()
            await client.close()
            peer.close()
        self.assertEqual(terminated, [(*descriptors, True)])
        self.assertEqual((data_socket.fileno(), control_socket.fileno()), (-1, -1))
        self.assertFalse(hass.runtime.rtp_port_pool["used"])

    async def _assert_retired_member_cannot_resume(self, *, reuse_call_id: bool) -> None:
        """The real media start yields after answer, before membership commit."""
        hass = _FakeHass()
        registry = endpoint_lifecycle.call_registry(hass)
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        owner_call_id, _ = manager.start_ha_softphone("Conference")
        owner = registry.get_session(owner_call_id)
        room = manager.rooms["Conference"]
        reservation = conference.RtpPortReservation.allocate(hass)
        reservation.bind_audio_sockets()
        port = reservation.ports[0]
        client = sip_client.SipCallClient(local_ip="127.0.0.1", local_name="Conference",
            local_sip_port=5060, local_rtp_port=port, call_id="retired-member",
            media_reservation=reservation)
        client.audio_rtp_socket = reservation.take_audio_socket(port)
        client.audio_rtcp_socket = reservation.take_audio_socket(port + 1)
        sockets = client.audio_rtp_socket, client.audio_rtcp_socket
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        client.dialog = sip_client.SipDialog(target="Desk", remote_host="127.0.0.1",
            remote_sip_port=5060, remote_rtp_host="127.0.0.1", remote_rtp_port=45678,
            local_rtp_port=port, call_id=client.dialog_ids.call_id,
            local_uri="sip:Conference@127.0.0.1", remote_uri="sip:Desk@127.0.0.1",
            send_format=fmt, recv_format=fmt)
        async def terminate(timeout=1.5):
            client.dialog = None
            return "terminated"
        client.terminate = terminate
        original = registry.upsert(client.dialog_ids.call_id, state="calling", owner="bridge")
        registry.attach_sip_client(original.call_id, original.call_id, client,
            role="callee", state="calling")
        media_started = asyncio.Event()
        resume = asyncio.Event()
        start = audio_media_leg.AudioMediaLeg.start
        async def pause_before_commit(media, **kwargs):
            await start(media, **kwargs)
            media_started.set()
            await resume.wait()
        joining = None
        try:
            with patch.object(audio_media_leg.AudioMediaLeg, "start", pause_before_commit):
                joining = asyncio.create_task(manager.add_client_leg("Conference",
                    call_id=original.call_id, caller="Desk", client=client,
                    port_reservation=reservation, role="auto_invited"))
                await asyncio.wait_for(media_started.wait(), 1)
                await original.terminate(_load_module("endpoint_session").TerminationIntent(
                    conference.TerminalReason.LOCAL_HANGUP))
                self.assertIsNone(registry.get_session(original.call_id))
                successor = registry.upsert(original.call_id, state="ringing", owner="router") if reuse_call_id else None
                if successor is not None:
                    self.assertNotEqual(original.generation, successor.generation)
                with patch.object(registry, "upsert", wraps=registry.upsert) as late_admission:
                    resume.set()
                    result = (await asyncio.gather(joining, return_exceptions=True))[0]
                self.assertEqual(late_admission.call_count, 0,
                    "a resumed conference operation must never admit a new call generation")
                self.assertIs(registry.get_session(original.call_id), successor)
                if successor is not None:
                    self.assertTrue(successor.live, "stale cleanup must preserve the successor")
                    self.assertEqual(successor.state, "ringing")
                self.assertIs(result, False)
                self.assertTrue(owner.live)
                self.assertFalse(room._closed)
                self.assertEqual(set(room.legs), {owner_call_id})
                self.assertTrue(client.audio_media.closed)
                self.assertEqual(tuple(sock.fileno() for sock in sockets), (-1, -1))
                self.assertFalse(hass.runtime.rtp_port_pool["used"])
        finally:
            resume.set()
            if joining is not None:
                await asyncio.gather(joining, return_exceptions=True)
            await manager.close()
            await registry.shutdown()
            await client.close()
            reservation.release()

    async def test_terminated_outgoing_member_is_not_readmitted_after_media_wait(self) -> None:
        await self._assert_retired_member_cannot_resume(reuse_call_id=False)

    async def test_old_member_media_completion_does_not_close_reused_call_id(self) -> None:
        await self._assert_retired_member_cannot_resume(reuse_call_id=True)

    async def test_retired_membership_cleanup_cannot_close_or_report_on_successor(self) -> None:
        hass = _FakeHass()
        registry = endpoint_lifecycle.call_registry(hass)
        room = conference.ConferenceRoom(hass, name="Old room", local_ip="127.0.0.1")
        room.add_browser_leg(call_id="member", endpoint_id="default")
        original = room.legs["member"].session
        await original.terminate(_load_module("endpoint_session").TerminationIntent(
            conference.TerminalReason.LOCAL_HANGUP))
        successor = registry.upsert("member", state="ringing", owner="router")
        marker = len(hass.bus.events)
        try:
            self.assertTrue(await room.leave("member", reason=conference.TerminalReason.REMOTE_HANGUP))
            self.assertIs(registry.get_session("member"), successor)
            self.assertTrue(successor.live)
            self.assertFalse(any(payload.get("call_id") == "member"
                for _event_type, payload in hass.bus.events[marker:]),
                "the retired room cannot publish member events against a reused Call-ID")
        finally:
            await room.close()
            await registry.shutdown()

    async def test_multiple_browser_phones_ring_join_and_leave_independently(self) -> None:
        hass = _FakeHass()
        endpoints = _install_browser_endpoints(hass, "kitchen", "hall")
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        invite = sip_listener.SipInvite(
            source_host="127.0.0.1",
            source_port=5060,
            request_uri=voip_sip.parse_sip_uri("sip:Conference@127.0.0.1"),
            caller_uri=voip_sip.parse_sip_uri("sip:Door@127.0.0.1"),
            target="Conference",
            caller="Door",
            call_id="source-call",
            cseq="1 INVITE",
            remote_sdp=b"",
            send_format=fmt,
            recv_format=fmt,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=45690,
        )
        result = await manager.join(
            invite,
            types.SimpleNamespace(name="Conference", id="Conference"),
            ring_endpoint_ids=("kitchen", "hall"),
        )
        self.assertEqual(result.status, 200)

        calls_by_endpoint = {
            endpoint_id: call_id
            for call_id, (_room, endpoint_id) in manager.ha_calls.items()
        }
        self.assertEqual(set(calls_by_endpoint), {"kitchen", "hall"})
        self.assertNotEqual(calls_by_endpoint["kitchen"], calls_by_endpoint["hall"])
        self.assertEqual(
            hass.runtime.softphones["kitchen"]["state"],
            "ringing",
        )
        self.assertEqual(
            hass.runtime.softphones["hall"]["state"],
            "ringing",
        )

        kitchen_join = manager.join_ha_softphone(
            "Conference",
            endpoint_id="kitchen",
            call_id=calls_by_endpoint["kitchen"],
        )
        hall_join = manager.join_ha_softphone(
            "Conference",
            endpoint_id="hall",
            call_id=calls_by_endpoint["hall"],
        )
        self.assertIsNotNone(kitchen_join)
        self.assertIsNotNone(hall_join)
        assert kitchen_join is not None and hall_join is not None
        _kitchen_call_id, kitchen_media = kitchen_join
        hall_call_id, hall_media = hall_join
        kitchen_lease = _browser_lease(kitchen_media, client_id="kitchen-document")
        hall_lease = _browser_lease(hall_media, client_id="hall-document")

        kitchen_lease.send(_frame(1400))
        heard = await _wait_for_sample(hall_lease, 1400)
        self.assertEqual(_first_sample(heard), 1400)
        # N-1 mixing never loops a participant's own microphone back to it.
        own_mix = await asyncio.wait_for(kitchen_lease.receive(), timeout=1.0)
        self.assertEqual(_first_sample(own_mix), 0)

        await manager.leave_ha_softphone(
            "Conference",
            call_id=calls_by_endpoint["kitchen"],
        )
        self.assertFalse(endpoints.require("kitchen").active_call_id)
        self.assertEqual(endpoints.require("hall").active_call_id, hall_call_id)
        self.assertIn("source-call", manager.rooms["Conference"].legs)
        self.assertIn(hall_call_id, manager.rooms["Conference"].legs)

        await manager.leave_call("source-call", reason=conference.TerminalReason.REMOTE_HANGUP)
        self.assertIn("Conference", manager.rooms)
        await manager.leave_ha_softphone("Conference", call_id=hall_call_id)
        self.assertFalse(endpoints.require("hall").active_call_id)
        self.assertNotIn("Conference", manager.rooms)

    async def test_one_browser_declining_conference_does_not_cancel_other_phone(self) -> None:
        hass = _FakeHass()
        endpoints = _install_browser_endpoints(hass, "kitchen", "hall")
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        room = conference.ConferenceRoom(
            hass,
            name="Conference",
            local_ip="127.0.0.1",
        )
        manager.rooms[room.name] = room
        call_ids = manager.ring_ha_endpoints(
            "Conference",
            ("kitchen", "hall"),
            caller="Door",
        )
        calls_by_endpoint = {
            manager.ha_calls[call_id][1]: call_id for call_id in call_ids
        }

        declined = await manager.decline_ha_softphone(
            calls_by_endpoint["kitchen"],
            "kitchen",
        )
        self.assertTrue(declined)
        self.assertFalse(endpoints.require("kitchen").active_call_id)
        self.assertEqual(
            endpoints.require("hall").active_call_id,
            calls_by_endpoint["hall"],
        )
        self.assertEqual(
            hass.runtime.softphones["hall"]["state"],
            "ringing",
        )

        joined = manager.join_ha_softphone(
            "Conference",
            endpoint_id="hall",
            call_id=calls_by_endpoint["hall"],
        )
        self.assertIsNotNone(joined)
        await manager.leave_ha_softphone(
            "Conference",
            call_id=calls_by_endpoint["hall"],
        )

    async def test_conference_join_does_not_ring_ha_without_ring_flag(self) -> None:
        hass = _FakeHass()
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        invite = sip_listener.SipInvite(
            source_host="127.0.0.1",
            source_port=5060,
            request_uri=voip_sip.parse_sip_uri("sip:Conference@127.0.0.1"),
            caller_uri=voip_sip.parse_sip_uri("sip:Kitchen@127.0.0.1"),
            target="Conference",
            caller="Kitchen",
            call_id="call-2",
            cseq="1 INVITE",
            remote_sdp=b"",
            send_format=fmt,
            recv_format=fmt,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=45679,
        )
        entry = types.SimpleNamespace(name="Conference", id="Conference")
        result = await manager.join(invite, entry)
        self.assertEqual(result.status, 200)
        self.assertNotIn("ha_softphone", hass.data[const.DOMAIN])
        await manager.leave_call("call-2", reason=conference.TerminalReason.REMOTE_HANGUP)

    async def test_ha_softphone_can_start_empty_conference_and_leave_without_closing_peers(self) -> None:
        hass = _FakeHass()
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        started = manager.start_ha_softphone("Conference")
        self.assertIsNotNone(started)
        assert started is not None
        softphone_call_id, _queue = started
        room = manager.rooms["Conference"]
        self.assertIn(softphone_call_id, room.legs)
        self.assertEqual(room.legs[softphone_call_id].role, "ha")

        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        invite = sip_listener.SipInvite(
            source_host="127.0.0.1",
            source_port=5060,
            request_uri=voip_sip.parse_sip_uri("sip:Conference@127.0.0.1"),
            caller_uri=voip_sip.parse_sip_uri("sip:Kitchen@127.0.0.1"),
            target="Conference",
            caller="Kitchen",
            call_id="call-3",
            cseq="1 INVITE",
            remote_sdp=b"",
            send_format=fmt,
            recv_format=fmt,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=45680,
        )
        result = await manager.join(invite, types.SimpleNamespace(name="Conference", id="Conference"))
        self.assertEqual(result.status, 200)
        self.assertIn("call-3", room.legs)

        await manager.leave_ha_softphone(
            "Conference",
            call_id=softphone_call_id,
        )
        self.assertNotIn(softphone_call_id, manager.ha_calls)
        self.assertNotIn(softphone_call_id, room.legs)
        self.assertIn("call-3", room.legs)

        await manager.leave_call("call-3", reason=conference.TerminalReason.REMOTE_HANGUP)
        self.assertNotIn("Conference", manager.rooms)

        rejoined = manager.start_ha_softphone("Conference")
        self.assertIsNotNone(rejoined)
        assert rejoined is not None
        rejoined_call_id, _queue = rejoined
        self.assertNotEqual(rejoined_call_id, softphone_call_id)
        self.assertTrue(rejoined_call_id.startswith("conference:"))
        registry = endpoint_lifecycle.call_registry(hass)
        self.assertFalse(registry.is_terminated(rejoined_call_id))
        self.assertEqual(registry.sessions[rejoined_call_id].state, "in_call")

        await manager.leave_ha_softphone(
            "Conference",
            call_id=rejoined_call_id,
        )
        self.assertNotIn("Conference", manager.rooms)

    async def test_creator_leaving_does_not_close_room_with_remaining_participants(self) -> None:
        hass = _FakeHass()
        manager = conference.ConferenceManager(hass, local_ip="127.0.0.1")
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        entry = types.SimpleNamespace(name="Conference", id="Conference")

        first = sip_listener.SipInvite(
            source_host="127.0.0.1",
            source_port=5060,
            request_uri=voip_sip.parse_sip_uri("sip:Conference@127.0.0.1"),
            caller_uri=voip_sip.parse_sip_uri("sip:Kitchen@127.0.0.1"),
            target="Conference",
            caller="Kitchen",
            call_id="owner-call",
            cseq="1 INVITE",
            remote_sdp=b"",
            send_format=fmt,
            recv_format=fmt,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=45681,
        )
        second = sip_listener.SipInvite(
            source_host="127.0.0.1",
            source_port=5060,
            request_uri=voip_sip.parse_sip_uri("sip:Conference@127.0.0.1"),
            caller_uri=voip_sip.parse_sip_uri("sip:Hall@127.0.0.1"),
            target="Conference",
            caller="Hall",
            call_id="second-call",
            cseq="1 INVITE",
            remote_sdp=b"",
            send_format=fmt,
            recv_format=fmt,
            remote_rtp_host="127.0.0.1",
            remote_rtp_port=45682,
        )

        self.assertEqual((await manager.join(first, entry)).status, 200)
        self.assertEqual((await manager.join(second, entry)).status, 200)
        room = manager.rooms["Conference"]
        self.assertEqual(set(room.legs), {"owner-call", "second-call"})

        await manager.leave_call("owner-call", reason=conference.TerminalReason.REMOTE_HANGUP)
        self.assertIn("Conference", manager.rooms)
        self.assertEqual(set(room.legs), {"second-call"})
        self.assertFalse(room._closed)

        await manager.leave_call("second-call", reason=conference.TerminalReason.REMOTE_HANGUP)
        self.assertNotIn("Conference", manager.rooms)
        pool = hass.runtime.rtp_port_pool
        self.assertFalse(pool["used"])


    async def test_browser_burst_uses_one_room_clock_and_stale_attachment_cannot_leak_fifo(self):
        hass = _FakeHass()
        _install_browser_endpoints(hass, "source", "listener")
        room = conference.ConferenceRoom(hass, name="Clock room", local_ip="127.0.0.1")
        permits, scheduled = asyncio.Queue(), asyncio.Queue()
        now = 0.0

        async def tick(delay):
            nonlocal now
            scheduled.put_nowait(delay)
            await permits.get()
            now += delay

        clock_asyncio = types.SimpleNamespace(**vars(asyncio))
        clock_asyncio.sleep = tick
        with patch.object(conference, "asyncio", clock_asyncio), patch.object(
                conference, "time", types.SimpleNamespace(monotonic=lambda: now)):
            source = _browser_lease(room.add_browser_leg(call_id="source", endpoint_id="source"))
            listener = _browser_lease(room.add_browser_leg(call_id="listener", endpoint_id="listener"))
            mixer = room._task
            try:
                for value in range(1, 11):
                    source.send(_frame(value * 100))
                self.assertTrue(listener.frames.empty())
                self.assertEqual(len(room.legs["source"].in_fifo), 3)
                self.assertEqual(await asyncio.wait_for(scheduled.get(), 1), 0)
                permits.put_nowait(None)
                self.assertEqual(await asyncio.wait_for(listener.receive(), 1), _frame(800))
                self.assertEqual(await asyncio.wait_for(source.receive(), 1), _frame(0))
                self.assertAlmostEqual(await asyncio.wait_for(scheduled.get(), 1), .02)
                self.assertTrue(listener.frames.empty())
                # A subsequent destination commits on the permanent transport.
                # The old room membership has not yet been removed, but cannot
                # mix the two old queued frames or consume new microphone data.
                received = []
                replacement = source.port.prepare_consumer("next application",
                    on_pcm=lambda data, _fmt: received.append(data)).commit()
                source.send(_frame(777))
                permits.put_nowait(None)
                self.assertEqual(await asyncio.wait_for(listener.receive(), 1), _frame(0))
                self.assertTrue(source.frames.empty())
                self.assertEqual(received, [_frame(777)])
                self.assertTrue(replacement.current)
                self.assertIs(room._task, mixer)
                self.assertEqual(room.legs["source"].in_fifo, [])
                self.assertAlmostEqual(await asyncio.wait_for(scheduled.get(), 1), .02)
            finally:
                await room.close(reason=conference.TerminalReason.COMPLETED)

    async def test_failed_pcm_member_replacement_restores_attachment_membership_and_clock(self):
        hass = _FakeHass()
        room = conference.ConferenceRoom(hass, name="Rollback room", local_ip="127.0.0.1")
        port = room.add_browser_leg(call_id="member", endpoint_id="default")
        lease = _browser_lease(port)
        member, mixer, attachment = room.legs["member"], room._task, port.attachment
        replacement = conference._ConferenceLeg(call_id="member", caller="HA", role="ha",
            endpoint_id="default", media=port, control=member.control)
        try:
            with patch.object(port, "flush_pending", side_effect=RuntimeError("flush failed")):
                with self.assertRaisesRegex(RuntimeError, "flush failed"):
                    room._connect_member(replacement)
            self.assertIs(room.legs["member"], member)
            self.assertIs(port.attachment, attachment)
            self.assertTrue(attachment.current)
            self.assertIs(room._task, mixer)
            self.assertTrue(lease.current)
            self.assertTrue(lease.send(_frame(42)))
            self.assertEqual(member.in_fifo, [_frame(42)])
            session = endpoint_lifecycle.call_registry(hass).get_session("member")
            self.assertIs(session.browser_participant("default").frame_transport, port)
            self.assertTrue(session.live)
        finally:
            await room.close(reason=conference.TerminalReason.COMPLETED)

    async def test_cn_period_uses_existing_mix_ticks_and_stops_when_primary_returns(self):
        primary = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
        cn = sdp.RtpPcmFormat(13, "CN", 8000, 1, 20)
        room = conference.ConferenceRoom(_FakeHass(), name="CN room", local_ip="127.0.0.1")
        source = _add_sip_member(room, "source", fmt=primary,
            recv_formats=(primary, cn), direction="recvonly")
        receiver = source.media.receiver
        media = room.add_browser_leg(call_id="listener", endpoint_id="default")
        output = _browser_lease(media)
        sid = rtp.build_packet(rtp.RtpPacket(13, 1, 0, 55, bytes([40])))
        source.media.stream.receive(sid, ("127.0.0.1", 40000))
        try:
            frames = [await asyncio.wait_for(output.receive(), .5) for _ in range(4)]
            self.assertTrue(all(len(frame) == conference.CONFERENCE_FRAME_BYTES and any(frame) for frame in frames))
            self.assertTrue(receiver.comfort_noise_active)
            self.assertIn("source", room.legs)
            voice = rtp.build_packet(rtp.RtpPacket(0, 2, 160, 55, bytes([255]) * 160))
            source.media.stream.receive(voice, ("127.0.0.1", 40000))
            resumed = [await asyncio.wait_for(output.receive(), .5) for _ in range(5)]
            self.assertFalse(receiver.comfort_noise_active)
            self.assertEqual(resumed[-2:], [bytes(conference.CONFERENCE_FRAME_BYTES)] * 2)
        finally:
            await room.close(reason=conference.TerminalReason.COMPLETED)
        self.assertFalse(receiver.comfort_noise_active)


if __name__ == "__main__":
    unittest.main()
