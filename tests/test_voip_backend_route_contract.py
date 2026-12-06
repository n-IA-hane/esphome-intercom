#!/usr/bin/env python3
"""Behavioral contracts for SIP routing and its Home Assistant presentation."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
import unittest

import pytest
import yaml

from custom_components.voip_stack.pbx.call.phases import LegKind
from tests.support.module_loader import load_voip_stack_module as _load_occurrence_view
from tests.support.service_schemas import load_service_schemas, schema_fields


COMPONENT = Path(__file__).resolve().parents[1] / "custom_components" / "voip_stack"
STRINGS_JSON = COMPONENT / "strings.json"
call_occurrence = _load_occurrence_view("ha.presentation.call_occurrence")
pytestmark = pytest.mark.architecture


def _projection_case(*, state="ringing", caller="Door", callee="Desk", **metadata):
    """Use the production session/participant graph for pure renderer contracts."""
    from tests.voip_phase1_support import _load_intercom_module

    presentation = _load_intercom_module("ha.presentation.call_presentation")
    registry = _load_intercom_module('pbx.runtime.registry').CallRegistry(allow_dark_sessions=True)
    endpoints = _load_intercom_module("pbx.account.endpoint_registry").EndpointRegistry()
    phone_type = _load_intercom_module("pbx.account.phone_endpoint").PhoneEndpoint
    endpoints.register(phone_type(endpoint_id="receiver", name="Desk", kind="browser",
        availability="available", capabilities={"audio", "video"}))
    registry.bind_endpoint_registry(endpoints)
    session = registry.upsert("route-contract", state=state, owner="router",
        caller=caller, callee=callee, **metadata)
    registry.claim_endpoint(session.call_id, "receiver", role="destination")
    registry.observe_leg(session.call_id, "browser:receiver", kind=LegKind.BROWSER, role="ha_softphone", projects_account=True,
        endpoint_id="receiver", state=state)
    services = _load_intercom_module("ha.runtime.services").RuntimeServices()
    runtime = SimpleNamespace(sip=registry, endpoints=endpoints, directory=None, services=services)
    return presentation, runtime, session


def _pending_video_offer(session):
    from tests.voip_phase1_support import _load_intercom_module

    sdp = _load_intercom_module("core.sdp")
    sip = _load_intercom_module("core.sip")
    invite_type = _load_intercom_module("drivers.sip.sip_listener").SipInvite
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


def _plan_step(action, *, group_type=""):
    module = _load_occurrence_view("pbx.plan.plan")
    router = _load_occurrence_view("pbx.plan.router")
    roster = _load_occurrence_view("pbx.plan.roster")
    entry = roster.RosterEntry("destination", name="Destination", metadata={"group_type": group_type})
    return module.PlanStep.from_decision(router.RouteDecision(router.RouteAction(action),
        target=entry.id, entry=entry))


class VoipBackendRouteContractTest(unittest.TestCase):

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

    def test_logical_endpoint_busy_is_enforced_for_browser_and_sip_routes(self):
        model = _load_occurrence_view("pbx.account.phone_endpoint")
        admission = _load_occurrence_view("drivers.sip.admission")
        for kind in ("browser", "sip_account", "esphome"):
            with self.subTest(kind=kind):
                endpoint = model.PhoneEndpoint("receiver", "Desk", kind,
                    availability="available", active_call_id="existing-call")
                rejected = admission.phone_refusal_response(endpoint, "new-call")
                self.assertEqual((rejected.status, rejected.decline_reason), (486, "busy"))
                self.assertIsNone(admission.phone_refusal_response(endpoint, "existing-call"))

    def test_ha_softphone_dnd_declines_with_dnd_reason(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        model = _load_intercom_module("pbx.account.phone_endpoint")
        admission = _load_intercom_module("drivers.sip.admission")
        endpoint = model.PhoneEndpoint("receiver", "Desk", "browser", dnd=True)
        rejection = admission.phone_refusal_response(endpoint, "offered-call")
        self.assertEqual((rejection.status, rejection.reason), (486, "Busy Here"))
        self.assertEqual(rejection.decline_reason, "dnd")
        self.assertNotEqual(rejection.decline_reason, "busy")

    def test_route_requested_exposes_fallback_and_deadline(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        domain = _load_intercom_module('pbx.call.activity')
        presentation = _load_intercom_module("ha.presentation.call_presentation")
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
            "Incoming call destination",
        )
        self.assertNotIn("trunk_inbound_mode", strings["selector"])
        self.assertNotIn("trunk_dtmf_timeout_ms", step["data"])
        self.assertIn("automation", step["sections"]["incoming"]["data_description"]["automation_routing_enabled"].lower())

    def test_group_routes_are_classified_by_the_common_plan(self):
        self.assertEqual(_plan_step("group", group_type="ring").kind.value, "dial")
        conference = _plan_step("group", group_type="conference")
        self.assertEqual((conference.kind.value, conference.application), ("application", "conference"))

    def test_config_flow_has_no_softphone_group_or_ring_fallback_policy(self) -> None:
        strings = json.loads(STRINGS_JSON.read_text())["config"]["step"]
        retired = {"ring_group_fallback", "ha_ring_group", "ha_conference_group", "ha_conference_ring"}
        for step in strings.values():
            self.assertTrue(retired.isdisjoint(step.get("data", {})))

    def test_sip_endpoint_account_list_service_is_registered_and_documented(
        self,
    ) -> None:
        description = yaml.safe_load((COMPONENT / "services.yaml").read_text())["list_accounts"]
        self.assertEqual(description["name"], "List SIP Endpoint Accounts")
        self.assertIn("list_accounts", json.loads((COMPONENT / "icons.json").read_text())["services"])

    def test_add_contact_accepts_group_membership_metadata(self) -> None:
        fields = {'conference_ring', 'conference_group', 'ring_group'}
        self.assertTrue(fields <= schema_fields(load_service_schemas()["add_contact"]))
        description = yaml.safe_load((COMPONENT / "services.yaml").read_text())
        described = description["add_contact"]["fields"]
        metadata = {key for name, value in described.items()
                    for key in (value["fields"] if "fields" in value else [name])}
        self.assertTrue(fields <= metadata)

    def test_registered_sip_endpoint_accounts_accept_group_membership_metadata(
        self,
    ) -> None:
        fields = {'conference_ring', 'extension', 'conference_group', 'ring_group'}
        self.assertTrue(fields <= schema_fields(load_service_schemas()["create_account"]))
        description = yaml.safe_load((COMPONENT / "services.yaml").read_text())
        described = description["create_account"]["fields"]
        metadata = {key for name, value in described.items()
                    for key in (value["fields"] if "fields" in value else [name])}
        self.assertTrue(fields <= metadata)

    def test_ring_group_ha_winner_publishes_connected_party_to_esp_mirrors(
        self,
    ) -> None:
        presentation, runtime, session = _projection_case(state="in_call", callee="RG Casa",
            route_kind="ring", dialed_target="RG Casa", dest_endpoint_id="receiver")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(details["peer_name"], "Desk")
        self.assertEqual(details["dialed_target"], "RG Casa")
        self.assertEqual(details["connected_party"], "Desk")
        self.assertEqual(details["answered_by"], "Desk")

    def test_ring_group_external_winner_publishes_connected_party(self) -> None:
        presentation, runtime, session = _projection_case(state="in_call", callee="RG Casa",
            route_kind="ring", dialed_target="RG Casa", connected_party="Remote display name",
            connected_display_name="Remote display name")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(details["dialed_target"], "RG Casa")
        self.assertEqual(details["connected_party"], "Remote display name")
        self.assertEqual(details["answered_by"], "Remote display name")
        self.assertEqual(details["peer_name"], "Remote display name")

    def test_softphone_state_has_a_dedicated_derived_stream(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        activity = _load_intercom_module('pbx.call.activity')
        cause = _load_intercom_module("pbx.call.causes").TerminalReason.FORWARDED
        presentation = _load_intercom_module("ha.presentation.call_presentation")
        details = presentation.activity_details(activity.CallActivity(1,
            activity.CallActivityKind.PARTICIPANT_RELEASED, cause=cause, destination="Desk"))
        self.assertEqual(details["reason"], cause)
        self.assertEqual(details["destination"], "Desk")

    def test_route_requests_expose_pbx_ingress_provenance(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        module = _load_intercom_module("ha.automation.automation_routing")
        for origin in ("trunk", "extension"):
            with self.subTest(origin=origin):
                _presentation, runtime, session = _projection_case(ingress=origin)
                original = session.token
                session.update_metadata(connected_party="Forwarded destination")
                self.assertEqual(call_occurrence.event_fields(runtime.sip, session.call_id, session.state)["ingress"], origin)
                self.assertEqual(module.canonical_call_origin(origin, "conference"), origin)
                self.assertEqual(session.token, original)

    def test_disconnected_document_is_unavailable_like_every_absent_contact(self):
        model = _load_occurrence_view("pbx.account.phone_endpoint")
        admission = _load_occurrence_view("drivers.sip.admission")
        for kind in ("browser", "sip_account", "esphome"):
            with self.subTest(kind=kind):
                endpoint = model.PhoneEndpoint("receiver", "Desk", kind, availability="offline")
                rejected = admission.phone_refusal_response(endpoint, "offered-call")
                self.assertEqual((rejected.status, rejected.decline_reason), (480, "target_unreachable"))
                disabled = model.PhoneEndpoint("receiver", "Desk", kind, availability="unavailable")
                self.assertEqual(admission.phone_refusal_response(disabled, "offered-call").decline_reason,
                                 "target_disabled")
                live = model.PhoneEndpoint("receiver", "Desk", kind, availability="available")
                self.assertIsNone(admission.phone_refusal_response(live, "offered-call"))

    def test_connecting_route_request_maps_to_native_event_type(self) -> None:
        routing = _load_occurrence_view("ha.automation.automation_routing")
        self.assertEqual(routing.automation_event_type({
            "state": "connecting", "direction": "incoming", "route_request": True,
        }), "route_requested")

    def test_inbound_bridge_publishes_remote_ringing_with_direction(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        phone = _load_intercom_module("pbx.account.phone_endpoint").PhoneEndpoint
        presentation, runtime, session = _projection_case(state="remote_ringing", source_endpoint_id="native-source")
        runtime.endpoints.register(phone("native-source", "SIP source", "sip_account", availability="available"))
        runtime.sip.claim_endpoint(session.call_id, "native-source", role="source")
        runtime.sip.observe_leg(session.call_id, "native-wire", kind=LegKind.SIP, role="caller",
            endpoint_id="native-source", state="in_call")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(details["direction"], "incoming")
        self.assertEqual(details["sip_status_code"], 180)

    def test_assist_bridge_preserves_source_direction(self) -> None:
        from tests.voip_phase1_support import _load_intercom_module
        phone = _load_intercom_module("pbx.account.phone_endpoint").PhoneEndpoint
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
                    kind=LegKind.BROWSER if kind == 'browser' else LegKind.TRUNK if kind == 'trunk' else LegKind.SIP, role="ha_softphone" if kind == "browser" else "trunk" if kind == "trunk" else "caller",
                    endpoint_id="source" if kind != "trunk" else "", state="in_call")
                runtime.sip.add_leg(session.call_id, "assist-leg", kind=LegKind.ASSIST, role="assist", state="in_call")
                self.assertEqual(presentation.projection_details(runtime, session)["direction"], expected)
                self.assertEqual(call_occurrence.event_fields(runtime.sip, session.call_id, session.state)["ingress"], origin)
                if kind != "trunk":
                    self.assertEqual(presentation.projection_details(runtime, session, "source")["direction"], "outgoing")

    def test_route_override_publishes_resolved_callee(self) -> None:
        presentation, runtime, session = _projection_case(callee="Resolved desk", dialed_target="601")
        details = presentation.projection_details(runtime, session)
        self.assertEqual(session.callee, "Resolved desk")
        self.assertEqual(details["peer_name"], "Resolved desk")
        self.assertEqual(details["dialed_target"], "601")




if __name__ == "__main__":
    unittest.main()
