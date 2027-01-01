"""Observe committed operations through the real HA projection and event bus."""

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.pbx.call.pending_route import PendingRoute

import asyncio

import pytest
from homeassistant.core import callback
from pytest_homeassistant.common import MockConfigEntry

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.pbx.call.activity import CallActivityKind
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT
from custom_components.voip_stack.ha.composition.call_views import bind_state_publisher
from custom_components.voip_stack.ha.presentation.call_projection import project_session_termination
from custom_components.voip_stack.pbx.account.endpoint_registry import EndpointRegistry
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.ha.runtime.entry import VoipStackRuntime
from .native_document_test_inputs import register_documents, begin_call, drain_tasks, until
from .test_automation_originate_ha import lab as lab

pytestmark = pytest.mark.ha


async def test_outer_transaction_rollback_cannot_publish_ha_success(hass, projection):
    from custom_components.voip_stack.core.transactions import MutationJournal
    runtime, events = projection
    registry = runtime.sip
    session = registry.upsert("outer-rollback", state="ringing", caller="Alice", callee="Bob")
    await hass.async_block_till_done()
    events.clear()
    previous = session.committed_state
    with pytest.raises(RuntimeError, match="outer"):
        with MutationJournal():
            with SessionHandoff(registry, session):
                registry.transition(session.call_id, state="in_call")
                session.record_activity(CallActivityKind.PICKED_UP, slot="701")
            raise RuntimeError("outer commit rejected")
    await hass.async_block_till_done()
    assert session.committed_state is previous
    assert session.state == "ringing" and events == []


async def test_reentrant_commit_before_ha_consumer_keeps_each_record_identity(hass, projection):
    runtime, events = projection
    registry = runtime.sip
    session = registry.upsert("reentrant-journal", state="ringing", caller="Alice", callee="Original")
    await hass.async_block_till_done()
    events.clear()
    publisher = runtime.services.get("state_publisher")
    publisher.unsubscribe()

    def reenter(record):
        if record.snapshot.state == "in_call":
            registry.transition(session.call_id, state="held", callee="Successor")

    unsubscribe = registry.subscribe_committed(reenter)
    publisher.unsubscribe = registry.subscribe_committed(publisher.changed)
    try:
        registry.transition(session.call_id, state="in_call", callee="Accepted")
        await hass.async_block_till_done()
        assert [(event["state"], event["callee"]) for event in events] == [
            ("in_call", "Accepted"), ("held", "Successor")]
        assert events[0]["sequence"] + 1 == events[1]["sequence"]
        assert [event["pbx_phase"] for event in events] == ["established", "held"]
        assert publisher.delivered[(session.call_id, session.generation)][("sip_bridge", "")] is session.committed_state
    finally:
        unsubscribe()


async def test_terminal_provenance_keeps_each_generation_of_a_reused_call_id(hass, projection):
    from homeassistant.core import Context
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    runtime, _events = projection
    registry = runtime.sip
    contexts, sessions, events = (Context(), Context()), [], []
    unsubscribe = hass.bus.async_listen(CALL_EVENT, events.append)
    try:
        for context in contexts:
            with registry.state_operation():
                session = registry.upsert("reused-terminal", state="in_call", caller="Office", callee="Kitchen",
                    source_endpoint_id="office", dest_endpoint_id="kitchen")
                registry.bind_controller(session.call_id, context=context)
                for endpoint, role in (("office", "source"), ("kitchen", "destination")):
                    assert registry.claim_endpoint(session.call_id, endpoint, role=role)
                    registry.observe_leg(session.call_id, f"browser:{endpoint}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                        endpoint_id=endpoint, state="in_call")
            if sessions:
                # A delayed projection cannot borrow the successor's Context
                # or republish the previous generation on its account views.
                retired = sessions[0]
                project_session_termination(hass, retired, retired.termination_intent)
            sessions.append(session)
            await registry.request_termination(session.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
        await hass.async_block_till_done()
        assert sessions[0].generation != sessions[1].generation
        terminal = [event for event in events if event.data.get("terminal_reason")]
        assert len(terminal) == 4
        for session, context in zip(sessions, contexts, strict=True):
            delivered = [event for event in terminal if event.data["generation"] == session.generation]
            assert {event.data["endpoint_id"] for event in delivered} == {"office", "kitchen"}
            assert all(event.context is context for event in delivered)
        publisher = runtime.services.get("state_publisher")
        assert not publisher.delivered and not publisher.activities
    finally:
        unsubscribe()


@pytest.mark.parametrize("replacement", [
    "none", "termination", "cancelled_decision", "dial", "route", "decision", "control",
    "route_operation",
])
async def test_pending_decision_cannot_resume_after_committed_observer_replaces_its_owner(
    hass, projection, replacement,
):
    from custom_components.voip_stack.core import sdp, sip
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.ha.automation.route_decisions import set_pending_route_decision
    from custom_components.voip_stack.drivers.sip.sip_server_state import SipInvite

    runtime, _events = projection
    registry = runtime.sip
    session = registry.upsert("reentrant-route", state="ringing", caller="Caller", callee="Original")
    fmt = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    invite = SipInvite(source_host="127.0.0.2", source_port=5060,
        request_uri=sip.parse_sip_uri("sip:original@127.0.0.1"),
        caller_uri=sip.parse_sip_uri("sip:caller@127.0.0.2"),
        target="original", caller="Caller", call_id=session.call_id, cseq="1 INVITE",
        remote_sdp=b"", send_format=fmt, recv_format=fmt,
        remote_rtp_host="127.0.0.2", remote_rtp_port=45000)
    decision = asyncio.get_running_loop().create_future()
    successor_decision = asyncio.get_running_loop().create_future()
    route = PendingRoute(future=decision, invite=invite)
    route.publish(registry, session.call_id)
    dial = DialAttempt(session, offers=DocumentOffers(current=lambda _leg: True))
    control = session.control
    route_operation = control.admit_route()
    seen = []
    successor = []
    barriers = []

    def reenter(record):
        if seen or not any(activity.kind is CallActivityKind.FORWARDING for activity in record.activities):
            return
        seen.append(record)
        if replacement == "termination":
            barriers.append(registry.request_termination(session.call_id,
                TerminationIntent(TerminalReason.LOCAL_HANGUP)))
        elif replacement == "cancelled_decision":
            decision.cancel()
        elif replacement == "dial":
            successor.append(DialAttempt(session, offers=DocumentOffers(current=lambda _leg: True)))
        elif replacement == "route":
            PendingRoute(future=successor_decision, invite=invite).publish(registry, session.call_id)
        elif replacement == "decision":
            route.future = successor_decision
        elif replacement == "control":
            session.install_conversation_control()
        elif replacement == "route_operation":
            successor.append(session.control.admit_route())

    unsubscribe = registry.subscribe_committed(reenter)
    try:
        set_pending_route_decision(hass, {"call_id": session.call_id,
            "action": "forward", "destination": "Forward target"})
        assert len(seen) == 1
        assert not successor_decision.done()
        if replacement == "none":
            assert decision.result().action == "forward"
            assert decision.result().destination == "Forward target"
            assert not dial.operation.current
            assert session.control is control and route_operation.current
        else:
            # Assert before yielding: terminal draining has not yet settled the
            # route, and the old continuation must not decide it in that gap.
            if replacement == "dial":
                assert session.artifacts.dial_attempt is successor[0]
                assert successor[0].accepting
            assert decision.cancelled() if replacement == "cancelled_decision" else not decision.done()
            if replacement == "termination":
                assert not session.live
                await barriers[0]
                assert decision.result().action == "cancel"
            elif replacement == "control":
                assert session.control is not control
            elif replacement != "dial":
                assert dial.accepting
                if replacement == "route_operation":
                    assert session.artifacts.route_token is successor[0]
                    assert successor[0].current and not route_operation.current
    finally:
        unsubscribe()
        for future in (decision, successor_decision):
            if not future.done():
                future.cancel()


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
            kind=LegKind.BROWSER if browser else LegKind.SIP if kind else LegKind.TRUNK, role='browser_phone' if browser else "caller" if kind else "trunk",
            endpoint_id="source" if kind else "", state="in_call")
        registry.add_leg(session.call_id, "assist-leg", kind=LegKind.ASSIST, role="assist", state="in_call")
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
        registry.observe_leg(session.call_id, "native-source", kind=LegKind.TRUNK if source_role == "trunk" else LegKind.SIP, role=source_role,
            endpoint_id="source" if source_kind else "", state="ringing")
        registry.claim_endpoint(session.call_id, "kitchen", role="group_candidate")
        registry.observe_leg(session.call_id, "browser:kitchen", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="kitchen", state="ringing")
    await hass.async_block_till_done()
    events.clear()
    with registry.state_operation():
        registry.transition(session.call_id, state="in_call", owner='browser_phone',
            dest_endpoint_id="kitchen")
        for leg in tuple(session.legs.values()):
            registry.observe_leg(session.call_id, leg.leg_id, kind=leg.kind, role=leg.role,
                endpoint_id=leg.endpoint_id, state="in_call")
    await hass.async_block_till_done()
    aggregate = [event for event in events if event["scope"] == "sip_bridge" and event["state"] == "in_call"]
    assert len(aggregate) == 1, "A native caller needs the same committed winner as the receiving card"
    assert aggregate[0]["direction"] == "incoming"
    assert aggregate[0]["dialed_target"] == "RG Casa"
    assert aggregate[0]["connected_party"] == aggregate[0]["answered_by"] == "Kitchen"
    assert aggregate[0]["peer_name"] == "Kitchen"
    assert runtime.browser_phone_states["kitchen"]["direction"] == "incoming"
    assert runtime.browser_phone_states["kitchen"]["peer_name"] == "Native source"


async def test_native_destination_does_not_duplicate_the_browser_source_view(hass, projection):
    runtime, events = projection
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert("browser-to-native", owner='browser_phone', state="ringing",
            caller="Office", callee="Native destination", source_endpoint_id="office",
            endpoint_id="office")
        registry.claim_endpoint(session.call_id, "office", role="source")
        registry.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="office", state="ringing")
        registry.observe_leg(session.call_id, "native-destination", kind=LegKind.SIP, role="callee", state="ringing")
    await hass.async_block_till_done()
    events.clear()
    with registry.state_operation():
        registry.transition(session.call_id, state="in_call")
        for leg in tuple(session.legs.values()):
            registry.observe_leg(session.call_id, leg.leg_id, kind=leg.kind, role=leg.role,
                endpoint_id=leg.endpoint_id, state="in_call")
    await hass.async_block_till_done()
    answered = [event for event in events if event["state"] == "in_call"]
    assert len(answered) == 1, "A receiving SIP leg is not a second source observation"
    assert answered[0]["scope"] == "session"
    assert answered[0]["endpoint_id"] == "office"
    assert answered[0]["direction"] == "outgoing"


async def test_participant_release_uses_current_ownership_even_with_a_stale_phone_view(hass, projection):
    from custom_components.voip_stack.drivers.ws.participants import DocumentRelease

    runtime, events = projection
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert("release", owner='browser_phone', state="in_call",
            caller="Office", callee="Kitchen", source_endpoint_id="office")
        for endpoint_id in ("office", "kitchen"):
            registry.claim_endpoint(session.call_id, endpoint_id)
            registry.observe_leg(session.call_id, f"browser:{endpoint_id}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                endpoint_id=endpoint_id, state="in_call")
    await hass.async_block_till_done()
    events.clear()
    runtime.browser_phone_states["office"].update(call_id="unrelated-old-view", state="idle")
    assert DocumentRelease.capture(session.state_runtime.endpoint_claim_receipt(session.call_id, "office")).release(TerminalReason.FORWARDED, destination="Parking 701")
    await hass.async_block_till_done()
    assert set(session.endpoint_claims) == {"kitchen"}
    assert session.legs["browser:office"].state == "cancelled"
    assert runtime.browser_phone_states["office"]["state"] == "idle"
    terminal = [event for event in events if event.get("endpoint_id") == "office"]
    assert len(terminal) == 1
    assert terminal[0]["reason"] == terminal[0]["terminal_reason"] == "forwarded"
    assert terminal[0]["dialed_target"] == "Parking 701"
    assert runtime.browser_phone_states["kitchen"]["state"] == "in_call"
    events.clear()
    registry.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="callee", state="in_call")
    await hass.async_block_till_done()
    assert not [event for event in events if event.get("endpoint_id") == "office"]


@pytest.fixture
async def projection(hass):
    endpoints = EndpointRegistry()
    for identity in ("office", "kitchen"):
        endpoints.register(PhoneEndpoint(endpoint_id=identity, name=identity.title(), kind="browser"))
    registry = CallRegistry()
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
    unsub = hass.bus.async_listen(CALL_EVENT, callback(lambda event: events.append(event.data)))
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
async def test_local_terminal_has_one_cause_and_opposite_participant_actors(
    hass, lab, hass_admin_user, action, actor, cause,
):
    phones = tuple(PhoneEndpoint(identity, identity.title(), kind="browser",
        device_id=f"device-{identity}", availability="available") for identity in ("office", "kitchen"))
    context = await register_documents(lab, phones, hass_admin_user, ("office-tab", "kitchen-tab"))
    runtime, events, tasks = lab.runtime, [], []
    records = []
    unsubscribe_records = lab.calls.subscribe_committed(records.append)
    unsub = hass.bus.async_listen(CALL_EVENT, callback(lambda event: events.append(event.data)))
    try:
        session, _document, command = await begin_call(lab, phones[0], phones[1].name,
            "office-tab", context, tasks, receive_video=False)
        await until(lambda: runtime.browser_phone_states.get("kitchen", {}).get("state") == "ringing",
            command=command)
        await command
        call_id, generation = session.call_id, session.generation
        admitted = {"source": session.participants.source_endpoint_id,
            "claims": dict(session.endpoint_claims),
            "legs": [(leg.leg_id, leg.endpoint_id, leg.role, leg.state) for leg in session.legs.values()]}
        await hass.async_block_till_done()
        prior_sequence = max(event["sequence"] for event in events if event.get("call_id") == call_id)
        events.clear()
        records.clear()
        await hass.services.async_call("voip_stack", action, {
            "device_id": f"device-{actor}", "call_id": call_id,
        }, blocking=True, context=context)
        await asyncio.wait_for(session.terminated.wait(), 2)
        await hass.async_block_till_done()
        terminal = [event for event in events if event.get("terminal_reason")]
        assert not [event for event in events if event.get("reason") == "forwarded"]
        by_endpoint = {event["endpoint_id"]: event for event in terminal if event.get("endpoint_id")}
        assert set(by_endpoint) == {"office", "kitchen"}, {
            "admitted": admitted,
            "intent": session.termination_intent,
            "events": [{key: event.get(key) for key in (
                "endpoint_id", "scope", "state", "reason", "terminal_reason", "actor", "sequence")}
                for event in events],
        }
        assert len(terminal) == 2, "\n".join(str((
            record.snapshot.revision, record.snapshot.participants,
            [(leg.leg_id, leg.phase.value, str(leg.state)) for leg in record.snapshot.legs],
            [(activity.sequence, activity.kind.value, activity.endpoint_id)
             for activity in record.activities])) for record in records)
        assert session.termination_intent.reason is cause
        assert session.termination_intent.actor_endpoint_id == actor
        for endpoint_id, event in by_endpoint.items():
            assert event["call_id"] == call_id
            assert event["generation"] == generation
            assert event["reason"] == event["terminal_reason"] == cause
            assert event["sequence"] > prior_sequence
            # HA origin remains the call ingress; actor expresses who performed
            # the occurrence relative to this participant's control surface.
            assert event["actor"] == ("self" if endpoint_id == actor else "remote")
            assert runtime.browser_phone_states[endpoint_id]["last_terminal_call_id"] == call_id
            assert runtime.browser_phone_states[endpoint_id]["state"] == "idle"
    finally:
        unsub()
        unsubscribe_records()
        await drain_tasks(tasks)


@pytest.mark.parametrize("readmitted", [False, True])
@pytest.mark.parametrize("removed", [False, True])
async def test_terminal_observation_uses_participation_at_the_decision(hass, projection, readmitted, removed):
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from custom_components.voip_stack.drivers.ws.participants import DocumentRelease

    runtime, events = projection
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert("retained-membership", owner="bridge", state="in_call",
            source_endpoint_id="office", endpoint_id="kitchen", dest_endpoint_id="kitchen")
        for endpoint_id in ("office", "kitchen"):
            registry.claim_endpoint(session.call_id, endpoint_id)
            registry.observe_leg(session.call_id, f"browser:{endpoint_id}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
                endpoint_id=endpoint_id, state="in_call")
    assert DocumentRelease.capture(session.state_runtime.endpoint_claim_receipt(session.call_id, "kitchen")).release(TerminalReason.NO_ANSWER)
    if removed:
        assert registry.remove_leg(session.call_id, "browser:kitchen") is not None
    if readmitted:
        with registry.state_operation():
            registry.claim_endpoint(session.call_id, "kitchen")
            registry.observe_leg(session.call_id, "readmitted:kitchen", kind=LegKind.BROWSER, role='browser_phone',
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
    runtime.sip.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="callee", state="in_call")
    await hass.async_block_till_done()
    assert len([event for event in events if event.get("event_type") in {"forwarding", "transferred"}]) == 2


async def test_descriptor_installation_reaches_phone_before_ready_without_phase_change(hass, projection):
    from custom_components.voip_stack.drivers.ws.browser_playback import BrowserPlayback
    from custom_components.voip_stack.core.sdp import RtpPcmFormat
    from custom_components.voip_stack.core.media.application_source import ApplicationCallSource

    runtime, events = projection
    registry = runtime.sip
    session = registry.upsert("ready", owner="parking", state="in_call",
                              source_endpoint_id="office", caller="Office", callee="701")
    registry.claim_endpoint(session.call_id, "office", role="source")
    registry.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True, state="in_call", endpoint_id="office")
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
        assert runtime.browser_phone_states["office"]["selected_tx_format"] == "48000:s16le:1:10"
        # WebAudio's speaker contract is 48 kHz. The independently negotiated
        # receive leg remains 16 kHz/20 ms; microphone TX remains 48 kHz/10 ms.
        assert runtime.browser_phone_states["office"]["selected_rx_format"] == "48000:s16le:1:20"
        assert runtime.browser_phone_states["office"]["selected_tx_rtp_format"] == tx.wire_token()
        assert runtime.browser_phone_states["office"]["selected_rx_rtp_format"] == rx.wire_token()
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
        session = registry.upsert("fast-peer", owner='browser_phone', state="connecting",
            source_endpoint_id="office", caller="Office", callee="Peer")
        registry.claim_endpoint(session.call_id, "office", role="source")
        registry.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="office", state="connecting")
    await hass.async_block_till_done()
    events.clear()
    for state in ("remote_ringing", "in_call"):
        with registry.state_operation():
            registry.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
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
    from custom_components.voip_stack.core.media.application_source import ApplicationCallSource

    runtime, events = projection
    registry = runtime.sip
    peer = runtime.endpoints.require("kitchen")
    runtime.endpoints.update(peer.endpoint_id, device_id="physical-peer-device")
    with registry.state_operation():
        session = registry.upsert("identity", state="in_call", owner='browser_phone',
            caller="Portone" if incoming else "Office",
            callee="Office PBX" if incoming else "Kitchen",
            route_kind='browser_phone' if incoming else "direct",
            source_endpoint_id="" if incoming else "office",
            dest_endpoint_id="office" if incoming else "kitchen",
            target_device_id="office-device" if incoming else "physical-peer-device",
            dialed_target="original-221")
        registry.claim_endpoint(session.call_id, "office", role="destination" if incoming else "source")
        registry.observe_leg(session.call_id, "browser:office", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id="office", state="in_call")
        registry.observe_leg(session.call_id, "peer", kind=LegKind.SIP, role="caller" if incoming else "callee", state="in_call")
        fmt = RtpPcmFormat(96, "L16", 16000, 1, 20)
        # A redirect may change the wire target while the logical dial remains.
        accepted = ApplicationCallSource(session.call_id, "127.0.0.1", 40000, fmt, fmt,
            caller="Portone", target="redirected-555")
        registry.attach_media(session.call_id, {"endpoint_id": "office", "invite": accepted})
    await hass.async_block_till_done()
    view = runtime.browser_phone_states["office"]
    assert view["call_id"] == session.call_id
    assert session.callee == ("Office PBX" if incoming else "Kitchen")
    assert view["local_name"] == runtime.endpoints.require("office").name
    assert view["callee"] == (view["local_name"] if incoming else session.callee)
    assert view["dialed_target"] == "original-221"
    assert view["peer_name"] == ("Portone" if incoming else "Kitchen")
    assert view["target_device_id"] == ("office-device" if incoming else "physical-peer-device")
    if incoming:
        assert view["connected_party"] == "Portone"
        assert view["answered_by"] == "Portone"
    public = [event for event in events if event.get("endpoint_id") == "office"]
    assert public and public[-1]["dialed_target"] == "original-221"
