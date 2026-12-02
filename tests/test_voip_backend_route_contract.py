#!/usr/bin/env python3
"""Static backend contracts for SIP route handling."""

from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.architecture
BACKEND = ROOT / "custom_components" / "voip_stack" / "endpoint_runtime.py"
MEDIA_RENEGOTIATION = (
    ROOT / "custom_components" / "voip_stack" / "media_renegotiation.py"
)
INIT = ROOT / "custom_components" / "voip_stack" / "__init__.py"
AUDIO_WS = ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
CARD_JS = ROOT / "custom_components" / "voip_stack" / "frontend" / "voip-stack-card.js"
ENDPOINT_ROUTING = ROOT / "custom_components" / "voip_stack" / "endpoint_routing.py"
ENDPOINT_DIALING = ROOT / "custom_components" / "voip_stack" / "endpoint_dialing.py"
SIP_BRIDGE = ROOT / "custom_components" / "voip_stack" / "sip_bridge.py"
SENSOR = ROOT / "custom_components" / "voip_stack" / "sensor.py"
PEER_SNAPSHOT = ROOT / "custom_components" / "voip_stack" / "peer_snapshot.py"
SERVICES = ROOT / "custom_components" / "voip_stack" / "services.py"
WEBSOCKET_API = ROOT / "custom_components" / "voip_stack" / "websocket_api.py"
BROWSER_PHONE_DATA = WEBSOCKET_API.with_name("browser_phone_data.py")
BROWSER_PHONE_PROJECTION = WEBSOCKET_API.with_name("browser_phone_projection.py")
BROWSER_PHONE_RUNTIME = WEBSOCKET_API.with_name("browser_phone_runtime.py")
PHONE_INVENTORY = WEBSOCKET_API.with_name("esphome_phone_inventory.py")
BROWSER_PHONE_IMPLEMENTATION = (WEBSOCKET_API, BROWSER_PHONE_DATA,
                                BROWSER_PHONE_PROJECTION, BROWSER_PHONE_RUNTIME, PHONE_INVENTORY)
ACCOUNT_SERVICES = ROOT / "custom_components" / "voip_stack" / "account_services.py"
SERVICES_YAML = ROOT / "custom_components" / "voip_stack" / "services.yaml"
ICONS_JSON = ROOT / "custom_components" / "voip_stack" / "icons.json"
CONFIG_FLOW = ROOT / "custom_components" / "voip_stack" / "config_flow.py"
STRINGS_JSON = ROOT / "custom_components" / "voip_stack" / "strings.json"
AUTOMATION_ROUTING = ROOT / "custom_components" / "voip_stack" / "automation_routing.py"
ASSIST_ENDPOINT = ROOT / "custom_components" / "voip_stack" / "assist_endpoint.py"
ENDPOINT_TERMINATION = (
    ROOT / "custom_components" / "voip_stack" / "endpoint_termination.py"
)
SERVICE_ENDPOINTS = ROOT / "custom_components" / "voip_stack" / "service_endpoints.py"
ESPHOME_ACTIONS = ROOT / "custom_components" / "voip_stack" / "esphome_actions.py"
SOFTPHONE_COMMANDS = ROOT / "custom_components" / "voip_stack" / "softphone_commands.py"
SOFTPHONE_TERMINATION = (
    ROOT / "custom_components" / "voip_stack" / "softphone_termination.py"
)
SOFTPHONE_ANSWER = ROOT / "custom_components" / "voip_stack" / "softphone_answer.py"
SOFTPHONE_ORIGINATE = (
    ROOT / "custom_components" / "voip_stack" / "softphone_originate.py"
)
OUTBOUND_ATTEMPTS = ROOT / "custom_components" / "voip_stack" / "outbound_attempts.py"
OUTBOUND_BRIDGE_COMMIT = (
    ROOT / "custom_components" / "voip_stack" / "outbound_bridge_commit.py"
)
DTMF_EVENTS = ROOT / "custom_components" / "voip_stack" / "dtmf_events.py"
CONFIG_ENTRY_RUNTIME = (
    ROOT / "custom_components" / "voip_stack" / "config_entry_runtime.py"
)
PBX_ROUTING = ROOT / "custom_components" / "voip_stack" / "pbx_routing.py"
TRUNK_ROUTING = ROOT / "custom_components" / "voip_stack" / "trunk_routing.py"
CALL_FORWARDER = ROOT / "custom_components" / "voip_stack" / "call_forwarder.py"
GROUP_CANDIDATES = ROOT / "custom_components" / "voip_stack" / "group_candidates.py"
RING_GROUP_ORCHESTRATOR = (
    ROOT / "custom_components" / "voip_stack" / "ring_group_orchestrator.py"
)
RING_GROUP_FORK = ROOT / "custom_components" / "voip_stack" / "ring_group_fork.py"
CONFERENCE_RINGING = ROOT / "custom_components" / "voip_stack" / "conference_ringing.py"
CONFERENCE = ROOT / "custom_components" / "voip_stack" / "conference.py"
INVITE_ROUTER = ROOT / "custom_components" / "voip_stack" / "invite_router.py"
INBOUND_SOFTPHONE = (
    ROOT / "custom_components" / "voip_stack" / "inbound_routing" / "softphone.py"
)
INBOUND_BRIDGE = (
    ROOT / "custom_components" / "voip_stack" / "inbound_routing" / "bridge.py"
)
INBOUND_LOCAL = (
    ROOT / "custom_components" / "voip_stack" / "inbound_routing" / "local.py"
)
INBOUND_AUTOMATION = (
    ROOT / "custom_components" / "voip_stack" / "inbound_routing" / "automation.py"
)
INBOUND_TARGETS = (
    ROOT / "custom_components" / "voip_stack" / "inbound_routing" / "targets.py"
)
ROUTING_AUTOMATION = ROOT / "custom_components" / "voip_stack" / "routing_automation.py"
CALL_PRESENTATION = ROOT / "custom_components" / "voip_stack" / "call_presentation.py"
ENDPOINT_ADMISSION = ROOT / "custom_components" / "voip_stack" / "endpoint_admission.py"


def _owner_source(path: Path, name: str) -> str:
    """Read the actual function or immutable field table from its owner."""
    source = path.read_text()
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == name:
            return ast.get_source_segment(source, node)
        if isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id == name
                                               for target in node.targets):
            return ast.get_source_segment(source, node)
    raise AssertionError(f"{name} is not defined in {path.name}")


def _projection_case(*, state="ringing", caller="Door", callee="Desk", **metadata):
    """Use the production session/participant graph for pure renderer contracts."""
    from tests.voip_phase1_support import _load_intercom_module

    presentation = _load_intercom_module("call_presentation")
    registry = _load_intercom_module("pbx_runtime").SipEndpointRuntime(allow_dark_sessions=True)
    endpoints = _load_intercom_module("endpoint_registry").EndpointRegistry()
    phone_type = _load_intercom_module("phone_endpoint").PhoneEndpoint
    endpoints.register(phone_type(endpoint_id="receiver", name="Desk", kind="browser",
        availability="available", capabilities={"audio", "video"}))
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert("route-contract", state=state, owner="router",
        caller=caller, callee=callee, **metadata)
    registry.claim_endpoint(session.call_id, "receiver", role="destination")
    registry.observe_leg(session.call_id, "browser:receiver", role="ha_softphone",
        endpoint_id="receiver", state=state)
    runtime = SimpleNamespace(sip=registry, endpoints=endpoints, directory=None)
    return presentation, runtime, session


def _pending_video_offer(session):
    from tests.voip_phase1_support import _load_intercom_module

    sdp = _load_intercom_module("core.sdp")
    sip = _load_intercom_module("core.sip")
    invite_type = _load_intercom_module("sip_listener").SipInvite
    audio = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    video = sdp.RtpVideoFormat(payload_type=103, direction="sendrecv")
    return invite_type(source_host="192.0.2.10", source_port=5060,
        request_uri=sip.parse_sip_uri("sip:601@192.0.2.20"),
        caller_uri=sip.parse_sip_uri("sip:door@192.0.2.10"),
        target="601", caller=session.caller, call_id=session.call_id, cseq="1 INVITE",
        remote_sdp=b"", send_format=audio, recv_format=audio,
        remote_rtp_host="192.0.2.10", remote_rtp_port=41000,
        video_format=video, local_video_format=video, video_answer_format=video,
        remote_video_rtp_host="192.0.2.10", remote_video_rtp_port=41002)


class VoipBackendRouteContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = BACKEND.read_text()
        cls.endpoint_group_calls = BACKEND.with_name("endpoint_group_calls.py").read_text()
        cls.init_source = INIT.read_text()
        cls.service_endpoints = SERVICE_ENDPOINTS.read_text()
        cls.esphome_actions = ESPHOME_ACTIONS.read_text()
        cls.softphone_commands = SOFTPHONE_COMMANDS.read_text()
        cls.softphone_answer = SOFTPHONE_ANSWER.read_text()
        cls.softphone_originate = SOFTPHONE_ORIGINATE.read_text()
        cls.outbound_attempts = OUTBOUND_ATTEMPTS.read_text()
        cls.outbound_bridge_commit = OUTBOUND_BRIDGE_COMMIT.read_text()
        cls.dtmf_events = DTMF_EVENTS.read_text()
        cls.endpoint_routing = ENDPOINT_ROUTING.read_text()
        cls.endpoint_dialing = ENDPOINT_DIALING.read_text()
        cls.config_entry_runtime = CONFIG_ENTRY_RUNTIME.read_text()
        cls.pbx_routing = PBX_ROUTING.read_text()
        cls.trunk_routing = TRUNK_ROUTING.read_text()
        cls.forward_admission = CALL_FORWARDER.read_text()
        cls.forward_operation = CALL_FORWARDER.with_name("forward_operation.py").read_text()
        cls.forward_group = CALL_FORWARDER.with_name("forward_group.py").read_text()
        cls.call_forwarder = "\n".join((cls.forward_admission, cls.forward_operation, cls.forward_group))
        cls.group_candidates = GROUP_CANDIDATES.read_text()
        cls.ring_group = RING_GROUP_ORCHESTRATOR.read_text()
        cls.ring_group_fork = RING_GROUP_FORK.read_text()
        cls.conference_ringing = CONFERENCE_RINGING.read_text()
        cls.conference = CONFERENCE.read_text()
        cls.invite_router = INVITE_ROUTER.read_text()
        cls.inbound_softphone = INBOUND_SOFTPHONE.read_text()
        cls.inbound_bridge = INBOUND_BRIDGE.read_text()
        cls.inbound_local = INBOUND_LOCAL.read_text()
        cls.inbound_automation = INBOUND_AUTOMATION.read_text()
        cls.inbound_targets = INBOUND_TARGETS.read_text()
        cls.routing_window = _owner_source(ROUTING_AUTOMATION, "request_route_window")
        cls.presentation = CALL_PRESENTATION.read_text()
        cls.assist_endpoint = ASSIST_ENDPOINT.read_text()
        cls.endpoint_termination = ENDPOINT_TERMINATION.read_text()
        spec = importlib.util.spec_from_file_location(
            "voip_stack_automation_routing_test", AUTOMATION_ROUTING
        )
        assert spec is not None and spec.loader is not None
        cls.automation_routing = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.automation_routing
        cls.addClassCleanup(sys.modules.pop, spec.name, None)
        spec.loader.exec_module(cls.automation_routing)

    def test_registrar_expiry_uses_one_owned_deadline(self) -> None:
        scheduler = self.source[
            self.source.index("class _RegistrarExpiryScheduler:") :
            self.source.index("async def async_start_sip_endpoint(")
        ]
        self.assertIn("async_call_later(", scheduler)
        self.assertIn("next_expiration_at()", scheduler)
        self.assertIn("@callback\n    def _expire", scheduler)
        self.assertNotIn("while True", scheduler)
        self.assertIn('closer=registrar_expiry.close', self.source)
        self.assertIn("registrar_expiry.reschedule()", self.source)

    def test_default_answer_ha_invite_rings_until_explicit_answer(self) -> None:
        source = self.invite_router
        marker = (
            "if not force_ha_softphone and decision.action is RouteAction.ANSWER_HA:"
        )
        fallback = "return answer_inbound_ha_softphone("
        self.assertIn(marker, source)
        self.assertLess(source.index(marker), source.index(fallback))
        answer_ha_branch = source[source.index(marker) : source.index(fallback)]
        self.assertIn("return defer_browser_softphone_invite(", answer_ha_branch)
        self.assertIn(
            "defer_invite=_defer_invite_to_ha_softphone",
            answer_ha_branch,
        )
        self.assertIn(
            "route_kind=decision.action.value",
            self.inbound_softphone,
        )
        self.assertIn("callee=resolved_callee", self.inbound_softphone)
        self.assertIn(
            'return SipInviteResult(180, "Ringing", to_tag="", defer_final=True)',
            self.inbound_softphone,
        )
        self.assertNotIn('return SipInviteResult(200, "OK"', answer_ha_branch)
        self.assertIn("def defer_invite(", self.inbound_softphone)
        self.assertIn(
            "registry.set_pending_invite(invite.call_id, invite)", self.inbound_softphone
        )
        publish = _owner_source(INBOUND_SOFTPHONE, "publish_pending_ringing")
        defer = _owner_source(INBOUND_SOFTPHONE, "defer_invite")
        self.assertIn("registry.observe_leg(", publish)
        self.assertIn("generation=session.generation", publish)
        self.assertIn("state=CallState.RINGING.value", publish)
        self.assertNotIn("CallProjectionEvent.phone(", publish)
        self.assertLess(
            defer.index("session = registry.upsert("),
            defer.index("hass.loop.call_soon(_publish_ringing_if_current)"),
        )
        self.assertIn("CallState.RINGING.value", self.inbound_softphone)

    def test_browser_presence_never_owns_the_logical_call_lifetime(self) -> None:
        self.assertNotIn("def _schedule_ha_softphone_offline_wait(", self.source + self.inbound_softphone)
        defer = _owner_source(INBOUND_SOFTPHONE, "defer_invite")
        self.assertNotIn("offline_wait_seconds", defer)
        self.assertNotIn("ha_softphone_presence_events", defer)

    def test_ha_phone_forward_hands_off_the_existing_sip_dialog(self) -> None:
        # Browser, trunk and application HA suites also verify the call on the
        # wire. The browser branch must retain the pending INVITE and avoid SIP
        # resources even if a new destination handler is added to the dispatch.
        methods = {node.name: node for node in ast.walk(ast.parse(self.forward_operation))
                   if isinstance(node, ast.AsyncFunctionDef)}
        dispatch = ast.get_source_segment(self.forward_operation, methods["_dispatch"])
        browser = methods["_answer_browser"]
        browser_branch = ast.get_source_segment(self.forward_operation, browser)
        selection = next(node for node in ast.walk(methods["_dispatch"]) if isinstance(node, ast.If)
                         and ast.unparse(node.test) == "decision.action is RouteAction.ANSWER_HA")
        self.assertEqual([ast.unparse(node) for node in selection.body], ["return await self._answer_browser()"])
        # Source selection is common to every route; destination allocation
        # remains after the immediate browser return.
        self.assertIn("CallMediaSource.capture(", dispatch)
        self.assertLess(selection.lineno, next(node.lineno
            for node in ast.walk(methods["_dispatch"]) if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute) and node.func.attr == "reserve_destination"))
        for forbidden in ("rtp_reservation", "RtpPortReservation.allocate", "build_answer_directional",
                          "transfer_audio_socket", "set_protocol"):
            self.assertNotIn(forbidden, self.forward_operation)
        self.assertIn("await self._dispatch()", self.forward_operation)
        self.assertIn("self.runtime.route_resolver.logical_endpoint(", self.forward_admission)
        self.assertIn("cannot forward a call to itself", self.forward_admission)
        for source in (self.call_forwarder, self.forward_admission, browser_branch):
            self.assertNotIn("browser_endpoint.offline_policy", source)
        self.assertIn("registry.claim_endpoint(", browser_branch)
        self.assertIn("registry.release_endpoint_claim(", browser_branch)
        self.assertIn('last_sip_event="ROUTE_FORWARD"', browser_branch)
        defer = next(node for node in ast.walk(browser) if isinstance(node, ast.Call)
                     and isinstance(node.func, ast.Attribute) and node.func.attr == "defer_invite_to_softphone")
        self.assertEqual(ast.unparse(defer.args[0]), "self.invite")
        self.assertIsInstance(browser.body[-1], ast.Return)
        self.assertEqual(ast.unparse(browser.body[-1].value), "TransferResult('ringing', destination)")
        self.assertNotIn("RtpPortReservation.allocate", browser_branch)
        self.assertNotIn("SipCallClient(", browser_branch)
        self.assertNotIn("registry.pending_invites.pop", browser_branch)

    def test_forwarded_browser_ringing_preserves_offer_and_target_capability(
        self,
    ) -> None:
        for enabled in (False, True):
            with self.subTest(target_video=enabled):
                presentation, runtime, session = _projection_case(dialed_target="601")
                runtime.endpoints.update("receiver", capabilities={"audio", "video"} if enabled else {"audio"})
                invite = session.artifacts.pending_invite = _pending_video_offer(session)
                details = presentation.projection_details(runtime, session, "receiver")
                self.assertEqual(details["dialed_target"], "601")
                self.assertEqual(details["sip_status_code"], 180)
                self.assertEqual(details["video_offered"], enabled)
                self.assertFalse(details["video_negotiated"], "A pending offer is not an accepted answer")
                self.assertEqual(details["video_format"], invite.video_format.wire_token() if enabled else "")
                self.assertEqual(details["video_send_format"], invite.send_video_format.wire_token() if enabled else "")
                self.assertEqual(details["video_receive_format"], invite.recv_video_format.wire_token() if enabled else "")

    def test_browser_to_browser_call_uses_local_bridge_before_network_discovery(
        self,
    ) -> None:
        call_service = self.softphone_originate
        resolve_destination = call_service.index(
            "await _async_resolve_browser_destination("
        )
        local_start = call_service.index("start_local_softphone_call(")
        local_return = call_service.index("return", local_start)
        advertise_host = call_service.index("local_ip = await _ha_advertise_host(hass)")

        self.assertLess(resolve_destination, local_start)
        self.assertLess(local_start, local_return)
        self.assertLess(local_return, advertise_host)
        local_branch = call_service[local_start:local_return]
        self.assertIn("caller_owner_id=str(", local_branch)
        self.assertIn('call.data.get("media_client_id")', local_branch)
        self.assertIn("request_video=_local_video_receive_requested(call, browser_endpoint)", local_branch)
        self.assertIn("enable_caller_video_send=bool(", local_branch)
        self.assertIn('call.data.get("send_video", False)', local_branch)

    def test_call_service_uses_one_device_selector_for_esp_or_browser_source(
        self,
    ) -> None:
        start = self.service_endpoints.index("def service_browser_endpoint(")
        body = self.service_endpoints[
            start : self.service_endpoints.index(
                "def service_configured_endpoint(", start
            )
        ]

        self.assertIn('call.data.get("device_id")', body)
        self.assertIn("resolve_service_phone(registry, device_id, hass=hass)", body)
        function = ast.parse(body).body[0]
        adapter = next(
            node for node in function.body if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Name)
            and node.value.func.id == "ha_client_endpoint"
        )
        self.assertEqual([ast.unparse(arg) for arg in adapter.value.args], ["endpoint"])
        adapted_name = adapter.targets[0].id
        identity = next(
            node for node in function.body if isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Attribute)
            and ast.unparse(node.value) == "endpoint.endpoint_id"
        )
        self.assertLess(function.body.index(identity), function.body.index(adapter))
        self.assertEqual(
            [ast.unparse(value) for value in function.body[-1].value.elts],
            [identity.targets[0].id, adapted_name],
        )
        unsupported = next(
            node for node in function.body if isinstance(node, ast.If)
            and ast.dump(node.test) == ast.dump(ast.parse(f"{adapted_name} is None", mode="eval").body)
        )
        self.assertTrue(any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "_service_error"
            and len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "phone_not_browser"
            for node in ast.walk(unsupported)
        ))
        # A service gets an adapter view without registering a second identity
        # or rewriting the canonical endpoint's transport kind.
        self.assertFalse(any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name) and node.func.value.id == "registry"
            and node.func.attr in {"register", "upsert", "update"}
            for node in ast.walk(function)
        ))
        self.assertFalse(any(
            isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store)
            and isinstance(node.value, ast.Name) and node.value.id == "endpoint"
            for node in ast.walk(function)
        ))
        self.assertNotIn('call.data.get("entity_id")', body)
        self.assertNotIn('call.data.get("endpoint_id")', body)
        self.assertNotIn("source_device_id", body)

    def test_nested_ha_actions_preserve_service_context_and_exact_entity_scope(
        self,
    ) -> None:
        press = self.esphome_actions[
            self.esphome_actions.index(
                "async def async_press_device_button("
            ) : self.esphome_actions.index("async def async_call_action(")
        ]
        action = self.esphome_actions[
            self.esphome_actions.index(
                "async def async_call_action("
            ) : self.esphome_actions.index("def has_action(")
        ]
        set_dnd = self.init_source[
            self.init_source.index(
                "async def _handle_set_dnd_service("
            ) : self.init_source.index(
                "async def _handle_set_ha_softphone_settings_service("
            )
        ]

        for helper in (press, action):
            self.assertIn("context=None", helper)
            self.assertIn("context=context", helper)
        self.assertIn('if str(entity_id).startswith("switch.")', set_dnd)
        self.assertIn("action_entity_ids=dnd_entities", set_dnd)

    def test_ring_group_answer_resolves_route_before_forward_guard(self) -> None:
        answer = self.softphone_answer
        pending_route = answer.index("if call_id and call_id in pending_routes(hass):")
        forward_guard = answer.index(
            '"call_forwarding",\n            call_id=call_id,'
        )
        self.assertLess(pending_route, forward_guard)

    def test_ring_group_decline_resolves_leg_without_parallel_task_cleanup(self) -> None:
        decline = self.softphone_commands[
            self.softphone_commands.index("async def async_decline_browser_call(") :
        ]
        self.assertIn("if call_id and call_id in pending_routes(hass):", decline)
        self.assertNotIn("forward_task.cancel()", decline)
        self.assertIn("EndpointTerminationHandler(hass).terminate(", decline)

    def test_mid_call_dtmf_is_an_event_not_a_second_dialplan(self) -> None:
        const = (ROOT / "custom_components" / "voip_stack" / "const.py").read_text()
        self.assertIn('SIP_DTMF_EVENT = "voip_stack.dtmf"', const)
        self.assertIn("def attach_dtmf_event_bridge(", self.dtmf_events)
        self.assertIn(
            '"source_leg": "caller" if source_is_caller else "callee"',
            self.dtmf_events,
        )
        signaling = DTMF_EVENTS.with_name("media_signaling.py").read_text()
        self.assertIn("class LegMediaSignaling:", signaling)
        self.assertIn("client.on_info_dtmf = binding.info_dtmf", signaling)
        self.assertIn("attachment is not None and attachment.current", signaling)
        self.assertIn("return session, attachment, attachment.signaling", signaling)
        self.assertIn("strategy.on_info_dtmf(digit, duration_ms)", signaling)
        self.assertIn("strategy.on_info_dtmf, strategy.on_info_video = events[side]", signaling)
        # The behavioral INFO tests validate both native dialog roles. A
        # listener-owned callee must not be hardcoded as the caller side.
        self.assertIn("relay.relay_dtmf(side, digit, duration_ms=duration_ms)", self.dtmf_events)
        self.assertNotIn("send_dtmf_info", self.source)
        # Established bridge families keep DTMF through shared primitives.
        self.assertEqual(
            self.source.count("_attach_dtmf_event_bridge(")
            + self.invite_router.count("_attach_dtmf_event_bridge(")
            + self.inbound_bridge.count("attach_dtmf_event_bridge(")
            + self.call_forwarder.count("_attach_dtmf_event_bridge(")
            + self.ring_group.count("_attach_dtmf_event_bridge(")
            + self.outbound_bridge_commit.count("attach_dtmf_event_bridge("),
            0,
        )
        self.assertNotIn("attach_dtmf_event_bridge(", self.inbound_bridge)
        self.assertEqual(signaling.count("events = attach_dtmf_event_bridge("), 1)
        for route in (self.outbound_bridge_commit, self.ring_group, self.call_forwarder):
            self.assertNotIn(".on_info_dtmf =", route)
        self.assertNotIn("dtmf_sequence", self.source)

    def test_logical_endpoint_busy_is_enforced_for_browser_and_sip_routes(self) -> None:
        source = self.invite_router
        answer_ha = (
            "if not force_ha_softphone and decision.action is RouteAction.ANSWER_HA:"
        )
        self.assertIn(answer_ha, source)
        answer_ha_branch = self.inbound_softphone

        self.assertIn("except EndpointBusyError:", answer_ha_branch)
        self.assertIn(
            "decline_reason=TerminalReason.BUSY.value",
            answer_ha_branch,
        )
        target_guard = self.inbound_targets
        self.assertIn("inbound_phone_rejection(endpoint, invite.call_id)", target_guard)
        from tests.voip_phase1_support import _load_intercom_module
        model = _load_intercom_module("phone_endpoint")
        admission = _load_intercom_module("endpoint_admission")
        for kind in ("browser", "sip_account", "esphome"):
            with self.subTest(kind=kind):
                endpoint = model.PhoneEndpoint("receiver", "Desk", kind,
                    availability="available", active_call_id="existing-call")
                rejected = admission.inbound_phone_rejection(endpoint, "new-call")
                self.assertEqual((rejected.status, rejected.decline_reason), (486, "busy"))
                self.assertIsNone(admission.inbound_phone_rejection(endpoint, "existing-call"))
        sip_route_start = self.inbound_bridge.index("logical_source_endpoint =")
        sip_route = self.inbound_bridge[
            sip_route_start : self.inbound_bridge.index(
                "async def finish_bridge",
                sip_route_start,
            )
        ]
        self.assertIn("registry.claim_endpoint(", sip_route)
        self.assertIn('role="source"', sip_route)
        self.assertIn("adopt_transport=True", sip_route)
        self.assertIn('role="destination"', sip_route)
        self.assertIn("except EndpointBusyError:", sip_route)
        self.assertGreaterEqual(
            sip_route.count("EndpointTerminationHandler(hass).terminate"),
            3,
        )

    def test_ha_softphone_dnd_declines_with_dnd_reason(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        model = _load_intercom_module("phone_endpoint")
        admission = _load_intercom_module("endpoint_admission")
        endpoint = model.PhoneEndpoint("receiver", "Desk", "browser", dnd=True)
        rejection = admission.inbound_phone_rejection(endpoint, "offered-call")
        self.assertEqual((rejection.status, rejection.reason), (486, "Busy Here"))
        self.assertEqual(rejection.decline_reason, "dnd")
        self.assertNotEqual(rejection.decline_reason, "busy")
        self.assertIn("return inbound_phone_rejection(endpoint, invite.call_id)", self.inbound_targets)

    def test_retransmitted_invite_is_not_rejected_as_busy(self) -> None:
        source = self.invite_router
        busy_guard = source.split("if invite.call_id in route_bucket:", 1)[1].split(
            "if decision.action is RouteAction.ASSIST", 1
        )[0]
        self.assertIn('return SipInviteResult(100, "Trying"', busy_guard)
        self.assertIn("if invite.call_id in pending:", busy_guard)
        self.assertIn('return SipInviteResult(180, "Ringing"', busy_guard)
        self.assertNotIn("HA SIP endpoint is busy", busy_guard)
        self.assertNotIn("other_routes", busy_guard)
        self.assertNotIn("other_pending", busy_guard)
        self.assertNotIn("ha_softphone_active", busy_guard)
        self.assertNotIn("if route_bucket or pending", busy_guard)

    def test_forward_to_assist_releases_untransferred_video_media(self) -> None:
        method = next(node for node in ast.walk(ast.parse(self.forward_operation))
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == "_route_assist")
        assist_branch = ast.get_source_segment(self.forward_operation, method)
        self.assertIn(
            "transferred_media = registry.take_media(call_id, provisional=True)",
            assist_branch,
        )
        self.assertIn(
            "release_video_media_reservation(transferred_media)",
            assist_branch,
        )

    def test_authenticated_accounts_use_admission_identity_for_route_windows(self) -> None:
        """Native HA wire coverage also checks both REGISTER and no-REGISTER cases."""
        pre_route = self.invite_router
        registered_branch = self.inbound_automation
        self.assertNotIn("registration_matches_source(", pre_route)
        self.assertNotIn("_peer_for_target", pre_route)
        self.assertNotIn("_registered_sender_entry", pre_route)
        self.assertIn("authenticated_account=bool(invite.authenticated_username)", pre_route)
        self.assertIn("or not automation_routing_enabled", registered_branch)
        function = next(node for node in ast.parse(registered_branch).body
                        if isinstance(node, ast.AsyncFunctionDef) and node.name == "request_route_override")
        guard = next(node for node in function.body if isinstance(node, ast.If))
        registered_condition = ast.parse("authenticated_account and not native_override", mode="eval").body
        self.assertTrue(any(ast.dump(node) == ast.dump(registered_condition) for node in ast.walk(guard.test)))
        self.assertTrue(any(isinstance(node, ast.Return) and isinstance(node.value, ast.Call)
                            and isinstance(node.value.func, ast.Name) and node.value.func.id == "AutomationRoute"
                            for node in guard.body))
        route_requested_branch = registered_branch[
            registered_branch.index("hass = runtime.hass") :
        ]
        self.assertIn(
            "session = registry.upsert(",
            route_requested_branch,
        )
        self.assertIn("await request_route_window(", route_requested_branch)
        self.assertNotIn("CallProjectionEvent.bridge(", route_requested_branch)
        self.assertLess(
            route_requested_branch.index("session = registry.upsert("),
            route_requested_branch.index("await request_route_window("),
        )
        self.assertIn("session.record_activity(CallActivityKind.ROUTE_REQUESTED", self.routing_window)
        self.assertNotIn("publish_bridge_projection(", self.routing_window)
        self.assertIn("route_request=True", self.presentation)
        self.assertIn(
            "payload = await asyncio.wait_for(asyncio.shield(future), max(0, deadline - time.time()))",
            self.routing_window,
        )
        self.assertIn(
            "timeout=SIP_ROUTE_DECISION_TIMEOUT",
            self.routing_window,
        )

    def test_initial_destination_has_a_dedicated_service(self) -> None:
        services = SERVICES.read_text()
        services_yaml = SERVICES_YAML.read_text()
        init_source = self.init_source
        self.assertIn('"select_inbound_destination"', services)
        self.assertIn("select_inbound_destination_schema", services)
        self.assertIn("select_inbound_destination:", services_yaml)
        self.assertIn(
            "async def _handle_select_inbound_destination_service", init_source
        )
        self.assertIn(
            'data["action"] = "forward"',
            init_source[
                init_source.index(
                    "async def _handle_select_inbound_destination_service"
                ) : init_source.index("async def _handle_sip_forward_service")
            ],
        )

    def test_route_requested_exposes_fallback_and_deadline(self) -> None:
        # Native HA witnesses assert the actual bus envelope and the one shared
        # 1500 ms deadline. This boundary prevents a feature from selecting either.
        self.assertIn("await request_route_window(", self.inbound_automation)
        self.assertNotIn("route_request=True", self.inbound_automation)
        requests = [node for node in ast.walk(ast.parse(self.routing_window))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "record_activity" and node.args
            and ast.unparse(node.args[0]) == "CallActivityKind.ROUTE_REQUESTED"]
        self.assertEqual(len(requests), 1)
        fields = {keyword.arg: ast.unparse(keyword.value) for keyword in requests[0].keywords}
        self.assertEqual(fields["deadline"], "deadline")
        self.assertEqual(fields["timeout_ms"], "int(float(timeout) * 1000)")
        self.assertEqual(fields["fallback_destination"], "default_destination")
        self.assertEqual(fields["default_destination"], "default_destination")
        self.assertIn('"fallback_destination": default_destination', self.routing_window)
        self.assertNotIn("**presentation", self.routing_window)
        self.assertNotIn("publish_bridge_projection", self.routing_window)
        from tests.voip_phase1_support import _load_intercom_module
        domain = _load_intercom_module("call_activity")
        presentation = _load_intercom_module("call_presentation")
        occurrence = domain.CallActivity(1, domain.CallActivityKind.ROUTE_REQUESTED,
            deadline=101.5, timeout_ms=1500, target_route="601", dialed_target="601",
            called_extension="601", default_destination="Casa", fallback_destination="Casa")
        details = presentation.activity_details(occurrence)
        self.assertEqual(details["expires_at"], 101.5)
        self.assertEqual(details["decision_deadline"], 101.5)
        self.assertEqual(details["decision_timeout_ms"], 1500)
        self.assertEqual(details["fallback_destination"], "Casa")
        self.assertEqual(details["default_destination"], "Casa")
        self.assertEqual(details["dialed_target"], "601")
        self.assertEqual(details["called_extension"], "601")
        self.assertNotIn("state", details, "An occurrence cannot replace the session phase")

    def test_inbound_config_describes_one_priority_order(self) -> None:
        strings = json.loads(STRINGS_JSON.read_text())
        step = strings["config"]["step"]["trunk"]
        self.assertEqual(
            step["data"]["trunk_inbound_default_target"],
            "Incoming destination",
        )
        self.assertNotIn("trunk_inbound_mode", strings["selector"])
        self.assertNotIn("trunk_dtmf_timeout_ms", step["data"])
        self.assertIn("routing automation", step["data_description"]["automation_routing_enabled"].lower())

    def test_forward_to_registered_account_keeps_contact_uri(self) -> None:
        call_service = self.softphone_originate
        force_bridge = call_service[
            call_service.index(
                'force_ha_bridge or bool(call.data.get("ha_bridge", False))'
            ) : call_service.index("use_trunk = route.action is RouteAction.TRUNK", 1)
        ]
        self.assertIn(
            'if route.entry is not None and route.entry.metadata.get("registered"):',
            force_bridge,
        )
        self.assertIn("bridge_uri = route.sip_uri", force_bridge)
        self.assertIn(
            "bridge_uri = ha_uri_for(route.target or target, contacts)", force_bridge
        )
        self.assertIn(
            "route = replace(route, action=RouteAction.BRIDGE, sip_uri=bridge_uri)",
            force_bridge,
        )

    def test_softphone_video_send_requires_global_and_per_call_opt_in(self) -> None:
        answer_service = SOFTPHONE_ANSWER.read_text()
        call_service = SOFTPHONE_ORIGINATE.read_text()

        expected_gate = ') and bool(call.data.get("send_video", False))'
        self.assertIn(expected_gate, answer_service)
        self.assertIn('call.data.get("send_video", False)', call_service)
        tree = ast.parse(call_service)
        direction = next(node.value for node in ast.walk(tree) if isinstance(node, ast.Assign)
            and any(isinstance(target, ast.Name) and target.id == "video_direction" for target in node.targets))
        names = {node.id for node in ast.walk(direction) if isinstance(node, ast.Name)}
        self.assertTrue({"camera_send_enabled", "receive_video_enabled"} <= names)
        values = {node.value for node in ast.walk(direction) if isinstance(node, ast.Constant)}
        self.assertTrue({"sendrecv", "recvonly", "sendonly", "inactive"} <= values)
        answer_media = SOFTPHONE_ANSWER.with_name("browser_answer_media.py").read_text()
        self.assertIn("camera_send=camera_send_enabled", answer_service)
        self.assertIn("allow_send=bool(camera_send and browser_video_send_supported(invite.video_format)", answer_media)
        self.assertIn("and not invite.remote_video_connection_held", answer_media)
        self.assertIn('if accept_video and invite.video_format is not None else "inactive"', answer_media)
        self.assertIn(
            "transport_config(hass).get(CONF_VIDEO_CAMERA_SEND, False)",
            answer_service,
        )
        local_answer = answer_service[
            answer_service.index(
                "camera_send_requested = bool("
            ) : answer_service.index("    artifacts = call_runtime_artifacts(hass)")
        ]
        self.assertIn("CONF_VIDEO_CAMERA_SEND", local_answer)
        self.assertIn('call.data.get("send_video", False)', local_answer)
        self.assertIn("enable_video_send=camera_send_requested", local_answer)
        for marker in (
            "start_local_softphone_call(",
            "await start_ring_group(",
        ):
            branch_start = call_service.index(marker)
            branch = call_service[branch_start : branch_start + 1800]
            self.assertIn("CONF_VIDEO_CAMERA_SEND", branch)
            self.assertIn('call.data.get("send_video", False)', branch)

    def test_video_backpressure_recovers_at_a_keyframe(self) -> None:
        owner = ROOT / "custom_components" / "voip_stack"
        video_ws = (owner / "video_ws_view.py").read_text()
        browser_sender = (owner / "video_ws_frames.py").read_text()
        receive_worker = (owner / "video_receive.py").read_text()
        self.assertIn('control.get("type") == "request_key_frame"', browser_sender)
        self.assertIn("request_key_frame(self.loop.time())", browser_sender)
        self.assertIn('counters["video_browser_keyframe_requests"] += 1', browser_sender)
        self.assertIn("receiver = VideoReceiveWorkers(", video_ws)
        self.assertIn("updates.refresh, feedback.request_key_frame", video_ws)
        self.assertIn("asyncio.create_task(receiver.rtp_to_access_units())", video_ws)
        self.assertIn("self.access_units.get_nowait()", receive_worker)
        self.assertIn("if not access_unit.key_frame:", receive_worker)
        self.assertIn("self.recover_from_video_loss(now)", receive_worker)
        self.assertIn("self.hooks.loss_requires_key_frame(", receive_worker)

    def test_entryless_sip_uri_route_is_guarded_and_uses_fallback_uri(self) -> None:
        bridge_path = self.inbound_bridge
        self.assertIn(
            "decision.entry is not None and decision.entry.sip_uri", bridge_path
        )
        self.assertIn(
            "decision.entry is not None",
            bridge_path,
        )
        self.assertIn(
            'and not decision.entry.metadata.get("local_ha")',
            bridge_path,
        )
        self.assertIn(
            "parse_sip_uri(decision.sip_uri) if decision.sip_uri else None", bridge_path
        )
        self.assertNotIn("elif decision.entry.sip_uri", bridge_path)
        self.assertNotIn("elif not decision.entry.metadata.get", bridge_path)

    def test_bridge_relay_uses_bounded_port_pool_and_release_callback(self) -> None:
        routing_sources = (
            self.source
            + self.invite_router
            + self.inbound_bridge
            + self.call_forwarder
            + self.outbound_bridge_commit
        )
        self.assertIn("RtpPortReservation.allocate(hass)", routing_sources)
        self.assertNotIn('bucket.get("sip_rtp_next_port"', routing_sources)
        # Native bridge and handoff tests verify release of the actual pool.
        self.assertNotIn(
            "_release_sip_rtp_port_pair(hass, (source_relay_port, dest_relay_port))",
            routing_sources,
        )
        self.assertIn("class OutboundLeg", self.outbound_attempts)
        self.assertIn(
            "async def async_close_client_and_release(",
            self.outbound_attempts,
        )
        self.assertIn(
            "async def async_close_outbound_leg(",
            self.outbound_attempts,
        )
        self.assertIn("attempt.ports.release()", self.outbound_attempts)
        self.assertIn("allocations = _initial_allocations(registry, data)", self.outbound_bridge_commit)
        self.assertIn("for reservation in allocations.values():", self.outbound_bridge_commit)
        self.assertIn("for item in allocations.values():", self.outbound_bridge_commit)
        self.assertNotIn("detach_reservations", self.outbound_bridge_commit + self.inbound_bridge)
        self.assertNotIn("transfer_audio_socket", self.outbound_bridge_commit)
        legs = OUTBOUND_BRIDGE_COMMIT.with_name("endpoint_session.py").read_text()
        leg = next(node for node in ast.parse(legs).body if isinstance(node, ast.ClassDef)
                   and node.name == "CallLeg")
        close = next(node for node in leg.body if isinstance(node, ast.AsyncFunctionDef)
                     and node.name == "close")
        close_source = ast.get_source_segment(legs, close)
        # Both permanent transports quiesce before signaling closes; their
        # resources are released only after that closer has completed.
        quiesce_loop = next(node for node in ast.walk(close) if isinstance(node, ast.For)
                            and ast.unparse(node.target) == "transport")
        self.assertEqual(ast.unparse(quiesce_loop.iter), "(self.media, self.frame_transport)")
        quiesce_source = ast.get_source_segment(legs, quiesce_loop)
        self.assertIn("if transport is not None:", quiesce_source)
        self.assertIn("transport.quiesce()", quiesce_source)
        self.assertLess(close_source.index("transport.quiesce()"), close_source.index("await _run_closer("))
        self.assertLess(close_source.index("await _run_closer("), close_source.index("await self.media.close(reason)"))
        self.assertLess(close_source.index("await self.media.close(reason)"),
                        close_source.index("await self.frame_transport.close()"))
        self.assertIn("await async_wait_for_cleanup(self._close_task)", close_source)
        self.assertNotIn("bridge_ports.detach()", self.inbound_bridge)
        self.assertNotIn(
            "await client.close()\n            bridge_ports.release()", routing_sources
        )
        self.assertNotIn(
            "await client.close()\n                    bridge_ports.release()",
            routing_sources,
        )

    def test_group_identity_capacity_and_local_ws_errors_are_isolated(self) -> None:
        self.assertIn('call_id = call_id or f"ha-{secrets.token_hex(16)}"', self.endpoint_group_calls)
        self.assertNotIn('call_id = f"ha-{int(time.time() * 1000):x}"', self.endpoint_group_calls)
        self.assertIn(
            "len(browser_endpoint_ids) + len(attempts) < available_legs",
            self.conference_ringing,
        )
        self.assertIn(
            "if len(browser_endpoint_ids) + len(attempts) >= available_legs:",
            self.conference_ringing,
        )
        # Conference dialing delegates the whole INVITE to the shared SIP
        # adapter, which still selects the URI's explicit/default SIP port.
        self.assertIn("from .outbound_dial import async_dial_outbound_leg",
                      self.conference_ringing)
        self.assertIn(
            "outcome = await async_dial_outbound_leg(attempt, ringing_timeout=final_timeout)",
            self.conference_ringing,
        )
        outbound_dial = _owner_source(CONFERENCE_RINGING.with_name("outbound_dial.py"),
                                      "async_start_outbound_dial")
        self.assertIn("client: SipCallClient", outbound_dial)
        self.assertIn("result = await client.invite(", outbound_dial)
        self.assertIn("remote_sip_port=sip_default_port(uri)", outbound_dial)
        self.assertNotIn("await client.invite(", self.conference_ringing)
        media_session = (
            Path(__file__).resolve().parents[1]
            / "custom_components"
            / "voip_stack"
            / "media_ws_session.py"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "except (ValueError, LocalCallStateError) as err:",
            media_session,
        )

    def test_bridge_invite_does_not_register_after_caller_cancel(self) -> None:
        generic_bridge = self.inbound_bridge.index(
            "dial = await async_start_outbound_dial(",
        )
        bridge_path = self.inbound_bridge[
            generic_bridge : self.inbound_bridge.index(
                'if result not in {"ringing", "in_call"}', generic_bridge
            )
        ]
        self.assertIn(
            "artifacts.trunk_closed",
            bridge_path,
        )
        self.assertIn(
            "await async_close_client_and_release(client, bridge_ports, bye=True)",
            bridge_path,
        )
        self.assertIn(
            'return SipInviteResult(\n            487,\n            "Request Terminated"',
            bridge_path,
        )
        self.assertNotIn(
            "await attempt.client.close()\n                    attempt.ports.release()",
            self.invite_router,
        )

    def test_group_routes_have_dedicated_dispatch_not_generic_bridge(self) -> None:
        on_invite = self.invite_router
        routeable = on_invite[
            on_invite.index("routeable_sip_target =") : on_invite.index(
                "if not force_ha_softphone and (bridge_to_trunk or routeable_sip_target):"
            )
        ]
        self.assertNotIn("RouteAction.GROUP", routeable)
        self.assertIn("if decision.action is RouteAction.GROUP:", on_invite)
        self.assertIn("return await route_local_group(", on_invite)
        local_tree = ast.parse(self.inbound_local)
        group = next(node for node in local_tree.body if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "route_local_group")
        calls = [ast.unparse(node.func) for node in ast.walk(group) if isinstance(node, ast.Call)]
        self.assertEqual(calls.count("runtime.run_ring_group_call"), 1)
        self.assertNotIn("runtime.start_sip_bridge_call", calls)
        self.assertIn("async def ring_conference_from_ha", self.endpoint_group_calls)
        self.assertIn(
            "pbx_runtime.ring_conference_members_from_ha = routing.groups.ring_conference_from_ha",
            self.source,
        )
        self.assertIn("caller=home_phone_name(self.hass)", self.endpoint_group_calls)
        self.assertIn("source_host=self.local_ip", self.endpoint_group_calls)
        self.assertIn("runtime.ring_conference_members(", self.inbound_local)
        self.assertIn(
            "runtime.run_ring_group_call(",
            self.inbound_local,
        )
        self.assertIn(
            'return SipInviteResult(180, "Ringing", to_tag="", defer_final=True)',
            self.inbound_local,
        )

    def test_ha_softphone_runtime_settings_use_canonical_phone_endpoints(self) -> None:
        config_flow = CONFIG_FLOW.read_text()
        strings = STRINGS_JSON.read_text()
        init_py = INIT.read_text()
        websocket = "\n".join(path.read_text() for path in BROWSER_PHONE_IMPLEMENTATION)
        sensor = SENSOR.read_text()
        peer_snapshot = PEER_SNAPSHOT.read_text()
        const = (ROOT / "custom_components" / "voip_stack" / "const.py").read_text()

        for token in (
            "CONF_HA_RING_GROUP",
            "CONF_HA_CONFERENCE_GROUP",
            "CONF_HA_CONFERENCE_RING",
        ):
            self.assertNotIn(token, config_flow)
            self.assertNotIn(token, websocket)
            self.assertNotIn(token, init_py)
            self.assertNotIn(token, const)
        self.assertNotIn('"ha_ring_group"', strings)
        self.assertNotIn('"ha_conference_group"', strings)
        self.assertNotIn('"ha_conference_ring"', strings)
        self.assertIn("async_set_ha_softphone_settings", websocket)
        self.assertNotIn("WS_TYPE_SET_HA_SOFTPHONE_SETTINGS", websocket)
        self.assertNotIn("WS_TYPE_SET_HA_SOFTPHONE_GROUPS", websocket)
        self.assertNotIn("WS_TYPE_SET_HA_SOFTPHONE_DND", websocket)
        self.assertIn(
            '"set_ha_softphone_settings": _handle_set_ha_softphone_settings_service',
            init_py,
        )
        self.assertIn(
            'hass.services.async_register(\n        DOMAIN,\n        "set_ha_softphone_settings"',
            SERVICES.read_text(),
        )
        self.assertIn("_ha_softphone_extension", websocket)
        self.assertNotIn("HA_SOFTPHONE_ENDPOINT_ENTITY_ID", sensor)
        self.assertNotIn("class HaSoftphoneEndpointSensor", sensor)
        self.assertNotIn("HA_SOFTPHONE_ENDPOINT_ENTITY_ID", peer_snapshot)
        self.assertNotIn("async_prune_ha_softphone_groups", sensor)
        self.assertNotIn("async_prune_ha_softphone_groups", websocket)
        self.assertNotIn("local_ha_seen = False", websocket)
        self.assertNotIn("HA_SOFTPHONE_GROUPS_UPDATED_EVENT", websocket)
        self.assertNotIn("HA_SOFTPHONE_GROUPS_UPDATED_EVENT", sensor)
        self.assertIn("def _clean_group_token", websocket)
        self.assertIn('.replace("|", " ")', websocket)
        self.assertIn('.replace(";", " ")', websocket)
        self.assertIn("[:32]", websocket)
        self.assertIn('for raw in str(value or "").split(",")', websocket)

    def test_phonebook_snapshot_keeps_enabled_softphones_without_connected_cards(
        self,
    ) -> None:
        peer_snapshot = PEER_SNAPSHOT.read_text()
        self.assertIn(
            "or endpoint.availability is EndpointAvailability.UNAVAILABLE",
            peer_snapshot,
        )
        self.assertNotIn(
            "endpoint.availability is EndpointAvailability.AVAILABLE",
            peer_snapshot,
        )
        self.assertNotIn("ha_endpoint_state", peer_snapshot)

    def test_ha_softphone_settings_use_phone_subentries_as_the_only_store(self) -> None:
        websocket = "\n".join(path.read_text() for path in BROWSER_PHONE_IMPLEMENTATION)
        self.assertIn('runtime["config_entry_id"]', websocket)
        self.assertIn("update_phone_subentry(", websocket)
        self.assertNotIn("_HA_SOFTPHONE_OPTION_KEYS", websocket)
        self.assertNotIn("HA_SOFTPHONE_STORE_KEY", websocket)
        self.assertNotIn("options={**entry.options, **persisted}", websocket)

        init_py = INIT.read_text()
        setup = init_py[
            init_py.index("async def async_setup_entry(") : init_py.index(
                "async def async_unload_entry("
            )
        ]
        self.assertIn("for subentry in phone_subentries(entry):", setup)
        self.assertIn("await _async_load_ha_softphone_store(", setup)
        self.assertIn("endpoint_id=endpoint.endpoint_id", setup)
        # Native identity and compatibility DTO loading are covered by the
        # account migration/transaction HA tests, without requiring a stored copy.

    def test_config_flow_has_no_softphone_group_or_ring_fallback_policy(self) -> None:
        config_flow = CONFIG_FLOW.read_text()
        strings = STRINGS_JSON.read_text()
        const = (ROOT / "custom_components" / "voip_stack" / "const.py").read_text()

        for token in (
            "CONF_RING_GROUP_FALLBACK",
            "CONF_HA_RING_GROUP",
            "CONF_HA_CONFERENCE_GROUP",
            "CONF_HA_CONFERENCE_RING",
            "ring_group_fallback",
            "ha_ring_group",
            "ha_conference_group",
            "ha_conference_ring",
        ):
            self.assertNotIn(token, config_flow)
            self.assertNotIn(token, strings)
            self.assertNotIn(token, const)

    def test_ha_softphone_can_join_conference_group_without_sip_self_invite(
        self,
    ) -> None:
        call_service = SOFTPHONE_ORIGINATE.read_text()
        self.assertIn("if route.action is RouteAction.GROUP:", call_service)
        self.assertIn("manager.start_ha_softphone(", call_service)
        self.assertIn("endpoint_id=endpoint_id", call_service)
        self.assertIn(".ring_conference_members_from_ha", call_service)
        self.assertIn("ring_members(route.entry, owner_call_id=call_id)", call_service)
        self.assertIn('"frame_audio": frame_audio', call_service)
        self.assertIn("registry.attach_media(call_id, conference_media)", call_service)
        self.assertNotIn("publish_phone_projection(", call_service)
        self.assertIn(
            "RouteAction.GROUP",
            call_service[call_service.index("if not use_trunk and") :],
        )

    def test_ha_softphone_starts_ring_group_without_sip_self_invite(self) -> None:
        runtime = self.endpoint_group_calls
        call_service = SOFTPHONE_ORIGINATE.read_text()
        self.assertIn(".start_ring_group_from_ha", call_service)
        self.assertIn("await start_ring_group(", call_service)
        self.assertIn('context=getattr(call, "context", None)', call_service)
        self.assertIn(
            "return",
            call_service[
                call_service.index('if group_type == "ring":') : call_service.index(
                    'if group_type == "conference":'
                )
            ],
        )
        self.assertIn(
            "pbx_runtime.start_ring_group_from_ha = routing.groups.start_ring_group_from_ha",
            self.source,
        )
        self.assertIn('registry.claim_endpoint(call_id, endpoint_id, role="source")', runtime)
        self.assertIn("registry.observe_leg(", runtime)
        self.assertIn("state=CallState.REMOTE_RINGING.value", runtime)
        start = runtime.index("async def start_ring_group_from_ha(")
        self.assertLess(runtime.index("registry.observe_leg(", start), runtime.index("await self.member_roster()", start))
        self.assertNotIn("publish_phone_projection(", runtime)
        self.assertIn("fmt.nominal_frame_bytes <= 1200", runtime)
        self.assertIn("browser_endpoint = browser_phone(self.hass, endpoint_id)", runtime)
        self.assertIn("origin_endpoint_id=endpoint_id", runtime)

    def test_ad_hoc_sip_uri_requires_admin_before_network_resolution(self) -> None:
        call_service = SOFTPHONE_ORIGINATE.read_text()
        route_guard = call_service.index("if route.reason is RouteReason.DIRECT_URI:")
        admin_check = call_service.index(
            "await async_require_service_admin(hass, call)"
        )
        parse_uri = call_service.index("uri = parse_sip_uri(route_uri)")

        self.assertLess(route_guard, admin_check)
        self.assertLess(admin_check, parse_uri)

    def test_account_audio_uses_the_common_sip_offer_planner(self) -> None:
        caller = ast.parse(SOFTPHONE_ORIGINATE.read_text())
        calls = [ast.unparse(node.func) for node in ast.walk(caller) if isinstance(node, ast.Call)]
        self.assertEqual(calls.count("_sip_target_rtp_audio_profile"), 1)
        self.assertNotIn("_device_formats", calls)
        self.assertNotIn("_roster_entry_formats", calls)
        body = _owner_source(ENDPOINT_ROUTING, "sip_target_rtp_audio_profile")
        planning = [ast.unparse(node.func) for node in ast.walk(ast.parse(body)) if isinstance(node, ast.Call)]
        self.assertEqual(planning.count("negotiator.sip_offer_plan"), 1)

    def test_phonebook_sensor_exposes_only_the_central_roster_for_the_card(
        self,
    ) -> None:
        routing = ENDPOINT_ROUTING.read_text()
        sensor = SENSOR.read_text()
        card = CARD_JS.read_text()

        self.assertNotIn('"tx_formats":', routing)
        self.assertNotIn('"rx_formats":', routing)
        self.assertIn('"group_type": group.group_type', routing)
        self.assertNotIn("def softphone_targets_from_roster", routing)
        self.assertNotIn("softphone_targets_json", sensor)
        self.assertNotIn("softphone_targets_json", card)
        self.assertIn("_targetFromRosterEntry(entry)", card)

    def test_ha_softphone_media_path_can_join_conference_without_card_logic(
        self,
    ) -> None:
        originate = SOFTPHONE_ORIGINATE.read_text()
        answer = SOFTPHONE_ANSWER.read_text()
        audio_ws = AUDIO_WS.read_text()
        termination = ENDPOINT_TERMINATION.read_text()

        self.assertIn('call_id.startswith("conference:")', answer)
        self.assertIn("manager.join_ha_softphone(", answer)
        self.assertIn("call_id=call_id", answer)
        self.assertIn("manager.start_ha_softphone(", originate)
        self.assertIn("endpoint_id=endpoint_id", originate)
        self.assertIn('"frame_audio": frame_audio', answer)
        self.assertIn('"frame_audio": frame_audio', originate)
        self.assertIn("registry.attach_media(call_id, conference_media)", originate)
        presentation, runtime, session = _projection_case(state="in_call", conference_room="Room")
        self.assertEqual(presentation.projection_details(runtime, session, "receiver")["scope"], "conference")
        self.assertIn('frame_audio=frame_audio', audio_ws)
        self.assertIn("_run_frame_audio_session", audio_ws)
        self.assertIn("lease.send(pcm)", audio_ws)
        self.assertNotIn("conference_queue", audio_ws)
        self.assertNotIn("push_ha_audio", self.conference)
        self.assertIn('f"conference_membership:{call_id}"', self.conference)
        self.assertIn("registry.own_resource(", self.conference)
        self.assertNotIn("conference_component", termination)
        self.assertIn("await room.leave(call_id, reason=reason)", self.conference)
        self.assertIn("self.forget_ha_call(call_id)", self.conference)
        card = CARD_JS.read_text()
        self.assertNotIn("conference_manager", card)
        self.assertNotIn("_ringConference", card)
        self.assertNotIn("_run_frame_audio_session", card)

    def test_conference_tracks_leg_roles_and_participant_lifetime(self) -> None:
        conference = (
            ROOT / "custom_components" / "voip_stack" / "conference.py"
        ).read_text()
        self.assertIn("role: str", conference)
        self.assertIn('role="owner" if was_empty else "manual"', conference)
        self.assertIn('role="auto_invited"', self.conference_ringing)
        self.assertNotIn('await self.close(reason="owner_left")', conference)
        self.assertNotIn("self._owner_call_id", conference)
        self.assertIn("port_reservation: RtpPortReservation", conference)

    def test_sip_endpoint_account_list_service_is_registered_and_documented(
        self,
    ) -> None:
        services = SERVICES.read_text()
        account_services = ACCOUNT_SERVICES.read_text()
        services_yaml = SERVICES_YAML.read_text()
        icons_json = ICONS_JSON.read_text()

        self.assertIn('handler_for("list_accounts")', services)
        self.assertIn("supports_response=SupportsResponse.ONLY", services)
        self.assertIn('"list_accounts": list_accounts', account_services)
        self.assertIn("list_accounts:", services_yaml)
        self.assertIn('"list_accounts"', icons_json)
        self.assertIn("SIP Endpoint Accounts", services_yaml)
        self.assertNotIn("persistent_notification", account_services)
        self.assertNotIn("SIP Softphone Account", services_yaml)
        self.assertNotIn("SIP Softphone Accounts", services_yaml)

    def test_add_contact_accepts_group_membership_metadata(self) -> None:
        services = SERVICES.read_text()
        services_yaml = SERVICES_YAML.read_text()

        self.assertIn('"conference_group"', services)
        self.assertIn('"conference_ring"', services)
        self.assertIn('"ring_group"', services)
        self.assertIn("conference_group:", services_yaml)
        self.assertIn("conference_ring:", services_yaml)
        self.assertIn("ring_group:", services_yaml)

    def test_registered_sip_endpoint_accounts_accept_group_membership_metadata(
        self,
    ) -> None:
        services = SERVICES.read_text()
        account_services = ACCOUNT_SERVICES.read_text()
        services_yaml = SERVICES_YAML.read_text()

        account_schema = services[
            services.index("sip_account_create_schema") : services.index(
                "sip_account_name_schema"
            )
        ]
        self.assertIn('"conference_group"', account_schema)
        self.assertIn('"conference_ring"', account_schema)
        self.assertIn('"ring_group"', account_schema)
        self.assertIn('"extension"', account_schema)
        self.assertIn("extension=str(call.data.get", account_services)
        self.assertIn('"extension": str(item.get("extension")', account_services)
        self.assertIn("conference_group=str(call.data.get", account_services)
        self.assertIn("conference_ring=bool(call.data.get", account_services)
        self.assertIn("ring_group=str(call.data.get", account_services)
        self.assertIn(
            "extension:", services_yaml[services_yaml.index("create_account:") :]
        )
        self.assertIn(
            "conference_group:", services_yaml[services_yaml.index("create_account:") :]
        )
        self.assertIn(
            "conference_ring:", services_yaml[services_yaml.index("create_account:") :]
        )
        self.assertIn(
            "ring_group:", services_yaml[services_yaml.index("create_account:") :]
        )

    def test_create_account_returns_generated_secret_without_publishing_it(
        self,
    ) -> None:
        account_services = ACCOUNT_SERVICES.read_text()
        create_account = account_services[
            account_services.index(
                "async def create_account("
            ) : account_services.index("async def remove_account(")
        ]
        self.assertNotIn("persistent_notification", create_account)
        self.assertIn('response["password"] = password', create_account)
        self.assertIn('"password_generated": generated_password', create_account)
        self.assertIn(
            'provided_password = str(call.data.get("password") or "")', create_account
        )
        self.assertNotIn(
            'provided_password = str(call.data.get("password") or "").strip()',
            create_account,
        )
        self.assertNotIn("_fire_call_event", create_account)

    def test_rotated_account_password_is_a_private_service_response(self) -> None:
        account_services = ACCOUNT_SERVICES.read_text()
        rotate = account_services[
            account_services.index(
                "async def rotate_account_password("
            ) : account_services.index("async def set_account_enabled(")
        ]
        self.assertNotIn("persistent_notification", rotate)
        self.assertNotIn("_fire_call_event", rotate)
        self.assertIn('return {"username": username, "password": password}', rotate)

    def test_ring_group_timeout_has_no_configurable_ha_fallback(self) -> None:
        config_flow = CONFIG_FLOW.read_text()
        strings = STRINGS_JSON.read_text()

        self.assertNotIn("CONF_RING_GROUP_FALLBACK", config_flow)
        self.assertNotIn(
            'SelectSelectorConfig(options=["reject", "answer_ha"])', config_flow
        )
        self.assertNotIn('"ring_group_fallback"', strings)
        self.assertNotIn("CONF_RING_GROUP_FALLBACK", self.source)
        self.assertNotIn(
            "_defer_invite_to_ha_softphone(invite, route_kind=GROUP_TYPE_RING",
            self.source,
        )


    def test_ring_group_treats_ha_member_as_parallel_contender(self) -> None:
        ring_group = self.ring_group + self.group_candidates + self.ring_group_fork
        self.assertIn(
            "await async_prepare_group_candidates(",
            self.ring_group,
        )
        self.assertIn("browser_legs: list[BrowserLeg]", ring_group)
        self.assertIn("runtime.browser_leg_for_member(", ring_group)
        browser_lookup = ring_group.split(
            "browser_leg = runtime.browser_leg_for_member(",
            1,
        )[1].split(")", 1)[0]
        for argument in ("member", "peers", "roster_entries"):
            self.assertIn(argument, browser_lookup)
        self.assertIn('role="group_candidate"', ring_group)
        self.assertIn("registry.observe_leg(", ring_group)
        browser_candidates = _owner_source(GROUP_CANDIDATES.with_name("ring_group.py"), "publish_browser_candidates_ringing")
        self.assertIn("state=CallState.RINGING.value", browser_candidates)
        self.assertIn("generation=session.generation", browser_candidates)
        self.assertIn("async def _wait_browser()", ring_group)
        self.assertIn(
            'control_candidate_id = "browser:route-control"',
            ring_group,
        )
        self.assertIn("DialCandidate(", ring_group)
        self.assertIn("_dial_control", ring_group)
        for source in (self.ring_group, SOFTPHONE_ANSWER.read_text()):
            self.assertIn("await prepare_browser_answer_media(", source)
            self.assertIn("prepared.commit(publish=", source)
        common = SOFTPHONE_ANSWER.with_name("browser_answer_media.py").read_text()
        self.assertIn("with SessionHandoff(self.registry, self.session):", common)
        self.assertIn("self.registry.attach_media(self.session.call_id, self.media)", common)
        self.assertIn("self.connection.commit()", common)
        self.assertIn("self.connection.rollback_activation()", common)


    def test_initial_automation_can_select_the_default_ha_phone(self) -> None:
        forward = self.forward_admission
        self.assertIn(
            "not self.request.initial_selection\n"
            "            and plan.browser_endpoint is not None\n"
            "            and plan.browser_endpoint.endpoint_id == session_endpoint_id",
            forward,
        )

    def test_ring_group_simultaneous_results_are_deterministic(self) -> None:
        ring_group = self.ring_group
        fork_source = (
            ROOT / "custom_components" / "voip_stack" / "dial_fork.py"
        ).read_text()
        self.assertIn("run_owned_ring_group_fork(", ring_group)
        self.assertEqual(self.ring_group_fork.count("DialForkController("), 1)
        self.assertIn("strategy=ring_policy.strategy", ring_group)
        self.assertIn(
            "sorted(candidates, key=lambda item: (item.tier, item.order, item.candidate_id))",
            fork_source,
        )
        self.assertIn("completed_controls", fork_source)
        self.assertIn("DialDisposition.SOURCE_CANCELLED", fork_source)
        arbitration_start = fork_source.index("while pending_controls:")
        self.assertIn(
            "if branch_result is None and branch_task.done():",
            fork_source[arbitration_start:],
        )
        self.assertLess(
            fork_source.index("completed_controls", arbitration_start),
            fork_source.index(
                "result = branch_result or await branch_task",
                arbitration_start,
            ),
        )
        self.assertIn("reduce_dial_failures(failures)", fork_source)

    def test_ring_group_winner_clears_pending_route_before_active_hangup(self) -> None:
        ring_group = self.ring_group
        browser_winner = ring_group[
            ring_group.index(
                "if browser_winner and isinstance(winner, BrowserLeg):"
            ) : ring_group.index("if not isinstance(winner, OutboundLeg):")
        ]
        self.assertIn("_take_pending_route(hass, invite.call_id)", browser_winner)
        bridge_index = ring_group.index("committed = await async_commit_outbound_bridge(")
        self.assertNotEqual(
            ring_group.rfind(
                "_take_pending_route(hass, invite.call_id)",
                0,
                bridge_index,
            ),
            -1,
        )

        hangup = SOFTPHONE_TERMINATION.read_text()
        self.assertIn('future = routes[call_id].get("future")', hangup)
        self.assertIn("if future is not None and future.done():", hangup)
        self.assertIn("take_pending_route(hass, call_id)", hangup)

    def test_ring_group_ha_winner_publishes_connected_party_to_esp_mirrors(
        self,
    ) -> None:
        ring_group = self.ring_group
        ha_winner = ring_group[
            ring_group.index(
                "if browser_winner and isinstance(winner, BrowserLeg):"
            ) : ring_group.index("if not isinstance(winner, OutboundLeg):")
        ]
        self.assertIn("connected_party = winner.name", ha_winner)
        self.assertIn("dest_endpoint_id=winner.endpoint_id", ha_winner)
        self.assertIn("registry.observe_leg(", ha_winner)
        self.assertNotIn("publish_bridge_projection(", ha_winner)
        presentation, runtime, session = _projection_case(state="in_call", callee="RG Casa",
            route_kind="ring", dialed_target="RG Casa", dest_endpoint_id="receiver")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(details["peer_name"], "Desk")
        self.assertEqual(details["dialed_target"], "RG Casa")
        self.assertEqual(details["connected_party"], "Desk")
        self.assertEqual(details["answered_by"], "Desk")

    def test_ring_group_external_winner_publishes_connected_party(self) -> None:
        ring_group = self.ring_group
        winner_start = ring_group.index("dialed_target = entry.display_name or invite.target")
        external_winner = ring_group[
            winner_start : ring_group.index("except asyncio.CancelledError:", winner_start)
        ]

        self.assertIn(
            "dialed_target = entry.display_name or invite.target", external_winner
        )
        # The approved display contract keeps the remote name or account
        # label; the raw winning member remains only the routing fallback.
        self.assertIn("connected_party = counterpart_display(", external_winner)
        self.assertIn("winner.client.connected_party, fallback=winner.member or invite.target", external_winner)
        self.assertIn("endpoint=endpoint_directory(hass).get(winner.endpoint_id)", external_winner)
        self.assertIn("display_name=connected_display_name(winner.client)", external_winner)
        self.assertNotIn('connected_party = str(winner.member or "").strip()', external_winner)
        self.assertIn("async_commit_outbound_bridge(", external_winner)
        self.assertIn("callee=dialed_target", external_winner)
        self.assertIn("connected_party=connected_party", external_winner)
        self.assertIn("session.update_metadata(connected_party=connected_party", external_winner)
        self.assertNotIn("publish_bridge_projection(", external_winner)
        self.assertIn("if ha_origin:", external_winner)
        self.assertIn("local_endpoint_id=origin_endpoint_id", external_winner)
        self.assertIn('"endpoint_id": data.local_endpoint_id', self.outbound_bridge_commit)
        self.assertIn("endpoint_id=origin_endpoint_id", external_winner)
        self.assertIn("registry.observe_leg(", external_winner)
        self.assertIn("origin_endpoint_id", external_winner)
        self.assertNotIn("session_device_id=origin_device_id", external_winner)
        self.assertIn("if ha_origin:", external_winner)

        presentation, runtime, session = _projection_case(state="in_call", callee="RG Casa",
            route_kind="ring", dialed_target="RG Casa", connected_party="Remote display name",
            connected_display_name="Remote display name")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(details["dialed_target"], "RG Casa")
        self.assertEqual(details["connected_party"], "Remote display name")
        self.assertEqual(details["answered_by"], "Remote display name")
        self.assertEqual(details["peer_name"], "Remote display name")

        state = "\n".join((_owner_source(BROWSER_PHONE_PROJECTION, "_ha_softphone_state"),
                            _owner_source(BROWSER_PHONE_RUNTIME, "_publish_ha_softphone_state")))
        self.assertIn('"dialed_target": dialed_target', state)
        self.assertIn('"last_terminal_dialed_target", ""', state)
        call_fields = _owner_source(BROWSER_PHONE_DATA, "_CALL_SCOPED_SOFTPHONE_FIELDS")
        for field in ("connected_party", "answered_by"):
            self.assertIn(f'"{field}": store.get("{field}", "")', state)
            self.assertIn(f'"{field}",', call_fields)

    def test_esp_origin_forward_to_same_source_host_is_rejected(self) -> None:
        self.assertIn("and sip_endpoints_equal(", self.inbound_bridge)
        self.assertIn("invite.source_host,", self.inbound_bridge)
        self.assertIn("invite.source_port,", self.inbound_bridge)
        self.assertIn('"Busy Here"', self.inbound_bridge)
        self.assertIn("decline_reason=TerminalReason.BUSY.value", self.inbound_bridge)

    def test_local_loop_detection_uses_host_and_listener_port(self) -> None:
        helper = self.endpoint_routing[
            self.endpoint_routing.index(
                "def is_local_listener_uri("
            ) : self.endpoint_routing.index("def logical_endpoint_for_member(")
        ]
        self.assertIn("uri.host == local_ip", helper)
        self.assertIn(
            "int(uri.port or sip_port) == int(sip_port)",
            helper,
        )
        self.assertIn(
            "self.route_resolver.is_local_listener_uri(uri)",
            self.endpoint_dialing,
        )

    def test_softphone_settings_changes_do_not_emit_call_lifecycle_events(self) -> None:
        websocket = "\n".join(path.read_text() for path in BROWSER_PHONE_IMPLEMENTATION)
        # Preserve every original node between settings and runtime diagnostics.
        group_update = "\n".join([
            *(_owner_source(BROWSER_PHONE_RUNTIME, name) for name in (
                "async_set_ha_softphone_settings", "_async_shutdown_all",
                "_async_load_ha_softphone_store", "_async_save_ha_softphone_store")),
            *(_owner_source(BROWSER_PHONE_DATA, name) for name in (
                "_ha_softphone_dnd", "_MEDIA_COUNTER_KEYS",
                "_CALL_SCOPED_SOFTPHONE_FIELDS")),
            _owner_source(BROWSER_PHONE_PROJECTION, "_runtime_counter"),
        ])
        init_py = INIT.read_text()
        dnd_service = init_py[
            init_py.index("async def _handle_set_dnd_service(") : init_py.index(
                "async def _handle_set_ha_softphone_settings_service("
            )
        ]
        settings_service = init_py[
            init_py.index(
                "async def _handle_set_ha_softphone_settings_service("
            ) : init_py.index("async def _handle_sip_call_target_service(")
        ]

        self.assertNotIn("_fire_call_event", group_update)
        # Clearing conference membership is covered through the production
        # setter in test_account_settings_transactions_ha.py.
        self.assertNotIn("websocket_set_ha_softphone_dnd", websocket)
        self.assertNotIn("websocket_set_ha_softphone_groups", websocket)
        self.assertNotIn("websocket_set_ha_softphone_settings", websocket)
        self.assertNotIn("_fire_call_event", dnd_service)
        self.assertNotIn("_fire_call_event", settings_service)

    def test_softphone_state_has_a_dedicated_derived_stream(self) -> None:
        websocket = WEBSOCKET_API.read_text()
        self.assertIn(
            'HA_SOFTPHONE_STATE_EVENT = "voip_stack.ha_softphone_state"',
            (ROOT / "custom_components" / "voip_stack" / "const.py").read_text(),
        )
        self.assertIn(
            'WS_TYPE_SUBSCRIBE_HA_SOFTPHONE = f"{DOMAIN}/subscribe_ha_softphone_state"',
            websocket,
        )
        self.assertIn("def _publish_ha_softphone_state(", BROWSER_PHONE_RUNTIME.read_text())
        self.assertIn("def websocket_subscribe_ha_softphone_state(", websocket)
        fire_event = (ROOT / "custom_components" / "voip_stack" / "call_events.py").read_text()
        self.assertIn('event["scope"] = scope', fire_event)
        self.assertNotIn('event.get("scope") or scope', fire_event)

        terminal = "\n".join(_owner_source(BROWSER_PHONE_RUNTIME, name) for name in (
            "_set_ha_softphone_call_state", "_reset_ha_softphone_store"))
        self.assertIn("if terminal and state != CallState.IDLE.value:", terminal)
        self.assertIn('store["state"] = CallState.IDLE.value', terminal)
        self.assertLess(
            terminal.index('_fire_call_event(hass, payload, "session")'),
            terminal.index("if terminal and state != CallState.IDLE.value:"),
        )
        self.assertLess(
            terminal.index("if terminal and state != CallState.IDLE.value:"),
            terminal.index(
                "_publish_ha_softphone_state(hass, endpoint_id=endpoint_id)"
            ),
        )

        release = _owner_source(BROWSER_PHONE_RUNTIME.with_name("participant_control.py"), "release_browser_participant")
        self.assertIn("registry.release_endpoint_claim(", release)
        self.assertIn("registry.observe_leg(", release)
        self.assertIn("with registry.state_operation():", release)
        self.assertIn("session.browser_participant(endpoint_id)", release)
        self.assertIn("CallActivityKind.PARTICIPANT_RELEASED", release)
        self.assertIn("cause=cause, destination=destination", release)
        self.assertNotIn("_ha_softphone_store", release)
        self.assertNotIn("def _release_ha_softphone_claim", BROWSER_PHONE_RUNTIME.read_text())
        from tests.voip_phase1_support import _load_intercom_module
        activity = _load_intercom_module("call_activity")
        cause = _load_intercom_module("fsm").TerminalReason.FORWARDED
        presentation = _load_intercom_module("call_presentation")
        details = presentation.activity_details(activity.CallActivity(1,
            activity.CallActivityKind.PARTICIPANT_RELEASED, cause=cause, destination="Desk"))
        self.assertEqual(details["reason"], cause)
        self.assertEqual(details["destination"], "Desk")

    def test_explicit_browser_selector_returns_registry_canonical_id(self) -> None:
        selector = _owner_source(BROWSER_PHONE_DATA, "_endpoint_id_from_selector")
        self.assertIn(
            "resolved_id = endpoint.endpoint_id",
            selector,
        )
        self.assertIn("endpoint = preferred_browser_phone(hass)", selector)
        self.assertNotIn("return DEFAULT_ENDPOINT_ID", selector)

    def test_phone_subentry_live_sync_has_no_default_endpoint_sensor(self) -> None:
        update_listener = self.config_entry_runtime[
            self.config_entry_runtime.index(
                "async def async_config_entry_updated("
            ) :
        ]
        self.assertNotIn("ha_endpoint_sensor", update_listener)


    def test_route_requests_expose_pbx_ingress_provenance(self) -> None:
        snapshot = _owner_source(AUTOMATION_ROUTING, "route_window_snapshot")
        self.assertIn('"ingress": "trunk" if trunk_invite else "extension"', snapshot)
        self.assertIn('trunk_invite=session.metadata.get("ingress") == "trunk"', self.routing_window)
        from tests.voip_phase1_support import _load_intercom_module
        module = _load_intercom_module("automation_routing")
        for origin in ("trunk", "extension"):
            with self.subTest(origin=origin):
                _presentation, runtime, session = _projection_case(ingress=origin)
                original = session.token
                session.update_metadata(connected_party="Forwarded destination")
                self.assertEqual(runtime.sip.event_fields(session.call_id, session.state)["ingress"], origin)
                self.assertEqual(module.canonical_call_origin(origin, "conference"), origin)
                self.assertEqual(session.token, original)


    def test_automation_group_destination_reenters_canonical_dispatch(self) -> None:
        on_invite = self.invite_router
        tree = ast.parse(on_invite)
        override = next(node for node in ast.walk(tree) if isinstance(node, ast.If)
                        and ast.unparse(node.test) == "route_action != 'answer_ha'")
        group = next(node for node in ast.walk(override) if isinstance(node, ast.If)
                     and ast.unparse(node.test) == "decision.action is RouteAction.GROUP")
        group_dispatch = ast.get_source_segment(on_invite, group)
        self.assertIn("return await route_local_group(", group_dispatch)
        self.assertIn("runtime.run_ring_group_call(", self.inbound_local)
        self.assertIn("conference_manager(", self.inbound_local)
        self.assertIn("routed_invite = replace(", group_dispatch)

    def test_ha_origin_ring_group_uses_local_media_without_sip_answer(self) -> None:
        self.assertIn("local_source=ha_origin", self.ring_group)
        self.assertIn("if policy.local_source:", self.outbound_bridge_commit)
        self.assertIn("DirectBrowserConnection(hass, audio", self.outbound_bridge_commit)
        self.assertNotIn("build_local_client_relay(", self.outbound_bridge_commit)
        self.assertIn("build_invite_client_relay(", self.outbound_bridge_commit)
        self.assertIn(
            "if not policy.response_already_sent and not policy.local_source:",
            self.outbound_bridge_commit,
        )

    def test_offline_browser_remains_a_logical_ringing_destination(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        model = _load_intercom_module("phone_endpoint")
        admission = _load_intercom_module("endpoint_admission")
        for kind in ("browser", "sip_account", "esphome"):
            with self.subTest(kind=kind):
                endpoint = model.PhoneEndpoint("receiver", "Desk", kind, availability="offline")
                rejection = admission.inbound_phone_rejection(endpoint, "offered-call")
                if kind == "browser":
                    self.assertIsNone(rejection, "Absent card presence must not prevent logical ringing")
                else:
                    self.assertEqual(rejection.status, 480)
                    self.assertEqual(rejection.decline_reason, "target_unreachable")
                disabled = model.PhoneEndpoint("receiver", "Desk", kind, availability="unavailable")
                self.assertEqual(admission.inbound_phone_rejection(disabled, "offered-call").decline_reason,
                    "target_disabled")
        self.assertNotIn("endpoint.kind", self.inbound_targets)





    def test_every_sip_bridge_registration_has_a_lifecycle_owner(self) -> None:
        missing: list[str] = []
        registrations = 0
        component = ROOT / "custom_components" / "voip_stack"
        for path in component.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "register_bridge"
                ):
                    continue
                registrations += 1
                if not any(
                    keyword.arg == "lifecycle_task" for keyword in node.keywords
                ):
                    missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
        self.assertGreater(registrations, 0)
        self.assertEqual(missing, [])
        self.assertNotIn("registry.register_bridge(", self.call_forwarder)
        self.assertNotIn("registry.register_bridge(", self.ring_group)


    def test_config_entry_reload_restores_runtime_event_listeners(self) -> None:
        init_py = INIT.read_text()
        setup = init_py[
            init_py.index("async def _async_setup_shared(") : init_py.index(
                "async def async_setup("
            )
        ]
        initialized = setup[
            setup.index("if registration.initialized:") : setup.index(
                "registration.initialized = True"
            )
        ]
        self.assertIn("_register_esp_state_event_bridge(hass)", initialized)


    def test_preanswered_forward_failure_resumes_ha_ringing(self) -> None:
        forward = self.call_forwarder
        self.assertIn(
            'or self.registry.resource_for(call_id, "preanswered") is not None',
            self.forward_admission,
        )
        self.assertIn("resume_callee=original_callee", forward)
        self.assertIn("async_abort_route(", forward)
        self.assertIn("resume_browser_offer(self.runtime, source.invite", forward)
        resume = _owner_source(CALL_FORWARDER.with_name("browser_source_control.py"), "resume_browser_offer")
        self.assertIn('last_sip_event="ROUTE_RESUME"', resume)
        self.assertIn("runtime.defer_invite_to_softphone(invite", resume)
        rollback = _owner_source(CALL_FORWARDER.with_name("route_abort.py"), "async_abort_route")
        # Admission checks are shared across the initial operation and every
        # suspension boundary. Keep checking the actual owner predicate, not
        # the previous inline spelling; test_route_abort exercises successor
        # generation, control, route admission and consumed-route races.
        self.assertIn("if not context.current(active_control):", rollback)
        admission = _owner_source(CALL_FORWARDER.with_name("route_abort.py"), "RouteAbortContext")
        self.assertIn("session.control is (control if control is not None else self.route_control)", admission)
        self.assertIn("generation=session.generation) is session", admission)
        self.assertIn("session.artifacts.route_token is self.route_token", admission)
        self.assertIn("control=context.resume_control", rollback)
        self.assertIn("callee=context.resume_callee", rollback)
        self.assertIn("result = context.publish_resume()", rollback)

    def test_in_dialog_dtmf_uses_the_canonical_call_envelope(self) -> None:
        bridge = self.dtmf_events
        for field in (
            '"schema_version": CALL_EVENT_SCHEMA_VERSION',
            '"actor": "sip_bridge"',
            '"ingress": call_origin',
            '"event_type": "dtmf"',
            '"automation_control": "ha_anchored"',
            "registry.event_fields(call_id, state)",
        ):
            self.assertIn(field, bridge)

    def test_route_request_publishes_a_canonical_connecting_state(self) -> None:
        self.assertIn("registry = call_registry(hass)", self.inbound_automation)
        self.assertIn("session = registry.upsert(", self.inbound_automation)
        self.assertIn("state=CallState.CONNECTING.value", self.inbound_automation)
        self.assertIn("await request_route_window(", self.inbound_automation)
        self.assertNotIn("publish_bridge_projection(", self.routing_window)
        self.assertNotIn("CallProjectionEvent.bridge(", self.inbound_automation)
        self.assertIn("CallActivityKind.ROUTE_REQUESTED", self.routing_window)
        self.assertIn("route_request=True", self.presentation)
        self.assertIn('phase="route_decision"', self.presentation)
        self.assertNotIn('"route_requested",\n                caller=', self.inbound_automation)

    def test_connecting_route_request_maps_to_native_event_type(self) -> None:
        self.assertEqual(
            self.automation_routing.automation_event_type(
                {
                    "state": "connecting",
                    "direction": "incoming",
                    "route_request": True,
                }
            ),
            "route_requested",
        )

    def test_call_state_sensor_accepts_terminal_for_its_active_call(self) -> None:
        sensor = SENSOR.read_text()
        self.assertIn("and call_id != self._active_call_id", sensor)
        self.assertIn('if terminal and terminal_reason != "forwarded":', sensor)
        self.assertIn(
            "not terminal\n            and call_id == self._active_call_id",
            sensor,
        )

    def test_inbound_bridge_publishes_remote_ringing_with_direction(self) -> None:
        bridge = self.inbound_bridge[self.inbound_bridge.rindex('if result == "ringing":') :]
        self.assertIn("CallState.REMOTE_RINGING.value", bridge)
        self.assertIn("registry.transition(", bridge)
        from tests.voip_phase1_support import _load_intercom_module
        phone = _load_intercom_module("phone_endpoint").PhoneEndpoint
        presentation, runtime, session = _projection_case(state="remote_ringing", source_endpoint_id="native-source")
        runtime.endpoints.register(phone("native-source", "SIP source", "sip_account", availability="available"))
        runtime.sip.claim_endpoint(session.call_id, "native-source", role="source")
        runtime.sip.observe_leg(session.call_id, "native-wire", role="caller",
            endpoint_id="native-source", state="in_call")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(details["direction"], "incoming")
        self.assertEqual(details["sip_status_code"], 180)

    def test_assist_bridge_preserves_source_direction(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        phone = _load_intercom_module("phone_endpoint").PhoneEndpoint
        for kind, expected in (("browser", "outgoing"), ("trunk", "incoming"),
                               ("sip_account", "incoming"), ("esphome", "incoming")):
            with self.subTest(source=kind):
                origin = "trunk" if kind == "trunk" else "extension"
                presentation, runtime, session = _projection_case(state="in_call", callee="Assist",
                    source_endpoint_id="source" if kind != "trunk" else "", ingress=origin)
                if kind != "trunk":
                    runtime.endpoints.register(phone("source", "Source", kind, availability="available"))
                    runtime.sip.claim_endpoint(session.call_id, "source", role="source")
                runtime.sip.observe_leg(session.call_id, "browser:source" if kind == "browser" else "source-wire",
                    role="ha_softphone" if kind == "browser" else "trunk" if kind == "trunk" else "caller",
                    endpoint_id="source" if kind != "trunk" else "", state="in_call")
                runtime.sip.add_leg(session.call_id, "assist-leg", role="assist", state="in_call")
                self.assertEqual(presentation.projection_details(runtime, session)["direction"], expected)
                self.assertEqual(runtime.sip.event_fields(session.call_id, session.state)["ingress"], origin)
                if kind != "trunk":
                    self.assertEqual(presentation.projection_details(runtime, session, "source")["direction"], "outgoing")
        self.assertNotIn("publish_bridge_projection", self.assist_endpoint)

    def test_direct_ha_alias_resolves_through_phonebook_name(self) -> None:
        router = ast.unparse(ast.parse(_owner_source(BACKEND.with_name("endpoint_call_routing.py"), "inbound_route_decision")))
        self.assertIn("route_target = invite.routing_target", router)
        self.assertIn(
            "target = home_phone_name(dialer.hass) if dialer.route_resolver.is_ha_target(route_target) else route_target",
            router,
        )



    def test_assist_handoff_preserves_session_transport_provenance(self) -> None:
        self.assertIn('existing_metadata.get("ingress")', self.assist_endpoint)
        self.assertIn('existing_metadata.get("origin")', self.assist_endpoint)
        self.assertIn("ingress=call_ingress", self.assist_endpoint)
        self.assertIn("origin=call_ingress", self.assist_endpoint)

    def test_route_override_publishes_resolved_callee(self) -> None:
        route = self.invite_router[self.invite_router.index("resolved_callee = str(") :]
        self.assertIn("callee=resolved_callee", route)
        self.assertIn("callee=resolved_callee", self.inbound_bridge)
        presentation, runtime, session = _projection_case(callee="Resolved desk", dialed_target="601")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(session.callee, "Resolved desk")
        self.assertEqual(details["peer_name"], "Resolved desk")
        self.assertEqual(details["dialed_target"], "601")

    def test_softphone_snapshot_exposes_video_rtp_diagnostics(self) -> None:
        counters = "\n".join(_owner_source(BROWSER_PHONE_DATA, name) for name in (
            "_MEDIA_COUNTER_KEYS", "_CALL_SCOPED_SOFTPHONE_FIELDS"))
        for name in (
            "video_rtp_tx_packets",
            "video_rtp_rx_packets",
            "video_rtp_dropped_packets",
            "video_drop_addr",
            "video_drop_payload_type",
            "video_drop_error",
            "video_reordered_packets",
            "video_lost_packets",
            "video_duplicate_packets",
            "video_symmetric_rtp_keepalives",
            "video_symmetric_rtp_keepalive_payload_type",
            "video_access_unit_queue_max",
            "video_access_unit_queue_drops",
            "video_browser_keyframe_requests",
            "video_rtcp_rx_packets",
            "video_rtcp_tx_packets",
            "video_rtcp_pli_rx",
            "video_rtcp_fir_rx",
            "video_rtcp_keyframe_requests_to_browser",
            "video_jpeg_normalized",
            "video_jpeg_normalizer_errors",
        ):
            self.assertIn(f'"{name}"', counters)
        self.assertIn('"media_debug": media_debug',
                      _owner_source(BROWSER_PHONE_PROJECTION, "_ha_softphone_state"))

    def test_video_reinvite_resets_generation_owned_media_state(self) -> None:
        owner = ROOT / "custom_components" / "voip_stack"
        video_ws = (owner / "video_ws_view.py").read_text()
        generation_worker = (owner / "video_receive_generation.py").read_text()
        media_update = MEDIA_RENEGOTIATION.read_text()
        start = media_update.index("async def _commit_softphone_update()")
        commit = media_update[
            start : media_update.index("return SipInviteResult(", start)
        ]
        self.assertIn("registry.clear_video_parameter_sets(call_id)", commit)
        self.assertIn("video_update = await prepare_video_session_update(", media_update)
        self.assertIn("video_update.validate()", media_update)
        self.assertIn("video_update.commit()", commit)
        self.assertIn("await video_update.finalize()", commit)
        self.assertIn("await video_update.rollback()", commit)
        self.assertLess(commit.index("_validate_softphone_update()"), commit.index("audio_update.commit(notify=False)"))
        self.assertIn("validate=_validate_softphone_update", media_update)
        self.assertIn(
            "[*parameter_sets, *_sdp_parameter_sets(browser_format)]",
            (ROOT / "custom_components" / "voip_stack" / "video_ws_frames.py").read_text()
        )
        self.assertIn("updates = VideoGenerationUpdates(", video_ws)
        self.assertIn("asyncio.create_task(updates.run())", video_ws)
        self.assertIn("self.outbound_clock.reset_browser()", generation_worker)
        self.assertIn("self.state.applied_media_generation = generation", generation_worker)
        self.assertIn("observed_generation = int(self.session.media_generation)", generation_worker)

    def test_declined_rtcp_mux_is_not_used_by_media_runtime(self) -> None:
        listener = (
            ROOT / "custom_components" / "voip_stack" / "sip_server_invite.py"
        ).read_text()
        client = (
            ROOT / "custom_components" / "voip_stack" / "sip_client.py"
        ).read_text()
        legacy = 'remote_video_rtcp_mux=(bool(remote_video["rtcp_mux"])'
        self.assertNotIn(legacy, listener)
        self.assertNotIn(legacy, client)
        self.assertIn("RemoteMediaTarget.from_section(", listener)
        self.assertIn("RemoteMediaTarget.from_section(", client)
        self.assertIn("rtcp_mux=False", listener)
        self.assertIn("rtcp_mux=False", client)
        self.assertIn("as_remote_video_fields()", listener)
        self.assertIn("as_remote_video_fields()", client)


if __name__ == "__main__":
    unittest.main()
