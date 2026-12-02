#!/usr/bin/env python3
"""Backend contract checks for the HA SIP softphone."""

from __future__ import annotations

import ast
import re
import textwrap
import unittest
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.architecture
INIT = ROOT / "custom_components" / "voip_stack" / "__init__.py"
ENDPOINT_GROUP_CALLS = ROOT / "custom_components" / "voip_stack" / "endpoint_group_calls.py"
INVITE_ROUTER = ROOT / "custom_components" / "voip_stack" / "invite_router.py"
INBOUND_BRIDGE = (
    ROOT / "custom_components" / "voip_stack" / "inbound_routing" / "bridge.py"
)
RING_GROUP_ORCHESTRATOR = (
    ROOT / "custom_components" / "voip_stack" / "ring_group_orchestrator.py"
)
MEDIA_RENEGOTIATION = (
    ROOT / "custom_components" / "voip_stack" / "media_renegotiation.py"
)
OUTBOUND_LIFECYCLE = ROOT / "custom_components" / "voip_stack" / "outbound_lifecycle.py"
ESPHOME_STATE_BRIDGE = (
    ROOT / "custom_components" / "voip_stack" / "esphome_state_bridge.py"
)
CALL_SCOPE = ROOT / "custom_components" / "voip_stack" / "call_scope.py"
SERVICE_ENDPOINTS = ROOT / "custom_components" / "voip_stack" / "service_endpoints.py"
SIP_BRIDGE = ROOT / "custom_components" / "voip_stack" / "sip_bridge.py"
SERVICES = ROOT / "custom_components" / "voip_stack" / "services.py"
ENDPOINT_ROUTING = ROOT / "custom_components" / "voip_stack" / "endpoint_routing.py"
SENSOR = ROOT / "custom_components" / "voip_stack" / "sensor.py"
VIDEO_WS = ROOT / "custom_components" / "voip_stack" / "video_ws_view.py"
CONFIG_FLOW = ROOT / "custom_components" / "voip_stack" / "config_flow.py"
CONFIG_ENTRY_RUNTIME = (
    ROOT / "custom_components" / "voip_stack" / "config_entry_runtime.py"
)
SOFTPHONE_TERMINATION = (
    ROOT / "custom_components" / "voip_stack" / "softphone_termination.py"
)
SOFTPHONE_ANSWER = ROOT / "custom_components" / "voip_stack" / "softphone_answer.py"
SOFTPHONE_ORIGINATE = (
    ROOT / "custom_components" / "voip_stack" / "softphone_originate.py"
)
CALL_PROJECTION = ROOT / "custom_components" / "voip_stack" / "call_projection.py"


def _function_body(source: str, function_name: str) -> str:
    match = re.search(
        rf"\n(?:async def|def) {re.escape(function_name)}\([^)]*\)(?: -> [^:]+)?:",
        source,
    )
    if not match:
        raise AssertionError(f"function {function_name} not found")
    start = match.end()
    next_def = re.search(r"\n(?:async def|def) \w+\(", source[start:])
    end = start + next_def.start() if next_def else len(source)
    return source[start:end]


def _nested_function(source: str, name: str) -> str:
    node = next(node for node in ast.walk(ast.parse(source))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
    return ast.get_source_segment(source, node)


class HaSoftphoneBackendContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.source = INIT.read_text()
        cls.outbound_lifecycle = OUTBOUND_LIFECYCLE.read_text()
        cls.esphome_state_bridge = ESPHOME_STATE_BRIDGE.read_text()
        cls.call_scope = CALL_SCOPE.read_text()
        cls.service_endpoints = SERVICE_ENDPOINTS.read_text()
        cls.config_entry_runtime = CONFIG_ENTRY_RUNTIME.read_text()
        cls.softphone_termination = SOFTPHONE_TERMINATION.read_text()
        cls.softphone_answer = SOFTPHONE_ANSWER.read_text()
        cls.softphone_originate = SOFTPHONE_ORIGINATE.read_text()

    def test_hangup_does_not_depend_on_card_side_inference(self) -> None:
        body = _function_body(self.softphone_termination, "async_hangup_browser_call")
        self.assertNotIn("card", body.lower())
        self.assertNotIn("frontend", body.lower())

    def test_inbound_bridge_completion_does_not_mutate_ha_softphone(self) -> None:
        bridge_path = _function_body(INBOUND_BRIDGE.read_text(), "route_sip_bridge")
        self.assertIn("async_commit_outbound_bridge(", bridge_path)
        self.assertIn("registry.register_bridge(", bridge_path)
        for forbidden in ("_set_ha_softphone_call_state(", "publish_phone_projection(",
                          "publish_bridge_projection(", "_ha_softphone_store("):
            self.assertNotIn(forbidden, bridge_path)

    def test_ha_softphone_busy_excludes_bridge_runtime_maps(self) -> None:
        ws = (
            ROOT / "custom_components" / "voip_stack" / "browser_phone_projection.py"
        ).read_text()
        state_body = _function_body(ws, "_ha_softphone_state")
        busy_expr = state_body.split('"busy":', 1)[1].split(",", 1)[0]
        self.assertIn("session_device_id", busy_expr)
        self.assertNotIn("pending_transactions", busy_expr)
        self.assertNotIn("active_dialogs", busy_expr)

    def test_shutdown_revokes_media_owners_without_rebinding_maps(self) -> None:
        ws = (
            ROOT / "custom_components" / "voip_stack" / "browser_phone_runtime.py"
        ).read_text()
        body = _function_body(ws, "_async_shutdown_all")
        self.assertIn("async_revoke_media_owners", body)
        self.assertIn("await asyncio.gather(*owner_shutdowns)", body)
        self.assertNotIn('bucket.pop("audio_ws_owners"', body)
        self.assertNotIn('bucket.pop("video_ws_owners"', body)

    def test_shutdown_does_not_cancel_inflight_executor_capture_writes(self) -> None:
        ws = (
            ROOT / "custom_components" / "voip_stack" / "browser_phone_runtime.py"
        ).read_text()
        body = _function_body(ws, "_async_shutdown_all")
        capture_cleanup = body.split("capture_tasks =", 1)[1].split(
            "store = _ha_softphone_store", 1
        )[0]
        self.assertIn("await asyncio.wait(capture_tasks, timeout=2.0)", capture_cleanup)
        self.assertIn("will finish in background", capture_cleanup)
        self.assertNotIn("task.cancel()", capture_cleanup)
        self.assertIn("_reset_ha_softphone_store(", body)
        self.assertIn('event="shutdown"', body)
        self.assertNotIn("_set_ha_softphone_call_state(", body)
        self.assertNotIn(
            "_fire_call_event",
            _function_body(ws, "_reset_ha_softphone_store"),
        )
        self.assertIn("media.debug_capture_tasks", body)

    def test_topology_details_are_exposed_only_in_debug_mode(self) -> None:
        ws = (
            ROOT / "custom_components" / "voip_stack" / "browser_phone_projection.py"
        ).read_text()
        state_body = _function_body(ws, "_ha_softphone_state")
        for key in ("rtp_relays", "sip_client_dialogs", "sip_trunk"):
            self.assertIn(
                f'"{key}": runtime["{key}"] if debug_mode else {{}}',
                state_body,
            )

    def test_idle_softphone_counters_do_not_fall_back_to_other_relays(self) -> None:
        ws = (
            ROOT / "custom_components" / "voip_stack" / "browser_phone_projection.py"
        ).read_text()
        body = _function_body(ws, "_runtime_counter")
        self.assertIn("return store_value", body)
        self.assertNotIn("store_value or runtime_value", body)
        self.assertNotIn("max(store_value, runtime_value)", body)

    def test_all_phone_call_state_sensors_normalize_every_terminal_state(self) -> None:
        sensor = SENSOR.read_text()
        phone_sensor = sensor.split("class PhoneEndpointCallStateSensor", 1)[1].split(
            "class VoipPhonebookSensor", 1
        )[0]

        self.assertIn("state in TERMINAL_CALL_STATES", phone_sensor)
        self.assertIn('"protocol_error"', sensor)
        self.assertNotIn("state in {", phone_sensor)

    def test_video_reorder_timeout_and_teardown_publish_final_loss(self) -> None:
        receive = VIDEO_WS.with_name("video_receive.py").read_text()
        tree = ast.parse(receive)
        workers = {node.name: node for node in ast.walk(tree) if isinstance(node, ast.AsyncFunctionDef)}
        for name in ("rtp_to_transcoder", "rtp_to_access_units"):
            timeout = next(handler for handler in ast.walk(workers[name])
                           if isinstance(handler, ast.ExceptHandler)
                           and isinstance(handler.type, ast.Name) and handler.type.id == "TimeoutError")
            self.assertTrue(any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                                and node.func.attr == "sync_reorder_counters" for node in ast.walk(timeout)))
        owner = _function_body(VIDEO_WS.read_text(), "_run_video_session")
        final_blocks = [node.finalbody for node in ast.walk(ast.parse(textwrap.dedent(owner)))
                        if isinstance(node, ast.Try)]
        def call_name(statement):
            value = statement.value if isinstance(statement, ast.Expr) else None
            return value.func.id if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) else ""
        self.assertTrue(any(
            any(call_name(statement) == "_sync_video_reorder_counters"
                for statement in block[:index])
            for block in final_blocks for index, statement in enumerate(block)
            if call_name(statement) == "store_counters"
            and any(keyword.arg == "force" and isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is True for keyword in statement.value.keywords)
        ))

    def test_nonfatal_video_rtcp_and_keepalive_failures_are_observable(self) -> None:
        rtcp = VIDEO_WS.with_name("video_rtcp_worker.py").read_text()
        keepalive = VIDEO_WS.with_name("video_rtp_keepalive.py").read_text()
        self.assertIn('self.state.counters["video_rtcp_send_errors"] += 1', rtcp)
        self.assertIn('self.record_rtcp_send_error("keyframe feedback", err)', rtcp)
        self.assertIn('self.record_rtcp_send_error("report", err)', rtcp)
        self.assertIn("failures & (failures - 1) == 0", rtcp)
        self.assertIn('counters["video_keepalive_task_errors"] += 1', keepalive)
        self.assertIn("_observe_nonfatal_video_task", VIDEO_WS.read_text())

    def test_dependent_browser_video_is_paced_without_dropping_a_gop(self) -> None:
        body = VIDEO_WS.read_text(encoding="utf-8")
        sender = VIDEO_WS.with_name("video_ws_frames.py").read_text(encoding="utf-8")
        limiter = sender.split("max_framerate = send_format.max_framerate", 1)[1]
        limiter = limiter.split("def media_current()", 1)[0]

        self.assertIn('if send_format.encoding == "JPEG":', limiter)
        self.assertIn("continue", limiter)
        self.assertIn("await asyncio.wait_for(", limiter)
        self.assertIn("closed.wait()", limiter)
        self.assertLess(
            limiter.index('if send_format.encoding == "JPEG":'),
            limiter.index("await asyncio.wait_for("),
        )
        self.assertIn("rtcp_task.add_done_callback", body)
        self.assertIn("keepalive_task.add_done_callback", body)

    def test_video_media_floods_yield_and_share_one_rtp_source_lock(self) -> None:
        owner = VIDEO_WS.read_text()
        frames = VIDEO_WS.with_name("video_ws_frames.py").read_text()
        receive = VIDEO_WS.with_name("video_receive.py").read_text()
        rtcp = VIDEO_WS.with_name("video_rtcp_worker.py").read_text()
        generation = VIDEO_WS.with_name("video_receive_generation.py").read_text()
        keepalive = VIDEO_WS.with_name("video_rtp_keepalive.py").read_text()
        self.assertIn("rtp_send_lock = asyncio.Lock()", owner)
        self.assertIn("BrowserVideoSender(rtp_source, transport, rtp_send_lock,", owner)
        self.assertIn("self.send_lock = send_lock", frames)
        self.assertGreaterEqual(keepalive.count("async with rtp_send_lock:") +
            generation.count("async with self.rtp_send_lock:") + frames.count("async with self.send_lock:"), 4)
        self.assertGreaterEqual((receive + rtcp).count(">= self.receive_burst_packets") +
            frames.count(">= _VIDEO_RTP_RECEIVE_BURST_PACKETS"), 4)
        self.assertIn("build_keepalive(", keepalive)
        self.assertIn("source = sender.source", keepalive)
        self.assertIn("sender.sequence = int(source.sequence)", keepalive)
        self.assertIn("browser video TX drops=%s", frames)
        self.assertIn("video RTP RX drops=%s", receive)
        self.assertIn("video transcode input drops=%s", receive)

    def test_video_rtcp_reports_cover_send_only_and_use_current_rtp_clock(self) -> None:
        rtcp = VIDEO_WS.with_name("video_rtcp_worker.py").read_text()
        node = next(node for node in ast.walk(ast.parse(rtcp))
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "rtcp_reports")
        reports = ast.get_source_segment(rtcp, node)
        initial_guard = reports.split("report_kwargs =", 1)[0]
        self.assertNotIn("latched_ssrc is None", initial_guard)
        self.assertIn('if self.state.counters["video_rtp_tx_packets"]:', reports)
        self.assertIn("self.hooks.build_sender_compound(", reports)
        self.assertIn("rtp_timestamp=self.outbound_clock.current(monotonic_now)", reports)
        self.assertIn("elif self.state.route.latched_ssrc is not None:", reports)
        self.assertIn("extended_sequence.observe(packet.sequence)", VIDEO_WS.with_name("video_receive.py").read_text())
        self.assertIn("extended_sequence.reset()", VIDEO_WS.with_name("video_receive_generation.py").read_text())

    def test_video_pipeline_changes_restart_the_media_owner(self) -> None:
        generation = VIDEO_WS.with_name("video_receive_generation.py").read_text()
        node = next(node for node in ast.walk(ast.parse(generation))
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "refresh")
        refresh = ast.get_source_segment(generation, node)
        self.assertIn("self.hooks.pipeline_signature(self.session)", refresh)
        self.assertIn('payload["restart_required"] = True', refresh)
        self.assertIn('payload["restart_reason"] = "video_pipeline_changed"', refresh)
        self.assertIn('self.state.counters["video_pipeline_restarts"] += 1', refresh)
        self.assertIn("return False", refresh)
        receive = VIDEO_WS.with_name("video_receive.py").read_text()
        self.assertEqual(receive.count("if not await self.refresh_media_state("), 4)
        self.assertIn("if not await self.refresh(generation)", generation)

    def test_audio_reinvite_rebuilds_codec_timing_and_capture_generation(self) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        refresh = _nested_function(audio_ws, "refresh")
        leg = (SOFTPHONE_ORIGINATE.parent / "audio_media_leg.py").read_text()
        # Codec replacement belongs to the accepted leg revision. The view
        # consumes that revision and rotates its recording generation.
        self.assertIn("previous=leg.receiver", leg)
        self.assertIn("RtpPayloadEncoder(contract.send_format", leg)
        self.assertIn("leg.observe_revision(session.update_event.set)", audio_ws)
        self.assertNotIn("tx_frame_delay", refresh)
        self.assertNotIn("tx_silence_pcm", refresh)
        self.assertIn(
            "_schedule_debug_capture_write(hass, capture, counters)", refresh
        )
        self.assertIn("capture = _DebugAudioCapture(", refresh)

        outbound = _function_body(
            self.softphone_originate, "_async_prepare_browser_sip_call"
        )
        self.assertIn("initial_browser_signaling(hass, client, endpoint_id, source_device_id)", outbound)
        updates = (SOFTPHONE_ORIGINATE.parent / "browser_dialog_updates.py").read_text()
        self.assertIn("commit_audio_session_update(", updates)
        self.assertNotIn("audio_contract_changed", updates)

        inbound = MEDIA_RENEGOTIATION.read_text()
        self.assertIn("commit_audio_session_update(", inbound)
        self.assertNotIn("audio_contract_changed", inbound)
        self.assertIn("leg.encoder.fmt.frame_ms / 1000", audio_ws)

    def test_conference_audio_websocket_tracks_call_lifetime(self) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        conference_audio = _nested_function(audio_ws, "_run_frame_audio_session")
        listeners = [node for node in ast.walk(ast.parse(conference_audio))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id == "_listen_for_call_end"]
        self.assertEqual(len(listeners), 1)
        self.assertEqual([ast.unparse(arg) for arg in listeners[0].args],
            ["hass", "session.call_id", "endpoint_id"])
        self.assertEqual({item.arg: ast.unparse(item.value) for item in listeners[0].keywords},
            {"token": "session.call_token"})
        self.assertIn("call_ended.wait()", conference_audio)
        self.assertIn("remove_call_listener()", conference_audio)

    def test_sip_offer_profile_delegates_capability_selection_to_the_media_engine(self) -> None:
        body = _function_body(ENDPOINT_ROUTING.read_text(), "sip_target_rtp_audio_profile")
        calls = [ast.unparse(node.func) for node in ast.walk(ast.parse(textwrap.dedent(body))) if isinstance(node, ast.Call)]
        self.assertEqual(calls.count("negotiator.sip_offer_plan"), 1)
        self.assertNotIn("AudioFormat", calls)
        self.assertNotIn("device_formats", calls)
        self.assertIn("_binding_audio_evidence", calls)

    def test_services_register_async_handlers_not_coroutine_returning_lambdas(
        self,
    ) -> None:
        services = SERVICES.read_text()
        self.assertIn("async def _handle(call: ServiceCall) -> object:", services)
        self.assertNotIn("lambda call:", services)
        self.assertNotIn("call_handler(", services)

    def test_stale_call_id_cannot_replace_active_softphone_session(self) -> None:
        ws = (
            ROOT / "custom_components" / "voip_stack" / "browser_phone_runtime.py"
        ).read_text()
        sink = _function_body(ws, "_set_ha_softphone_call_state")
        projection = _function_body(
            CALL_PROJECTION.read_text(),
            "publish_call_projection",
        )
        self.assertNotIn("release_endpoint_claim", sink)
        self.assertNotIn("claim_call", sink)
        self.assertIn("event.token.generation", projection)
        self.assertIn("runtime.get_session(event.token.call_id)", projection)
        self.assertIn("if not live_projection and not terminal_projection:", projection)

    def test_softphone_rtp_latches_source_port_and_ssrc(self) -> None:
        from collections import defaultdict
        from types import SimpleNamespace
        from .voip_phase1_support import _load_intercom_module, rtp, sdp

        frames = _load_intercom_module("audio_ws_frames")
        audio = _load_intercom_module("rtp_audio_receiver")
        payload = _load_intercom_module("rtp_payload")
        fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
        decoder, encoder = audio.RtpAudioReceiver(fmt), payload.RtpPayloadEncoder(fmt)
        receiver = frames.BrowserAudioReceiver("192.0.2.10", 40000)
        session = SimpleNamespace(call_id="source-latching", recv_format=fmt,
            remote_rtp_host="192.0.2.10", signaling_host="192.0.2.10",
            local_audio_direction="sendrecv", on_dtmf=None)
        counters = defaultdict(int)
        lock = SimpleNamespace(locked=lambda: False)

        def receive(sequence, ssrc, port, host="192.0.2.10"):
            raw = rtp.build_packet(rtp.RtpPacket(96, sequence, sequence * 320, ssrc, bytes(640)))
            return receiver.decode(raw, (host, port), session, decoder=decoder,
                encoder=encoder, dtmf_decoder=None, dtmf_send_lock=lock, counters=counters)

        try:
            self.assertIsNone(receive(1, 7, 45000, "192.0.2.99"))
            self.assertEqual(counters["drop_addr"], 1)
            self.assertIsNotNone(receive(1, 7, 45000))
            self.assertEqual((receiver.source, receiver.ssrc), (("192.0.2.10", 45000), 7))
            self.assertIsNone(receive(1, 7, 45002))
            self.assertEqual(receiver.remote_port, 45000)
            self.assertIsNotNone(receive(2, 7, 45002))
            self.assertEqual(receiver.remote_port, 45002)
            self.assertIsNone(receive(3, 9, 45006))
            self.assertEqual(receiver.ssrc, 7)
            self.assertIsNotNone(receive(4, 9, 45006))
            self.assertEqual((receiver.remote_port, receiver.ssrc), (45006, 9))
        finally:
            decoder.close()
            encoder.close()

    def test_video_reader_attaches_to_the_owned_rtp_and_rtcp_pair(self) -> None:
        io = VIDEO_WS.with_name("video_ws_io.py").read_text()
        close = _function_body(io, "detach_video_consumer")
        receiver = _function_body(io, "async_open_video_receiver")
        self.assertIn("attachment.detach()", close)
        self.assertNotIn(".close()", close)
        self.assertIn("protocol.datagram_received, rtcp_protocol.datagram_received", receiver)
        self.assertLess(receiver.index("await stream.start()"), receiver.index("prepared.commit()"))
        self.assertNotIn("create_datagram_endpoint", receiver)
        owner = _function_body(VIDEO_WS.read_text(), "_run_video_session")
        self.assertIn("await async_open_video_receiver(session, protocol, rtcp_protocol)", owner)

    def test_video_rtcp_accepts_separately_advertised_host(self) -> None:
        rtcp = VIDEO_WS.with_name("video_rtcp_worker.py").read_text()
        node = next(node for node in ast.walk(ast.parse(rtcp))
                    if isinstance(node, ast.AsyncFunctionDef) and node.name == "rtcp_to_browser_feedback")
        body = ast.get_source_segment(rtcp, node)
        allowed = body.split("allowed_hosts = {", 1)[1].split("}", 1)[0]
        self.assertIn("self.session.remote_rtcp_host", allowed)
        self.assertIn("self.state.route.remote_rtcp_host", allowed)
        receive = VIDEO_WS.with_name("video_receive.py").read_text()
        self.assertIn("latched_rtcp_source is None and not self.state.route.remote_rtcp_host_explicit", receive)

    def test_final_audio_counters_preserve_terminal_sip_event(self) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        body = _nested_function(audio_ws, "publish_counters")
        self.assertIn('store.get("last_terminal_call_id")', body)
        guarded = next(node for node in ast.walk(ast.parse(textwrap.dedent(body)))
            if isinstance(node, ast.If) and ast.unparse(node.test) == "store.get('call_id')")
        self.assertIn("store['last_media_event'] = 'rtp_media'", ast.unparse(guarded))
        self.assertNotIn("store['last_sip_event'] =", ast.unparse(ast.parse(textwrap.dedent(body))))

    def test_audio_negotiation_failure_detaches_without_closing_the_call_leg(self) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        body = _function_body(audio_ws, "_run_audio_session")
        tree = ast.parse(textwrap.dedent(body))
        self.assertTrue(any(isinstance(node, ast.Try) and node.finalbody
            and any(isinstance(call, ast.Call) and ast.unparse(call.func) == "ws.send_json"
                for statement in node.body for call in ast.walk(statement))
            for node in ast.walk(tree)), "The initial negotiation must be inside the media cleanup boundary")
        cleanup = body.split("    finally:\n        closed.set()", 1)[1]
        self.assertIn("attachment.detach()", cleanup)
        self.assertIn("active_sessions.pop(active_key, None)", cleanup)
        self.assertIn("remove_revision()", cleanup)
        self.assertNotIn("transport.close()", body)

    def test_audio_media_telemetry_never_reemits_sip_lifecycle_events(self) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        counters = _nested_function(audio_ws, "publish_counters")
        conference_start = audio_ws.index("async def _run_frame_audio_session(")
        conference = audio_ws[conference_start:]

        self.assertNotIn("_fire_call_event", counters)
        self.assertIn(
            "_publish_ha_softphone_state(hass, endpoint_id=endpoint_id)", counters
        )
        self.assertNotIn("_fire_call_event", conference)
        self.assertIn(
            "_publish_ha_softphone_state(hass, endpoint_id=endpoint_id)", conference
        )

    def test_final_video_snapshot_includes_pending_rtcp_queue_drops(self) -> None:
        source = VIDEO_WS.with_name("video_receive_diagnostics.py").read_text()
        node = next(node for node in ast.walk(ast.parse(source))
                    if isinstance(node, ast.FunctionDef) and node.name == "store_counters")
        body = ast.get_source_segment(source, node)
        self.assertLess(body.index("self.hooks.sync_protocol_drops("),
                        body.index("store.update(self.state.counters)"))
        sync = _function_body(VIDEO_WS.read_text(), "_sync_video_protocol_drop_counters")
        self.assertIn("rtcp_protocol.take_drop_counts()", sync)
        self.assertIn('counters["video_rtcp_drop_queue"] += queue_drops', sync)
        # Both paths must publish; global debug is an optional projection only.
        method = ast.parse(body).body[0]
        publish = next(node for node in ast.walk(method)
                       if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
                       and isinstance(node.value.func, ast.Attribute) and node.value.func.attr == "publish")
        self.assertIn(publish, method.body)

    def test_softphone_tx_dejitters_browser_delivery_on_a_bounded_playout_clock(
        self,
    ) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        frames = (ROOT / "custom_components" / "voip_stack" / "audio_ws_frames.py").read_text()
        self.assertIn("async def browser_to_rtp()", audio_ws)
        self.assertIn("async def playout_loop()", audio_ws)
        self.assertIn("_BROWSER_PLAYOUT_TARGET_MS = 60", frames)
        self.assertIn("_BROWSER_PLAYOUT_MAX_MS = 200", frames)
        self.assertIn("_conceal_pcm_frame(", frames)
        self.assertIn('counters["tx_playout_late_discard"]', frames)
        self.assertIn("leg.queue_pcm(pcm, fmt)", audio_ws)
        self.assertIn("leg.send_queued_pcm()", audio_ws)
        self.assertNotIn("transport.sendto(", _function_body(audio_ws, "_run_audio_session"))
        self.assertNotIn("async def ws_to_rtp()", audio_ws)
        self.assertNotIn("tx_queue: asyncio.Queue[bytes]", audio_ws)

    def test_softphone_tx_uses_negotiated_rtp_timestamp_clock(self) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        body = _function_body(audio_ws, "_run_audio_session")
        leg = (SOFTPHONE_ORIGINATE.parent / "audio_media_leg.py").read_text()
        self.assertIn("self.encoder.fmt.rtp_timestamp_step", leg)
        self.assertIn("leg.send_queued_pcm()", body)
        self.assertNotIn(
            "session.send_format.audio_format.nominal_frame_samples",
            body,
        )

    def test_softphone_start_is_serialized_and_ring_group_claims_state_before_io(
        self,
    ) -> None:
        prepare = _function_body(
            self.outbound_lifecycle,
            "async_prepare_ha_outbound_call",
        )
        self.assertIn("artifacts.softphone_start_locks.setdefault(", prepare)
        self.assertIn("endpoint_id, asyncio.Lock()", prepare)
        self.assertIn("async with start_lock:", prepare)

        group_calls = ENDPOINT_GROUP_CALLS.read_text()
        group_start = next(node for node in ast.walk(ast.parse(group_calls))
                           if isinstance(node, ast.AsyncFunctionDef) and node.name == "start_ring_group_from_ha")
        ring_start = ast.get_source_segment(group_calls, group_start)
        upsert = ring_start.index("session = registry.upsert(")
        participant = ring_start.index("registry.observe_leg(")
        snapshot = ring_start.index("await self.member_roster()")
        self.assertIn("peers = await self.build_peer_snapshot(self.hass)", group_calls)
        self.assertLess(upsert, participant)
        self.assertLess(participant, snapshot)
        self.assertIn("state=CallState.REMOTE_RINGING.value", ring_start)
        self.assertIn("session.browser_participant(endpoint_id)", ring_start)
        self.assertIn("if origin_leg is None:", ring_start)
        self.assertNotIn("registry.add_leg(", ring_start)
        self.assertNotIn("CallProjectionEvent.phone(", ring_start)
        self.assertIn("TerminalReason.TRANSPORT_UNREACHABLE,", ring_start)
        self.assertIn("EndpointTerminationHandler(self.hass).terminate_reason(", ring_start)

        orchestrator = RING_GROUP_ORCHESTRATOR.read_text()
        self.assertNotIn('"local_group_selected"', orchestrator)
        self.assertNotIn("browser-origin:", orchestrator)
        self.assertNotIn("registry.remove_leg(", orchestrator)
        self.assertIn("callee_leg=winner_participant", orchestrator)
        self.assertIn("commit_owner=release_claims", orchestrator)
        self.assertIn("answered_owner_id=winner_media_client_id", orchestrator)

    def test_initial_outbound_state_precedes_final_response_watcher(self) -> None:
        """The behavioral 180/200 ordering case also runs through real HA."""
        outbound = _function_body(self.softphone_originate, "_async_run_browser_sip_call")
        start = outbound.index("await async_start_outbound_dial(")
        watcher = outbound.index("await _track_outbound_sip_client(")
        self.assertLess(start, watcher)
        self.assertNotIn("observe_outbound_call_result(", outbound)
        tracker = _function_body(self.outbound_lifecycle, "async_track_outbound_sip_client")
        observation = tracker.index('if result == "ringing":')
        detached = tracker.index("hass.async_create_task(_watch_sip_lifecycle(")
        self.assertLess(observation, detached)
        self.assertIn("observe_outbound_call_result(", tracker[observation:detached])
        self.assertLess(tracker.index("if answer_committed and not await _complete_attempt():"), detached)
        self.assertNotIn("publish_phone_projection(", outbound)

    def test_outbound_state_carries_resolved_target_device_identity(self) -> None:
        """Resolve identity once; the committed owner supplies every view."""
        preparation = _function_body(self.softphone_originate, "_async_prepare_browser_sip_call")
        self.assertIn('getattr(target_endpoint, "device_id", "")', preparation)
        self.assertIn('entry_metadata.get("device_id")', preparation)
        self.assertIn("target_device_id=target_device_id", preparation)
        tracker = _function_body(self.outbound_lifecycle, "async_track_outbound_sip_client")
        self.assertIn("target_device_id=target_device_id", tracker)
        renderer = (SOFTPHONE_ORIGINATE.parent / "call_presentation.py").read_text()
        self.assertIn('"target_device_id"', renderer)
        for body in (preparation, tracker):
            self.assertNotIn("publish_phone_projection(", body)

    def test_final_200_commits_registry_before_publishing_in_call(self) -> None:
        tracker = _function_body(self.outbound_lifecycle, "async_track_outbound_sip_client")
        completion = _nested_function(self.outbound_lifecycle, "_complete_attempt")
        watcher = _nested_function(self.outbound_lifecycle, "_watch_sip_lifecycle")
        accepted = completion.split(
            "if public_final == CallState.IN_CALL.value and client.dialog is not None:", 1
        )[1].split("elif public_final", 1)[0]
        self.assertIn("current_session = current_dialog_owner()", watcher)
        self.assertIn("if current_session is None:", watcher)
        self.assertIn("registry.client_leg_for(client) is not client_leg", tracker)
        self.assertIn("client_leg.phase in {LegPhase.CLOSING, LegPhase.CLOSED}", tracker)
        self.assertIn("observe_outbound_call_result(", accepted)
        self.assertLess(accepted.index("await prepared_media.commit()"),
                        accepted.index("observe_outbound_call_result("))
        self.assertLess(accepted.index("if current_dialog_owner() is not current_session:"),
                        accepted.index("observe_outbound_call_result("))
        self.assertIn("registry.observe_leg(current_session.call_id, client_leg.leg_id,", accepted)
        self.assertIn("role=client_leg.role", accepted)
        self.assertNotIn("registry.add_leg(", accepted)
        self.assertIn("state=CallState.IN_CALL.value", accepted)
        self.assertNotIn("publish_phone_projection(", accepted)
        self.assertNotIn("CallProjectionEvent.phone(", accepted)

    def test_outbound_call_claims_source_and_physical_destination_atomically(
        self,
    ) -> None:
        outbound = _function_body(
            self.softphone_originate, "_async_prepare_browser_sip_call"
        )
        claims = outbound.rsplit("registry = _call_registry(hass)", 1)[1].split(
            "_bind_service_call_controller", 1
        )[0]
        self.assertIn("registry.claim_endpoint(", claims)
        self.assertIn('role="source"', claims)
        self.assertIn('role="destination"', claims)
        self.assertIn("except EndpointBusyError as err:", claims)
        self.assertIn("EndpointTerminationHandler(hass).terminate_reason(", claims)

        dispatch = _function_body(
            self.softphone_originate, "_async_dispatch_browser_call_route"
        )
        destination_policy = dispatch.split(
            "target_endpoint = _logical_endpoint_for_route", 1
        )[1].split("local_ip =", 1)[0]
        self.assertIn("target_endpoint.dnd", destination_policy)
        self.assertIn("target_endpoint.active_call_id", destination_policy)
        self.assertIn("EndpointAvailability.AVAILABLE", destination_policy)

    def test_outbound_failure_and_invite_exception_release_call_ownership(self) -> None:
        tracker = _function_body(
            self.outbound_lifecycle,
            "async_track_outbound_sip_client",
        )
        immediate_failure = tracker.split(
            'if result not in {"ringing", "in_call"}:', 1
        )[1].split("registry.sip_clients[client.dialog_ids.call_id]", 1)[0]
        self.assertIn("await terminator.terminate(", immediate_failure)
        self.assertNotIn("await client.close()", immediate_failure)

        outbound = _function_body(
            self.softphone_originate, "_async_run_browser_sip_call"
        )
        invite_error = outbound.split(
            "except Exception as err:  # noqa: BLE001 - isolate one outbound SIP leg.",
            1,
        )[1].split("if registry.sip_client_for", 1)[0]
        self.assertNotIn("registry.detach_client", invite_error)
        self.assertNotIn("publish_phone_projection(", invite_error)
        self.assertIn("EndpointTerminationHandler(hass).terminate_reason(", invite_error)

    def test_esp_state_mirrors_physical_busy_ownership_into_logical_endpoint(
        self,
    ) -> None:
        bridge = _function_body(
            self.esphome_state_bridge,
            "async_emit_state_event",
        )
        self.assertIn("endpoint_registry.sync_transport_call(", bridge)
        self.assertIn('fallback_call_id=f"physical:{endpoint.endpoint_id}"', bridge)
        self.assertIn("canonical_state in HA_SOFTPHONE_ACTIVE_STATES", bridge)
        self.assertIn('payload["call_id"] = transport_call_id', bridge)

    def test_video_hold_resume_keeps_per_call_camera_authorization(self) -> None:
        answer = _function_body(self.softphone_answer, "async_answer_browser_call")
        self.assertIn("camera_send=camera_send_enabled", answer)
        factory = (SOFTPHONE_ORIGINATE.parent / "browser_answer_media.py").read_text()
        self.assertIn('"camera_send_authorized": bool(camera_send)', factory)
        authorization = factory.split('"camera_send_authorized":', 1)[1].split(",", 1)[0]
        self.assertNotIn("invite.video_format", authorization)

        media_update = MEDIA_RENEGOTIATION.read_text()
        self.assertIn(
            'allow_video_send = bool(media.get("camera_send_authorized", False))',
            media_update,
        )
        self.assertNotIn("previous_video_direction", media_update)
        self.assertIn("media_endpoint_id = str(", media_update)
        self.assertIn("record_browser_media_observation(registry, session, media_endpoint_id", media_update)
        self.assertIn("on_committed=_published_softphone_update", media_update)
        self.assertNotIn("_ha_softphone_store(", media_update)
        self.assertNotIn("_fire_call_event(", media_update)

    def test_browser_video_send_is_independent_from_receive_transcoding(self) -> None:
        video_ws = VIDEO_WS.read_text()
        can_send = video_ws[
            video_ws.index("    def can_send(self) -> bool:") : video_ws.index(
                "    @property\n    def can_receive",
                video_ws.index("    def can_send(self) -> bool:"),
            )
        ]
        self.assertIn("self.camera_send_enabled", can_send)
        self.assertIn("self.send_video_format", can_send)
        self.assertNotIn("requires_receive_transcoding", can_send)
        self.assertNotIn("requires_transcoding", video_ws)

    def test_direct_calls_publish_remote_connected_identity(self) -> None:
        """Identity formatting belongs to the single presentation adapter."""
        renderer = (SOFTPHONE_ORIGINATE.parent / "call_presentation.py").read_text()
        self.assertIn("counterpart_display(", renderer)
        self.assertIn('"connected_party"', renderer)
        self.assertIn('"connected_display_name"', renderer)
        for source in (self.softphone_answer, self.outbound_lifecycle):
            self.assertNotIn("publish_phone_projection(", source)

    def test_inbound_answer_preserves_logical_phone_as_callee(self) -> None:
        answer = _function_body(self.softphone_answer, "async_answer_browser_call")
        self.assertIn(
            "session = registry.sessions.get(registry.resolve_session_id(call_id))",
            answer,
        )
        self.assertIn("resolved_callee = str(", answer)
        self.assertIn("callee=resolved_callee", answer)
        self.assertNotIn("dialed_target=invite.target", answer)
        self.assertIn("registry.take_pending_invite(call_id)", answer)
        # The original dialed target survives the answer; it is not rewritten
        # from a redirected or replaced wire participant.

    def test_call_membership_cannot_be_granted_by_historical_metadata(self) -> None:
        body = _function_body(self.call_scope, "call_endpoint_ids")
        tree = ast.parse(textwrap.dedent(body))
        self.assertFalse(any(isinstance(node, ast.Attribute) and node.attr == "metadata"
            for node in ast.walk(tree)), "Membership must come from the current participant claims")

    def test_phone_services_accept_only_the_device_selector(self) -> None:
        services = SERVICES.read_text()
        self.assertIn('phone_selector_fields = {vol.Optional("device_id"):', services)
        from tests.support.service_schemas import load_service_schemas, schema_fields

        schemas = load_service_schemas()
        for service in (
            "answer", "decline", "hangup", "call", "forward", "transfer",
            "set_dnd", "set_auto_answer", "set_send_video", "set_ha_softphone_settings",
        ):
            fields = schema_fields(schemas[service])
            self.assertIn("device_id", fields)
            self.assertNotIn("endpoint_id", fields)
            self.assertNotIn("entity_id", fields)

    def test_websocket_state_subscriptions_keep_internal_endpoint_scoping(self) -> None:
        websocket = (
            ROOT / "custom_components" / "voip_stack" / "browser_phone_data.py"
        ).read_text()
        selector = _function_body(websocket, "_endpoint_id_from_selector")
        self.assertIn("for entity in _values(entity_id)", selector)
        self.assertIn("endpoint = _by_current_entity_id(entity)", selector)
        self.assertIn("registry.by_entity_id(entity_id)", selector)
        self.assertIn("er.async_get(hass).async_get(entity_id)", selector)
        self.assertIn("registry.by_device_id(device)", selector)
        self.assertIn("len(selected_ids) > 1", selector)
        self.assertIn("selected_ids != {resolved_id}", selector)

        service_descriptions = (
            ROOT / "custom_components" / "voip_stack" / "services.yaml"
        ).read_text()
        service_names = (
            "answer",
            "decline",
            "hangup",
            "call",
            "forward",
            "transfer",
            "set_dnd",
            "set_auto_answer",
            "set_send_video",
            "set_ha_softphone_settings",
        )
        import yaml
        descriptions = yaml.safe_load(service_descriptions)
        for service_name in service_names:
            fields = dict(descriptions[service_name]["fields"])
            for field in tuple(fields.values()):
                fields.update(field.get("fields", {}))
            self.assertIn("device_id", fields)
            self.assertNotIn("endpoint_id", fields)
            self.assertNotIn("entity_id", fields)

    def test_dnd_targets_browser_and_registered_sip_phone_devices(self) -> None:
        configured_start = self.service_endpoints.index(
            "def service_configured_endpoint("
        )
        configured = self.service_endpoints[
            configured_start : self.service_endpoints.index(
                "def browser_endpoint_name(", configured_start
            )
        ]
        self.assertIn("EndpointKind.BROWSER", configured)
        self.assertIn("EndpointKind.SIP_ACCOUNT", configured)
        self.assertIn('device_id = str(call.data.get("device_id")', configured)
        self.assertIn("resolve_service_phone(registry, device_id, hass=hass)", configured)
        self.assertNotIn('call.data.get("endpoint_id")', configured)
        self.assertNotIn('call.data.get("entity_id")', configured)

        dnd = _function_body(self.source, "_handle_set_dnd_service")
        settings = _function_body(
            self.source, "_handle_set_ha_softphone_settings_service"
        )
        self.assertIn("_service_configured_endpoint(hass, call)", dnd)
        self.assertIn("_service_browser_endpoint(hass, call, strict=True)", settings)

    def test_browser_preference_services_use_the_canonical_phone_writer(self) -> None:
        preference = _function_body(self.source, "_handle_browser_preference_service")
        self.assertIn("_service_browser_endpoint(hass, call, strict=True)", preference)
        self.assertIn("await async_set_ha_softphone_settings(", preference)
        self.assertIn("**{preference: enabled}", preference)

        # Partial persistence and stale projections are exercised through the
        # real entities in test_account_settings_transactions_ha.py.

    def test_video_bridge_projects_destination_h264_level_to_source_leg(self) -> None:
        routing_sources = (
            INVITE_ROUTER.read_text()
            + RING_GROUP_ORCHESTRATOR.read_text()
            + (
                ROOT
                / "custom_components"
                / "voip_stack"
                / "outbound_bridge_commit.py"
            ).read_text()
        )
        sip_bridge = SIP_BRIDGE.read_text()
        self.assertIn("source_video = (", sip_bridge)
        self.assertIn("video_answer_contract(", sip_bridge)
        self.assertIn(
            "getattr(relay, source_side).video_format = source_directional.send",
            sip_bridge,
        )
        self.assertIn(
            "getattr(relay, source_side).local_video_format = source_directional.recv",
            sip_bridge,
        )
        self.assertIn("video_format=source_video", sip_bridge)
        self.assertIn(
            "video_answer = configure_answered_invite_video_relay(",
            routing_sources,
        )

    def test_outbound_softphone_accepts_live_peer_media_updates(self) -> None:
        outbound = _function_body(
            self.softphone_originate, "_async_prepare_browser_sip_call"
        )
        self.assertIn("initial_browser_signaling(hass, client, endpoint_id, source_device_id)", outbound)
        outbound = (SOFTPHONE_ORIGINATE.parent / "browser_dialog_updates.py").read_text()
        self.assertIn("async def _prepare_softphone_media_update", outbound)
        self.assertIn("return MediaStrategy(prepare=_prepare_softphone_media_update", outbound)
        self.assertNotIn("client.on_media_update =", outbound)
        dispatch = (SOFTPHONE_ORIGINATE.parent / "media_signaling.py").read_text()
        self.assertIn("client.on_media_update = binding", dispatch)
        self.assertIn('if method == "LOCAL_OFFER":', dispatch)
        self.assertIn("prepare_accepted_leg_update(", dispatch)
        self.assertIn("commit_audio_session_update(", outbound)
        self.assertIn("await prepare_video_session_update(", outbound)
        self.assertIn("video_update.commit()", outbound)
        self.assertIn("record_browser_media_observation(registry, session, endpoint_id", outbound)
        self.assertIn("media_strategy_is_current(client, _prepare_softphone_media_update)", outbound)
        self.assertNotIn("_ha_softphone_store(", outbound)
        self.assertNotIn("_fire_call_event(", outbound)

    def test_ha_originated_ring_group_exposes_browser_audio_through_existing_relay(
        self,
    ) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        bridge_commit = (
            ROOT
            / "custom_components"
            / "voip_stack"
            / "outbound_bridge_commit.py"
        ).read_text()
        self.assertIn("DirectBrowserConnection(hass, audio", bridge_commit)
        self.assertIn('"audio_leg": relay.audio_leg', bridge_commit)
        self.assertIn('media = item.get("audio_leg")', audio_ws)
        self.assertIn("local_rtp_port=media.local_port, audio_leg=media", audio_ws)
        self.assertNotIn('"rtp_loopback": True', bridge_commit)
        self.assertNotIn("build_local_client_relay(", bridge_commit)

    def test_rtp_sender_identity_survives_browser_media_handoff(self) -> None:
        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        video_ws = (
            ROOT / "custom_components" / "voip_stack" / "video_ws_view.py"
        ).read_text()
        sip_client = (
            ROOT / "custom_components" / "voip_stack" / "sip_client.py"
        ).read_text()

        self.assertIn("self.audio_rtp_source = None", sip_client)
        self.assertIn("self.video_rtp_source = None", sip_client)
        self.assertIn("rtp_source=media.sender", audio_ws)
        self.assertNotIn("AudioRtpSenderState.create(", _function_body(audio_ws, "_run_audio_session"))
        self.assertNotIn("rtp_source.sequence =", audio_ws)
        self.assertNotIn("rtp_source.timestamp =", audio_ws)
        self.assertIn("client.video_rtp_source = rtp_source", video_ws)
        self.assertIn("rtp_source=rtp_source", video_ws)
        self.assertIn('session.rtp_source = stream.state["video_sender"]', video_ws)

    def test_conference_checks_softphone_busy_and_websocket_does_not_own_call(
        self,
    ) -> None:
        call_service = _function_body(
            self.softphone_originate, "_async_dispatch_browser_call_route"
        )
        conference_branch = call_service.split('if group_type == "conference":', 1)[
            1
        ].split(
            "route_uri = route.sip_uri",
            1,
        )[0]
        self.assertIn(
            "await _async_prepare_ha_outbound_call(hass, endpoint_id)",
            conference_branch,
        )

        audio_ws = (
            ROOT / "custom_components" / "voip_stack" / "audio_ws_view.py"
        ).read_text()
        conference_audio = _function_body(audio_ws, "_run_frame_audio_session")
        self.assertNotIn("leave_ha_softphone", conference_audio)
        self.assertNotIn("registry.softphone_media.pop", conference_audio)
        self.assertNotIn("registry.terminate_call", conference_audio)
        self.assertIn("lease.release()", conference_audio)
        self.assertIn("document_owner.handoff_requested.wait()", conference_audio)


if __name__ == "__main__":
    unittest.main()
