"""SIP and live document participants share the production Dial and topology."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


import asyncio
from dataclasses import replace
from unittest.mock import Mock

import pytest

from custom_components.voip_stack.ha.sip import signaling as sip_runtime
from custom_components.voip_stack.ha.configuration.group_config import materialize_ring_step
from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from .route_test_inputs import dial_group
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from custom_components.voip_stack.pbx.call.route_selection import RouteChoice
from .browser_document_test_inputs import connect_browser
from .route_test_inputs import route_runtime
from .routing_test_inputs import _invite, routing as routing

pytestmark = pytest.mark.ha


async def start_document_dial(hass, runtime, *, live=True):
    registry = runtime.sip
    endpoint = runtime.endpoints.require("browser")
    document = connect_browser(runtime, endpoint.endpoint_id, document_id="receiving-document") if live else None
    candidates = (() if document is None else (BrowserLeg(endpoint.endpoint_id,
        endpoint.endpoint_id, endpoint.name, endpoint.device_id,
        media_client_id=document.document_id, presence_record=document,
        presence_token=document.token),))
    route = route_runtime(hass, runtime,
        browser_legs_for_member=lambda *_: candidates,
        prepare_outbound_leg=lambda **_: None)
    invite = replace(_invite(), source_host="127.0.0.1", remote_rtp_host="127.0.0.1")
    session = registry.upsert(invite.call_id, state="ringing", owner="router",
        caller=invite.caller, callee="Browser", source_endpoint_id="esp")
    registry.claim_endpoint(session.call_id, "esp", role="source")
    registry.observe_leg(session.call_id, invite.call_id, kind=LegKind.SIP, role="caller",
        endpoint_id="esp", sip_call_id=invite.call_id, state="ringing")
    registry.set_pending_invite(session.call_id, invite)
    entry = RosterEntry("browser-account", name="Browser",
        metadata=materialize_ring_step({"members": [endpoint.endpoint_id], "ring_timeout": 30}))
    task = session.create_task(dial_group(route, session, session.legs[invite.call_id], entry), name="forward")
    async with asyncio.timeout(1):
        while not task.done() and find_document_participant(session, endpoint.endpoint_id) is None:
            await asyncio.sleep(0)
    return session, task, document


async def test_live_document_rings_and_claims_source(hass, routing, monkeypatch, socket_enabled):
    runtime, events = routing
    wire = Mock(return_value=True)
    monkeypatch.setattr(sip_runtime, "send_final_response", wire)
    session, task, _document = await start_document_dial(hass, runtime)
    assert session.endpoint_claims["esp"] == "source"
    assert session.endpoint_claims["browser"] == "group_candidate"
    assert session.artifacts.dial_attempt.accepting
    await asyncio.sleep(0)
    projected = [event for event in events if event.get("endpoint_id") == "browser"]
    assert projected[-1]["state"] == "ringing"
    assert projected[-1]["call_id"] == session.call_id
    assert not session.answer_committed and not task.done()
    assert all(call.args[2] != 200 for call in wire.call_args_list)


async def test_busy_document_refusal_preserves_existing_call(hass, routing, monkeypatch, socket_enabled):
    runtime, _events = routing
    registry = runtime.sip
    existing = registry.upsert("existing", owner="bridge", state="in_call")
    registry.claim_endpoint(existing.call_id, "browser", role="destination")
    monkeypatch.setattr(sip_runtime, "send_final_response", Mock(return_value=True))
    rejected, task, _document = await start_document_dial(hass, runtime)
    result = await asyncio.wait_for(task, 2)
    assert result.cause is TerminalReason.BUSY
    assert rejected.terminated.is_set()
    assert existing.live and runtime.endpoints.require("browser").active_call_id == "existing"
    assert not runtime.endpoints.require("esp").active_call_id


async def test_saved_account_without_a_live_document_has_no_pending_browser_offer(hass, routing, monkeypatch, socket_enabled):
    runtime, _events = routing
    monkeypatch.setattr(sip_runtime, "send_final_response", Mock(return_value=True))
    session, task, _document = await start_document_dial(hass, runtime, live=False)
    result = await asyncio.wait_for(task, 1)
    assert result.cause in {TerminalReason.UNAVAILABLE, TerminalReason.TRANSPORT_UNREACHABLE}
    assert session.terminated.is_set()
    assert find_document_participant(session, "browser") is None
    assert not runtime.endpoints.require("browser").active_call_id


async def test_document_descriptor_precedes_ready_and_committed_answer(hass, routing, monkeypatch, socket_enabled):
    runtime, events = routing
    registry = runtime.sip
    wire = Mock(return_value=True)
    monkeypatch.setattr(sip_runtime, "send_final_response", wire)
    session, task, document = await start_document_dial(hass, runtime)
    dial = session.artifacts.dial_attempt
    assert dial.offers.respond(RouteChoice(action="answer_ha", endpoint_id="browser",
        media_client_id=document.document_id))
    descriptor = None
    async with asyncio.timeout(1):
        while descriptor is None:
            descriptor = registry.resource_for(session.call_id, "softphone_media_endpoint:browser")
            await asyncio.sleep(0)
    assert descriptor["media_client_id"] == document.document_id
    assert not {"local_rtp_port", "rtp_reservation", "audio_rtp_socket"} & descriptor.keys()
    assert not task.done() and not session.answer_committed
    assert all(call.args[2] != 200 for call in wire.call_args_list)
    playback = descriptor["browser_playback"]
    socket = object()
    playback.attach(socket)
    playback.ready(socket)
    result = await asyncio.wait_for(task, 2)
    assert result.status == "connected" and result.receipt.current
    assert session.answer_committed and session.state == "in_call"
    assert len([call for call in wire.call_args_list if call.args[2] == 200]) == 1
    assert session.endpoint_claims == {"esp": "source", "browser": "destination"}
    assert document_audio_port(find_document_participant(session, "browser")) is descriptor["frame_audio"]
    assert registry.get_leg_media(session.call_id, session.call_id).audio.local_port > 0
    await asyncio.sleep(0)
    projected = [event for event in events if event.get("endpoint_id") == "browser"]
    assert projected[-1]["state"] == "in_call"
    assert projected[-1]["call_id"] == session.call_id
