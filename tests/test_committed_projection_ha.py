"""Observe committed operations through the real HA projection and event bus."""

import asyncio

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.call_activity import CallActivityKind
from custom_components.voip_stack.const import CALL_EVENT
from custom_components.voip_stack.call_projection import bind_state_publisher, project_session_termination
from custom_components.voip_stack.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.endpoint_session import SessionHandoff
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.local_softphone_bridge import LocalSoftphoneBridge
from custom_components.voip_stack.pbx_runtime import SipEndpointRuntime
from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.runtime_data import VoipStackRuntime

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("kind,browser,origin,expected", [
    ("browser", True, "extension", "outgoing"),
    ("sip_account", True, "extension", "outgoing"),
    ("sip_account", False, "extension", "incoming"),
    ("esphome", False, "extension", "incoming"),
    (None, False, "trunk", "incoming"),
])
async def test_application_direction_uses_the_admitted_source_transport(
    hass, projection, kind, browser, origin, expected,
):
    runtime, events = projection
    registry = runtime.sip
    if kind is not None:
        runtime.endpoints.register(PhoneEndpoint("source", "Source", kind, availability="available"))
    with registry.state_operation():
        session = registry.upsert("application-direction", owner="assist", state="in_call",
            caller="Source", callee="Assist", source_endpoint_id="source" if kind else "",
            ingress=origin, origin=origin)
        if kind is not None:
            registry.claim_endpoint(session.call_id, "source", role="source")
        registry.observe_leg(session.call_id, "browser:source" if browser else "native-source",
            role="ha_softphone" if browser else "caller" if kind else "trunk",
            endpoint_id="source" if kind else "", state="in_call")
        registry.add_leg(session.call_id, "assist-leg", role="assist", state="in_call")
        registry.set_bridge_link(session.call_id, "assist-leg")
    await hass.async_block_till_done()
    aggregate = [event for event in events if event["scope"] == "sip_bridge"]
    assert aggregate and aggregate[-1]["direction"] == expected
    assert aggregate[-1]["ingress"] == aggregate[-1]["origin"] == origin
    assert (aggregate[-1]["caller"], aggregate[-1]["callee"]) == ("Source", "Assist")
    if browser:
        phone = [event for event in events if event.get("endpoint_id") == "source"]
        assert phone and phone[-1]["direction"] == "outgoing"


@pytest.mark.parametrize("source_kind,source_role", [
    ("sip_account", "caller"), ("esphome", "esp"), (None, "trunk"),
])
async def test_native_group_source_observes_the_actual_browser_winner(hass, projection, source_kind, source_role):
    runtime, events = projection
    registry = runtime.sip
    if source_kind:
        runtime.endpoints.register(PhoneEndpoint("source", "Native source", source_kind,
            availability="available"))
    with registry.state_operation():
        session = registry.upsert("group-winner", owner="router", state="ringing",
            caller="Native source", callee="RG Casa", route_kind="ring", dialed_target="RG Casa",
            source_endpoint_id="source" if source_kind else "", ingress="extension" if source_kind else "trunk")
        if source_kind:
            registry.claim_endpoint(session.call_id, "source", role="source")
        registry.observe_leg(session.call_id, "native-source", role=source_role,
            endpoint_id="source" if source_kind else "", state="ringing")
        registry.claim_endpoint(session.call_id, "kitchen", role="group_candidate")
        registry.observe_leg(session.call_id, "browser:kitchen", role="ha_softphone",
            endpoint_id="kitchen", state="ringing")
    await hass.async_block_till_done()
    events.clear()
    with registry.state_operation():
        registry.transition(session.call_id, state="in_call", owner="ha_softphone",
            dest_endpoint_id="kitchen")
        for leg in tuple(session.legs.values()):
            registry.observe_leg(session.call_id, leg.leg_id, role=leg.role,
                endpoint_id=leg.endpoint_id, state="in_call")
    await hass.async_block_till_done()
    aggregate = [event for event in events if event["scope"] == "sip_bridge" and event["state"] == "in_call"]
    assert len(aggregate) == 1, "A native caller needs the same committed winner as the receiving card"
    assert aggregate[0]["direction"] == "incoming"
    assert aggregate[0]["dialed_target"] == "RG Casa"
    assert aggregate[0]["connected_party"] == aggregate[0]["answered_by"] == "Kitchen"
    assert aggregate[0]["peer_name"] == "Kitchen"
    assert runtime.softphones["kitchen"]["direction"] == "incoming"
    assert runtime.softphones["kitchen"]["peer_name"] == "Native source"


async def test_native_destination_does_not_duplicate_the_browser_source_view(hass, projection):
    runtime, events = projection
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert("browser-to-native", owner="ha_softphone", state="ringing",
            caller="Office", callee="Native destination", source_endpoint_id="office",
            endpoint_id="office")
        registry.claim_endpoint(session.call_id, "office", role="source")
        registry.observe_leg(session.call_id, "browser:office", role="ha_softphone",
            endpoint_id="office", state="ringing")
        registry.observe_leg(session.call_id, "native-destination", role="callee", state="ringing")
    await hass.async_block_till_done()
    events.clear()
    with registry.state_operation():
        registry.transition(session.call_id, state="in_call")
        for leg in tuple(session.legs.values()):
            registry.observe_leg(session.call_id, leg.leg_id, role=leg.role,
                endpoint_id=leg.endpoint_id, state="in_call")
    await hass.async_block_till_done()
    answered = [event for event in events if event["state"] == "in_call"]
    assert len(answered) == 1, "A receiving SIP leg is not a second source observation"
    assert answered[0]["scope"] == "session"
    assert answered[0]["endpoint_id"] == "office"
    assert answered[0]["direction"] == "outgoing"


async def test_participant_release_uses_current_ownership_even_with_a_stale_phone_view(hass, projection):
    from custom_components.voip_stack.participant_control import release_browser_participant

    runtime, events = projection
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert("release", owner="ha_softphone", state="in_call",
            caller="Office", callee="Kitchen", source_endpoint_id="office")
        for endpoint_id in ("office", "kitchen"):
            registry.claim_endpoint(session.call_id, endpoint_id)
            registry.observe_leg(session.call_id, f"browser:{endpoint_id}", role="ha_softphone",
                endpoint_id=endpoint_id, state="in_call")
    await hass.async_block_till_done()
    events.clear()
    runtime.softphones["office"].update(call_id="unrelated-old-view", state="idle")
    assert release_browser_participant(hass, session, endpoint_id="office",
        cause=TerminalReason.FORWARDED, destination="Parking 701")
    await hass.async_block_till_done()
    assert set(session.endpoint_claims) == {"kitchen"}
    assert session.legs["browser:office"].state == "cancelled"
    assert runtime.softphones["office"]["state"] == "idle"
    terminal = [event for event in events if event.get("endpoint_id") == "office"]
    assert len(terminal) == 1
    assert terminal[0]["reason"] == terminal[0]["terminal_reason"] == "forwarded"
    assert terminal[0]["dialed_target"] == "Parking 701"
    assert runtime.softphones["kitchen"]["state"] == "in_call"
    events.clear()
    registry.observe_leg(session.call_id, "peer", role="callee", state="in_call")
    await hass.async_block_till_done()
    assert not [event for event in events if event.get("endpoint_id") == "office"]


@pytest.fixture
async def projection(hass):
    endpoints = EndpointRegistry()
    for identity in ("office", "kitchen"):
        endpoints.register(PhoneEndpoint(endpoint_id=identity, name=identity.title(), kind="browser"))
    registry = SipEndpointRuntime()
    registry.activate()
    registry.bind_endpoint_registry(endpoints)
    entry = MockConfigEntry(domain="voip_stack", data={})
    entry.add_to_hass(hass)
    runtime = VoipStackRuntime(transport_config={}, assist_config={}, trunk_config={},
                              endpoints=endpoints, phones=None, sip=registry)
    entry.runtime_data = runtime
    registry.bind_termination_observer(lambda session, intent: project_session_termination(hass, session, intent))
    bind_state_publisher(hass, registry)
    events = []
    unsub = hass.bus.async_listen(CALL_EVENT, lambda event: events.append(event.data))
    try:
        yield runtime, events
    finally:
        unsub()
        await registry.shutdown()


@pytest.mark.parametrize("action,actor,cause", [
    ("hangup", "office", TerminalReason.LOCAL_HANGUP),
    ("hangup", "kitchen", TerminalReason.LOCAL_HANGUP),
    ("decline", "kitchen", TerminalReason.DECLINED),
])
async def test_local_terminal_has_one_cause_and_opposite_participant_actors(hass, projection, action, actor, cause):
    runtime, events = projection
    bridge = LocalSoftphoneBridge(runtime.endpoints, call_registry=runtime.sip)
    bridge.start_call("office", "kitchen", call_id="same-call")
    session = runtime.sip.get_session("same-call")
    generation = session.generation
    await hass.async_block_till_done()
    events.clear()
    getattr(bridge, action)(session.call_id, actor)
    await session.terminated.wait()
    await hass.async_block_till_done()
    terminal = [event for event in events if event.get("terminal_reason") == cause]
    assert not [event for event in events if event.get("reason") == "forwarded"]
    by_endpoint = {event["endpoint_id"]: event for event in terminal if event.get("endpoint_id")}
    assert set(by_endpoint) == {"office", "kitchen"}
    assert len(terminal) == 2
    for endpoint_id, event in by_endpoint.items():
        assert event["call_id"] == "same-call"
        assert event["generation"] == generation
        assert event["reason"] == event["terminal_reason"] == cause
        # HA origin remains the call ingress; actor expresses who performed
        # the occurrence relative to this participant's control surface.
        assert event["actor"] == ("self" if endpoint_id == actor else "remote")
        assert runtime.softphones[endpoint_id]["last_terminal_call_id"] == "same-call"
        assert runtime.softphones[endpoint_id]["state"] == "idle"


@pytest.mark.parametrize("readmitted", [False, True])
@pytest.mark.parametrize("removed", [False, True])
async def test_terminal_observation_uses_participation_at_the_decision(hass, projection, readmitted, removed):
    from custom_components.voip_stack.endpoint_session import TerminationIntent
    from custom_components.voip_stack.participant_control import release_browser_participant

    runtime, events = projection
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert("retained-membership", owner="bridge", state="in_call",
            source_endpoint_id="office", endpoint_id="kitchen", dest_endpoint_id="kitchen")
        for endpoint_id in ("office", "kitchen"):
            registry.claim_endpoint(session.call_id, endpoint_id)
            registry.observe_leg(session.call_id, f"browser:{endpoint_id}", role="ha_softphone",
                endpoint_id=endpoint_id, state="in_call")
    assert release_browser_participant(hass, session, endpoint_id="kitchen", cause=TerminalReason.NO_ANSWER)
    if removed:
        assert registry.remove_leg(session.call_id, "browser:kitchen") is not None
    if readmitted:
        with registry.state_operation():
            registry.claim_endpoint(session.call_id, "kitchen")
            registry.observe_leg(session.call_id, "readmitted:kitchen", role="ha_softphone",
                endpoint_id="kitchen", state="in_call")
    await hass.async_block_till_done()
    events.clear()
    await registry.request_termination(session.call_id, TerminationIntent(TerminalReason.REMOTE_HANGUP))
    await hass.async_block_till_done()
    terminal = [event for event in events if event.get("terminal_reason") == "remote_hangup"]
    assert {event["endpoint_id"] for event in terminal if event.get("endpoint_id")} == (
        {"office", "kitchen"} if readmitted else {"office"})
    assert session.termination_participants == (frozenset({"office", "kitchen"}) if readmitted else frozenset({"office"}))


async def test_aborted_handoff_emits_no_activity_and_committed_occurrences_keep_order(hass, projection):
    runtime, events = projection
    session = runtime.sip.upsert("handoff", owner="router", state="in_call", caller="Alice", callee="Bob")
    await hass.async_block_till_done()
    events.clear()
    with pytest.raises(RuntimeError, match="injected publication failure"):
        with SessionHandoff(runtime.sip, session):
            session.record_activity(CallActivityKind.TRANSFERRED, destination="Uncommitted")
            raise RuntimeError("injected publication failure")
    await hass.async_block_till_done()
    assert not session.call_activities
    assert not any(event.get("event_type") == "transferred" for event in events)
    with runtime.sip.state_operation():
        session.record_activity(CallActivityKind.FORWARDING, destination="First", source="automation")
        session.record_activity(CallActivityKind.TRANSFERRED, destination="Second", source="REFER")
    await hass.async_block_till_done()
    occurrences = [event for event in events if event.get("event_type") in {"forwarding", "transferred"}]
    assert [(event["event_type"], event["destination"]) for event in occurrences] == [
        ("forwarding", "First"), ("transferred", "Second")]
    runtime.sip.observe_leg(session.call_id, "peer", role="callee", state="in_call")
    await hass.async_block_till_done()
    assert len([event for event in events if event.get("event_type") in {"forwarding", "transferred"}]) == 2


async def test_descriptor_installation_reaches_phone_before_ready_without_phase_change(hass, projection):
    from custom_components.voip_stack.browser_playback import BrowserPlayback
    from custom_components.voip_stack.core.sdp import RtpPcmFormat
    from custom_components.voip_stack.local_call_media import ApplicationCallSource

    runtime, events = projection
    registry = runtime.sip
    session = registry.upsert("ready", owner="parking", state="in_call",
                              source_endpoint_id="office", caller="Office", callee="701")
    registry.claim_endpoint(session.call_id, "office", role="source")
    registry.observe_leg(session.call_id, "browser:office", role="ha_softphone", state="in_call", endpoint_id="office")
    await hass.async_block_till_done()
    events.clear()
    playback = BrowserPlayback()
    tx = RtpPcmFormat(96, "L16", 48000, 1, 10)
    rx = RtpPcmFormat(97, "L16", 16000, 1, 20)
    contract = ApplicationCallSource(session.call_id, "127.0.0.1", 40000, tx, rx)
    registry.attach_media(session.call_id, {"endpoint_id": "office", "invite": contract,
        "browser_playback": playback, "video_requested": False})
    waiter = asyncio.create_task(playback.wait_ready())
    try:
        await hass.async_block_till_done(wait_background_tasks=False)
        assert not waiter.done()
        assert session.state == "in_call"
        assert runtime.softphones["office"]["selected_tx_format"] == "48000:s16le:1:10"
        # WebAudio's speaker contract is 48 kHz. The independently negotiated
        # receive leg remains 16 kHz/20 ms; microphone TX remains 48 kHz/10 ms.
        assert runtime.softphones["office"]["selected_rx_format"] == "48000:s16le:1:20"
        assert runtime.softphones["office"]["selected_tx_rtp_format"] == tx.wire_token()
        assert runtime.softphones["office"]["selected_rx_rtp_format"] == rx.wire_token()
        assert any(event.get("endpoint_id") == "office" and event.get("call_id") == "ready" for event in events)
        connection = object()
        playback.attach(connection)
        playback.ready(connection)
        await asyncio.wait_for(waiter, 1)
    finally:
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        await playback.close("test cleanup")


async def test_provisional_then_answer_in_one_loop_turn_remain_ordered(hass, projection):
    runtime, events = projection
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert("fast-peer", owner="ha_softphone", state="connecting",
            source_endpoint_id="office", caller="Office", callee="Peer")
        registry.claim_endpoint(session.call_id, "office", role="source")
        registry.observe_leg(session.call_id, "browser:office", role="ha_softphone",
            endpoint_id="office", state="connecting")
    await hass.async_block_till_done()
    events.clear()
    for state in ("remote_ringing", "in_call"):
        with registry.state_operation():
            registry.observe_leg(session.call_id, "browser:office", role="ha_softphone",
                endpoint_id="office", state=state)
            registry.transition(session.call_id, state=state)
    await hass.async_block_till_done()
    projected = [event for event in events if event.get("endpoint_id") == "office"]
    assert [event["state"] for event in projected] == ["remote_ringing", "in_call"]
    assert [event["sip_status_code"] for event in projected] == [180, 200]
    assert projected[0]["sequence"] < projected[1]["sequence"]


@pytest.mark.parametrize("incoming", [True, False])
async def test_answered_identity_uses_participants_and_preserves_logical_dial_target(hass, projection, incoming):
    from custom_components.voip_stack.core.sdp import RtpPcmFormat
    from custom_components.voip_stack.local_call_media import ApplicationCallSource

    runtime, events = projection
    registry = runtime.sip
    peer = runtime.endpoints.require("kitchen")
    runtime.endpoints.update(peer.endpoint_id, device_id="physical-peer-device")
    with registry.state_operation():
        session = registry.upsert("identity", state="in_call", owner="ha_softphone",
            caller="Portone" if incoming else "Office",
            callee="Office PBX" if incoming else "Kitchen",
            route_kind="ha_softphone" if incoming else "direct",
            source_endpoint_id="" if incoming else "office",
            dest_endpoint_id="office" if incoming else "kitchen",
            target_device_id="office-device" if incoming else "physical-peer-device",
            dialed_target="original-221")
        registry.claim_endpoint(session.call_id, "office", role="destination" if incoming else "source")
        registry.observe_leg(session.call_id, "browser:office", role="ha_softphone",
            endpoint_id="office", state="in_call")
        registry.observe_leg(session.call_id, "peer", role="caller" if incoming else "callee", state="in_call")
        fmt = RtpPcmFormat(96, "L16", 16000, 1, 20)
        # A redirect may change the wire target while the logical dial remains.
        accepted = ApplicationCallSource(session.call_id, "127.0.0.1", 40000, fmt, fmt,
            caller="Portone", target="redirected-555")
        registry.attach_media(session.call_id, {"endpoint_id": "office", "invite": accepted})
    await hass.async_block_till_done()
    view = runtime.softphones["office"]
    assert view["call_id"] == session.call_id
    assert view["callee"] == ("Office PBX" if incoming else "Kitchen")
    assert view["dialed_target"] == "original-221"
    assert view["peer_name"] == ("Portone" if incoming else "Kitchen")
    assert view["target_device_id"] == ("office-device" if incoming else "physical-peer-device")
    if incoming:
        assert view["connected_party"] == "Portone"
        assert view["answered_by"] == "Portone"
    public = [event for event in events if event.get("endpoint_id") == "office"]
    assert public and public[-1]["dialed_target"] == "original-221"
