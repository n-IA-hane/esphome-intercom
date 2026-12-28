"""A completed caller BYE and the other dialog's BYE have distinct lifetimes."""

import asyncio

import pytest

from custom_components.voip_stack.core import sip
from custom_components.voip_stack.drivers.sip.audio_engine import AudioEngine
from custom_components.voip_stack.ha.composition.integration import _audio_failed
from custom_components.voip_stack.ha.presentation.phone_state import phone_state, phone_state_observer
from custom_components.voip_stack.ha.runtime.entry import integration_services
from custom_components.voip_stack.pbx.plan.roster import RosterEntry
from .native_document_test_inputs import until
from .test_automation_originate_ha import assert_call_resources_released
from .test_conference_media_transition_ha import duplex
from .test_native_route_precedence_ha import attach
from .test_queue_call_ha import lab as lab, queue_lab as queue_lab, trunks as trunks, wait_for_bridge

pytestmark = [pytest.mark.ha, pytest.mark.parametrize("trunks", [True], indirect=True)]


@pytest.fixture
async def isolated_audio(queue_lab):
    runtime = queue_lab.runtime
    engine = runtime.media_streams.engine = AudioEngine(lambda legs: _audio_failed(runtime, legs))
    try:
        await engine.start()
        yield engine
    finally:
        await engine.close()
        runtime.media_streams.engine = None


async def _dial(runtime, client, target, route):
    if route == "automation":
        runtime.hass.states.async_set("input_text.on_call", target)
        target = "2000"
    status = await client.invite(target=target, remote_host="127.0.0.1",
        remote_sip_port=runtime.runtime.transport_config["sip_port"], timeout=3)
    if status == "ringing":
        status = await client.wait_for_final(timeout=3)
    assert status == "in_call", (status, client.last_sip_status_code)
    session = await wait_for_bridge(runtime, client.dialog_ids.call_id)
    listener = integration_services(runtime.hass).get("udp_listener").udp_server.endpoint
    assert listener.active_dialogs[session.call_id].invite.authenticated_username == "source"
    return session


@pytest.mark.parametrize("route", ["direct", "held", "automation", "consultation"])
async def test_caller_can_redial_after_its_200_while_callee_bye_retries(queue_lab, isolated_audio, monkeypatch, route):
    runtime = queue_lab
    caller, first_audio = await runtime.caller()
    retry, second_audio = await runtime.caller()
    run = None
    if route == "automation":
        runtime.roster.append(RosterEntry("On call", extension="2000", metadata={
            "virtual_endpoint": "automation", "automation_timeout": 5}))
        runtime.runtime.directory.replace(runtime.roster)
        run = await attach(runtime, {"destination": "On call"}, [
            {"action": "voip_stack.forward", "data": {"destination": "{{ states('input_text.on_call') }}"}}],
            trigger_name="voip_stack.call_received")
    slow, other = runtime.phones
    listener = integration_services(runtime.hass).get("udp_listener").udp_server.endpoint
    observer = phone_state_observer(runtime.hass)
    transitions = []
    unsubscribe = observer.subscribe(lambda payload, _context: transitions.append(payload))
    directory = runtime.runtime.endpoints
    blocked, responses = [], []
    receive = slow.datagram_received
    caller_receive = caller.protocol.datagram_received

    def withhold_bye(raw, address):
        if sip.parse_message(raw).method == "BYE":
            blocked.append((raw, address))
        else:
            receive(raw, address)

    def observe_response(raw, address):
        response = sip.parse_message(raw)
        if response.is_response and response.header("CSeq").endswith(" BYE"):
            responses.append(response.status_code)
        caller_receive(raw, address)

    def replay(request):
        caller.transport.sendto(sip.build_request("BYE", request.uri, request.headers),
            ("127.0.0.1", runtime.runtime.transport_config["sip_port"]))

    def assert_current(session):
        assert session.live and directory.require("source").active_call_id == session.call_id
        assert directory.require("bedroom1").active_call_id == session.call_id
        for state in (observer.previous["source"], phone_state(runtime.hass, "source")):
            assert state["state"] == "in_call"
            assert [(item["call_id"], item["generation"]) for item in state["calls"]] == [
                (session.call_id, session.generation)]

    monkeypatch.setattr(slow, "datagram_received", withhold_bye)
    monkeypatch.setattr(caller.protocol, "datagram_received", observe_response)
    try:
        old = await _dial(runtime, caller, "bedroom0", route)
        await duplex(runtime, caller, first_audio, slow, phase=0)
        source = runtime.calls.endpoint_claim_receipt(old.call_id, "source")
        callee = runtime.calls.endpoint_claim_receipt(old.call_id, "bedroom0")
        relay = runtime.calls.resource_for(old.call_id, "relay")
        if route in {"held", "consultation"}:
            previous = caller.dialog
            offer = previous.local_sdp_body.replace("a=sendrecv", "a=sendonly")
            candidate = await caller.async_prepare_video_reinvite(local_video_rtp_port=0,
                video_formats=(), video_direction="inactive", session_refresh=True,
                offer_template=offer, timeout=3)
            assert candidate is not None and caller.commit_prepared_reinvite(previous, candidate)
            await until(lambda: listener.active_dialogs[old.call_id].renegotiations == 1)
            assert source.current and callee.current and not blocked
            assert directory.require("source").active_call_id == old.call_id

        if route == "consultation":
            # A SIP account can already own a second call while the first is
            # held. The original claim must yield directly to that owner.
            current = await _dial(runtime, retry, "bedroom1", route)
            assert source.current and directory.require("source").active_call_id == old.call_id
        assert await caller.terminate() == "remote_hangup"
        assert responses == [200]
        if route != "consultation":
            assert observer.previous["source"]["state"] == "idle"
            current = await _dial(runtime, retry, "bedroom1", route)
        assert current.token != old.token
        if run is not None:
            assert [snapshot["call_id"] for snapshot in run.snapshots] == [old.call_id, current.call_id]
        assert not source.retained and relay.left_media.stream.quiesced
        assert old.termination_participants == {"source", "bedroom0"}
        assert_current(current)

        # The old request still has its original transaction and answer.
        original_bye = listener.completed_byes[old.call_id].request
        replay(original_bye)
        await until(lambda: len(responses) == 2 and len(blocked) >= 2)
        assert responses == [200, 200] and blocked[0] == blocked[1]
        assert not old.terminated.is_set() and callee.retained
        assert directory.require("bedroom0").active_call_id == old.call_id
        assert not relay.right_media.stream.lease.released
        assert_current(current)
        await duplex(runtime, retry, second_audio, other, phase=1)

        monkeypatch.setattr(slow, "datagram_received", receive)
        receive(*blocked[-1])
        blocked.clear()
        await asyncio.wait_for(old.terminated.wait(), 3)
        assert not callee.retained and not directory.require("bedroom0").active_call_id
        replay(original_bye)
        await until(lambda: len(responses) == 3)
        assert responses[-1] == 200
        assert_current(current)
        await duplex(runtime, retry, second_audio, other, phase=2)
        await retry.terminate()
        await asyncio.wait_for(current.terminated.wait(), 3)
        idle = [event["call"] for event in transitions
                if event["endpoint_id"] == "source" and event["phone"]["state"] == "idle"]
        ended = (current,) if route == "consultation" else (old, current)
        assert [(event["call_id"], event["generation"]) for event in idle] == [
            (session.call_id, session.generation) for session in ended]
        assert_call_resources_released(runtime)
        assert not isolated_audio.ports
    finally:
        unsubscribe()
        monkeypatch.setattr(slow, "datagram_received", receive)
        if blocked:
            receive(*blocked[-1])
        await asyncio.gather(caller.terminate(), retry.terminate())
        if run is not None:
            run.detach()
            await asyncio.gather(*run.tasks)
