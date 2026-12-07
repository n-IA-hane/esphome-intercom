"""Outbound lifecycle ownership observed with the real registry and HA projector."""

from custom_components.voip_stack.drivers.ws.dial import DocumentOffers

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.drivers.ws.frame_ports import document_audio_port


from custom_components.voip_stack.drivers.ws.participants import find_document_participant


from custom_components.voip_stack.drivers.sip import calls as sip_calls


import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.sip import outbound_lifecycle
from custom_components.voip_stack.core.sdp import RtpPcmFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.pbx.call.causes import TerminalReason
from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDialog

from .sip_peer_sockets import bind_media_pair
from . import routing_test_inputs
from .test_automation_originate_ha import lab as lab
from .test_browser_phone_policy_ha import browser_lab as browser_lab, originate, outgoing_client

pytestmark = pytest.mark.ha
uncomposed_routing = routing_test_inputs.routing


@pytest.fixture
async def routing(hass, uncomposed_routing):
    from custom_components.voip_stack.ha.composition.runtime_composition import compose_call_runtime

    runtime, events = uncomposed_routing
    compose_call_runtime(hass, runtime)
    try:
        yield runtime, events
    finally:
        await runtime.services.shutdown(runtime.sip)


@pytest.fixture
async def observed_outbound(browser_lab):
    from custom_components.voip_stack.ha.configuration.const import CALL_EVENT

    lab = browser_lab
    lab.events = []
    unsubscribe = lab.hass.bus.async_listen(CALL_EVENT, lambda event: lab.events.append(event.data))
    try:
        yield lab
    finally:
        unsubscribe()


class ControlledClient(SipCallClient):
    """Keep the real client contract while controlling final/terminal arrival."""

    def __init__(self, call_id, *, final="in_call", terminal="remote_hangup"):
        super().__init__(local_ip="127.0.0.1", local_name="Card", local_sip_port=0,
            local_rtp_port=0, call_id=call_id, video_formats=())
        self.final, self.terminal = final, terminal
        self.final_release = asyncio.Event()
        self.final_release.set()
        self.terminal_release = asyncio.Event()
        self.terminal_release.set()
        self.terminal_waiting = asyncio.Event()
        self.close_calls = 0
        self.connected_party = "Kitchen P4"
        self.last_sip_status_code = 486 if final == "busy" else 180
        self.last_sip_reason = "Busy Here" if final == "busy" else "Ringing"

    async def wait_for_final(self):
        await self.final_release.wait()
        if self.final == "in_call":
            fmt = RtpPcmFormat(96, "L16", 16000, 1, 20)
            self.dialog = SipDialog(target="Kitchen", remote_host="127.0.0.1", remote_sip_port=5060,
                remote_rtp_host="127.0.0.1", remote_rtp_port=42000, local_rtp_port=0,
                call_id=self.dialog_ids.call_id, local_uri="sip:ha@127.0.0.1", remote_uri="sip:kitchen@127.0.0.1",
                send_format=fmt, recv_format=fmt)
            self.audio_rtp_socket, self.audio_rtcp_socket = bind_media_pair()
            self.local_rtp_port = self.audio_rtp_socket.getsockname()[1]
            self.dialog.local_rtp_port = self.local_rtp_port
            self.last_sip_status_code, self.last_sip_reason = 200, "OK"
        return self.final

    async def wait_for_dialog_termination(self):
        self.terminal_waiting.set()
        await self.terminal_release.wait()
        return self.terminal

    async def close(self):
        self.close_calls += 1
        await super().close()


def start(runtime, client, endpoint="default", *, leg_id=""):
    registry = runtime.sip
    with registry.state_operation():
        session = registry.upsert(client.dialog_ids.call_id, owner='browser_phone', state="calling",
            endpoint_id=endpoint, source_endpoint_id=endpoint, caller="Card", callee="Kitchen")
        registry.claim_endpoint(session.call_id, endpoint, role="source")
        registry.observe_leg(session.call_id, f"browser:{endpoint}", kind=LegKind.BROWSER, role='browser_phone', projects_account=True,
            endpoint_id=endpoint, state="calling")
        sip_calls.attach_sip_client(registry, session.call_id, leg_id or client.dialog_ids.call_id, client,
            role="callee", state="calling", endpoint_id="native-peer")
    return session


def watcher(registry, session):
    client = sip_calls.sip_client_for(registry, session.call_id)
    leg = sip_calls.client_leg_for(registry, client)
    if leg is None:
        raise AssertionError("The test must capture its exact participant before retirement")
    assert leg.driver.lifetime_task is not None
    return leg.driver.lifetime_task


async def admit_driver(runtime, session, client):
    """Feed one controlled wire answer through the production SIP driver."""
    assert await client.wait_for_final() == "in_call"
    driver = sip_calls.client_leg_for(runtime.sip, client).driver
    await driver.acquire_source()
    await driver.prepare_answer()
    result = await driver.answer(connected_party="Kitchen", route_kind='browser_phone')
    assert result.committed
    driver.activate_membership()
    return driver


@pytest.mark.parametrize("failure", ["cancel", "timeout", "publication", "successor"])
async def test_document_dial_releases_only_its_exact_preparation(
    observed_outbound, failure,
):
    from custom_components.voip_stack.pbx.dial.dial_attempt import DialAttempt
    from custom_components.voip_stack.pbx.dial.dial_fork import DialDisposition, DialForkController
    from custom_components.voip_stack.drivers.ws.document_connections import DocumentAdmission
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
    from custom_components.voip_stack.drivers.ws.dial import BrowserLeg
    from custom_components.voip_stack.pbx.call.phases import LegPhase
    from custom_components.voip_stack.pbx.call.route_selection import DestinationSelection, RouteChoice
    from .browser_document_test_inputs import connect_browser

    lab = observed_outbound
    hass, runtime, events = lab.hass, lab.runtime, lab.events
    registry = runtime.sip
    session = await originate(lab)
    client = outgoing_client(lab, session)
    target = PhoneEndpoint("new-browser", "New browser", kind="browser", device_id="new-browser-device")
    runtime.endpoints.register(target)
    contact = connect_browser(runtime, target.endpoint_id, document_id="answering-document",
        user_id=lab.context.user_id)
    selected = DestinationSelection.collected("111")
    payload = BrowserLeg(target.endpoint_id, target.endpoint_id, target.name, target.device_id,
        selection=selected, media_client_id=contact.document_id,
        presence_token=contact.token, presence_record=contact)
    original_control = session.control
    media = registry.resource_for(session.call_id, "softphone_media")
    relay = registry.resource_for(session.call_id, "relay")
    source_leg = find_document_participant(session, "browser")
    source_frames = document_audio_port(source_leg)
    assert relay is not None and relay.connected
    assert source_frames is not None and not source_frames.closed
    owners = tuple(leg.media for leg in session.legs.values() if leg.media is not None)
    rtp_owners = tuple(owner for owner in owners if hasattr(owner.audio, "stream"))
    transports = tuple((owner.audio, owner.audio.stream, owner.audio.stream.rtp_socket,
        owner.audio.stream.rtcp_socket, owner.audio.stream.lease) for owner in rtp_owners)
    assert len(transports) == 1
    ready = asyncio.Event()
    prepared = []
    unpublished_descriptors = []
    capture_view_facts = registry.capture_view_facts

    def capture(session):
        # Fail while preparing the committed snapshot. External HA observers
        # run after commit and therefore cannot veto an already visible fact.
        if failure == "publication" and find_document_participant(session, target.endpoint_id) is not None:
            unpublished_descriptors.append(registry.resource_for(session.call_id,
                f"softphone_media_endpoint:{target.endpoint_id}"))
            ready.set()
            raise RuntimeError("rejected browser offer publication")
        return capture_view_facts(session)

    async def prepare_document(leg, choice):
        assert choice.selection is selected and leg.selection is selected
        endpoint = prepare_document_endpoint(hass, session, leg.endpoint_id, leg.media_client_id,
            selection=leg.selection, admission=DocumentAdmission.capture(session, required=True))
        prepared.append(endpoint)
        ready.set()
        try:
            await endpoint.wait_ready()
            return endpoint
        except BaseException:
            await endpoint.rollback()
            raise

    dial = DialAttempt(session,
        offers=DocumentOffers(current=lambda leg: runtime.browser_documents.is_current(leg.presence_record), prepare=prepare_document),
        )
    candidate = dial.offers.candidate(payload)
    choice = RouteChoice(action="answer_ha", selection=selected,
        endpoint_id=target.endpoint_id, media_client_id=contact.document_id)
    assert dial.offers.respond(choice)
    registry.capture_view_facts = capture
    await asyncio.sleep(0)
    events.clear()
    task = asyncio.create_task(DialForkController(session, (candidate,),
        overall_timeout=.05 if failure == "timeout" else 1).run(lambda *_: False))
    successor = successor_endpoint = None
    try:
        await asyncio.wait_for(ready.wait(), 1)
        if failure != "publication":
            endpoint, = prepared
            assert endpoint.leg.selection is selected
            assert endpoint.leg.phase is LegPhase.INVITING
            assert not endpoint.committed and not dial.adoption.done()
        if failure == "successor":
            # Replace only the operation: even the same Call/control/generation
            # cannot authorize cleanup of a newly granted document descriptor.
            successor = DialAttempt(session,
                offers=DocumentOffers(current=lambda leg: runtime.browser_documents.is_current(leg.presence_record)))
            successor_endpoint = prepare_document_endpoint(hass, session,
                target.endpoint_id, contact.document_id, selection=selected,
                admission=DocumentAdmission.capture(session, required=True))
            successor_endpoint.validate()
        if failure in {"cancel", "successor"}:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            expected = DialDisposition.TIMEOUT if failure == "timeout" else DialDisposition.MEDIA_INCOMPATIBLE
            assert result.outcome.disposition is expected
            assert result.outcome.terminal_reason is (TerminalReason.NO_ANSWER
                if failure == "timeout" else TerminalReason.MEDIA_INCOMPATIBLE)
        await asyncio.sleep(0)
        actual = [event for event in events if event.get("endpoint_id") == target.endpoint_id]
        if failure == "publication":
            assert prepared == [] and actual == []
            descriptor, = unpublished_descriptors
            assert descriptor["frame_audio"].closed
            assert descriptor["browser_playback"]._closed
            assert find_document_participant(session, target.endpoint_id) is None
            assert registry.get_leg_media(session.call_id, f"browser:{target.endpoint_id}") is None
            assert target.endpoint_id not in session.endpoint_claims
            assert registry.resource_for(session.call_id, f"softphone_media_endpoint:{target.endpoint_id}") is None
        elif failure == "successor":
            assert endpoint.retired and not endpoint.committed
            assert session.artifacts.dial_attempt is successor and successor.accepting
            successor_endpoint.validate()
            assert find_document_participant(session, target.endpoint_id) is successor_endpoint.leg
            assert target.endpoint_id in session.endpoint_claims
            assert not successor_endpoint.playback._closed
            assert not successor_endpoint.audio.closed
            assert not any(event.get("terminal_reason") for event in actual)
        else:
            assert endpoint.retired and not endpoint.committed
            assert endpoint.audio.closed and endpoint.playback._closed
            assert target.endpoint_id not in session.endpoint_claims
            assert find_document_participant(session, target.endpoint_id) is None
            assert registry.resource_for(session.call_id, f"softphone_media_endpoint:{target.endpoint_id}") is None
            departures = [event for event in actual if event.get("type") == "ended"]
            assert len(departures) == 1, actual
            assert departures[0]["reason"] == departures[0]["terminal_reason"] == "cancelled"
        assert session.live and session.state == "in_call" and session.control is original_control
        assert not dial.adoptions
        assert sip_calls.sip_client_for(registry, client.dialog_ids.call_id) is client and client.dialog is not None
        assert registry.resource_for(session.call_id, "softphone_media") is media
        assert registry.resource_for(session.call_id, "relay") is relay and relay.connected
        assert document_audio_port(source_leg) is source_frames and not source_frames.closed
        assert tuple((owner.audio, owner.audio.stream, owner.audio.stream.rtp_socket,
            owner.audio.stream.rtcp_socket, owner.audio.stream.lease) for owner in rtp_owners) == transports
        assert all(rtp.fileno() >= 0 and rtcp.fileno() >= 0 and (lease is None or not lease.released)
            for _, _, rtp, rtcp, lease in transports)
    finally:
        registry.capture_view_facts = capture_view_facts
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await dial.close()
        if successor_endpoint is not None:
            await successor_endpoint.rollback()
        if successor is not None:
            await successor.close()
        await registry.terminate_call_wait(session.call_id,
            intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_terminal_invite_result_closes_and_finishes_immediately(observed_outbound, monkeypatch):
    from .native_document_test_inputs import until

    lab = observed_outbound
    lab.phones[0].auto_answer = False
    session = await originate(lab)
    client = outgoing_client(lab, session)
    closed, original_close = [], client.close
    async def close():
        closed.append(client)
        await original_close()
    monkeypatch.setattr(client, "close", close)
    lab.phones[0].final_status = 486
    lab.phones[0].answer()
    await until(lambda: session.terminated.is_set())
    assert closed == [client]
    assert session.termination_intent.reason is TerminalReason.BUSY
    assert lab.calls.get_session(session.call_id) is None


async def test_ringing_call_reaches_media_then_remote_bye_cleanup(observed_outbound, monkeypatch):
    from .native_document_test_inputs import until

    lab = observed_outbound
    lab.phones[0].auto_answer = False
    session = await originate(lab)
    client = outgoing_client(lab, session)
    closed, original_close = [], client.close
    async def close():
        closed.append(client)
        await original_close()
    monkeypatch.setattr(client, "close", close)
    assert session.live and session.token.generation > 0
    lab.phones[0].answer()
    await until(lambda: session.state == "in_call")
    client.connected_party = "Kitchen P4"
    client.on_connected_identity("Kitchen P4", "sip:kitchen@127.0.0.1")
    await lab.hass.async_block_till_done(wait_background_tasks=False)
    leg = sip_calls.client_leg_for(lab.calls, client)
    lifetime = leg.driver.lifetime_task
    assert lifetime is not None and not lifetime.done()
    assert client.audio_media.contract.send_format.wire_token() == (
        f"pt={lab.phones[0].payload_type}:L16/16000/1/20ms")
    lab.phones[0].remote_hangup()
    await until(lambda: session.terminated.is_set())
    await lifetime
    await lab.hass.async_block_till_done(wait_background_tasks=False)
    assert closed == [client]
    assert lab.calls.get_session(session.call_id) is None
    phone_events = [event for event in lab.events if event.get("endpoint_id") == "browser"]
    in_call = [event for event in phone_events if event["state"] == "in_call"][-1]
    assert in_call["selected_tx_format"] == "48000:s16le:1:10"
    assert in_call["selected_rx_format"] == "48000:s16le:1:20"
    assert in_call["selected_tx_rtp_format"] == "local/websocket"
    assert in_call["media_transport"] == "websocket"
    assert in_call["video_status"] == "inactive"
    assert in_call["connected_party"] == "Kitchen P4"
    assert in_call["peer_name"] == "Kitchen P4"
    ended = phone_events[-1]
    assert ended["state"] == "idle" and ended["terminal_reason"] == "remote_hangup"
    assert ended["actor"] == "remote"
    assert session.termination_intent.initiator == "remote_peer"
    assert in_call["sequence"] < ended["sequence"]


@pytest.mark.parametrize("immediate_answer", [False, True])
async def test_answer_publication_follows_permanent_audio_admission(
    observed_outbound, monkeypatch, immediate_answer,
):
    """Neither immediate nor delayed 200 exposes an unowned browser stream."""
    from custom_components.voip_stack.ha.presentation.browser_phone_projection import _account_state
    from .native_document_test_inputs import until

    lab = observed_outbound
    lab.phones[0].auto_answer = immediate_answer
    preparing, release = asyncio.Event(), asyncio.Event()
    prepare = lab.calls.connection_factory
    async def hold_admission(*args, **kwargs):
        preparing.set()
        await release.wait()
        return await prepare(*args, **kwargs)
    monkeypatch.setattr(lab.calls, "connection_factory", hold_admission)
    observations = []
    def observe(snapshot):
        current = lab.calls.get_session(snapshot.call_id)
        participant = find_document_participant(current, "browser") if current is not None else None
        if participant is not None and participant.state == "in_call":
            peer = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(current.call_id))
            leg = sip_calls.client_leg_for(lab.calls, peer) if peer is not None else None
            owner = leg.media if leg is not None else None
            audio = owner.audio if owner is not None else None
            observations.append((audio, getattr(audio, "transport", None)))
    unsubscribe = lab.calls.subscribe_state(observe)
    tracking = asyncio.create_task(originate(lab))
    session = None
    try:
        if not immediate_answer:
            session = await tracking
            lab.phones[0].answer()
        await asyncio.wait_for(preparing.wait(), 1)
        session = lab.calls.control_session(lab.runtime.endpoints.require("browser").active_call_id)
        client = outgoing_client(lab, session)
        assert find_document_participant(session, "browser").state != "in_call"
        assert _account_state(lab.hass, "browser")["state"] != "in_call"
        assert not observations
        if not immediate_answer:
            assert tracking.done(), "A provisional result blocked on its final media admission"
        release.set()
        await asyncio.wait_for(tracking, 1)
        await until(lambda: session.state == "in_call")
        assert observations and all(audio is client.audio_media and transport is not None
            and not transport.is_closing() for audio, transport in observations)
        assert _account_state(lab.hass, "browser")["state"] == "in_call"
        assert sip_calls.client_leg_for(lab.calls, client).media.audio is client.audio_media
    finally:
        release.set()
        await asyncio.gather(tracking, return_exceptions=True)
        unsubscribe()
        if session is not None and session.live:
            await lab.calls.terminate_call_wait(session.call_id,
                intent=TerminationIntent(TerminalReason.LOCAL_HANGUP))


async def test_retired_final_media_preparation_cannot_resurrect_replaced_call(
    hass, routing, socket_enabled, monkeypatch,
):
    runtime, events = routing
    client = ControlledClient("call-1")
    session = start(runtime, client)
    assert await client.wait_for_final() == "in_call"
    driver = sip_calls.client_leg_for(runtime.sip, client).driver
    preparing, release = asyncio.Event(), asyncio.Event()
    async def wait_for_wire_idle():
        preparing.set()
        await release.wait()
        return True
    monkeypatch.setattr(client, "async_wait_for_media_idle", wait_for_wire_idle)
    task = asyncio.create_task(driver.acquire_source())
    await preparing.wait()
    replacement = ControlledClient("call-1", final="busy")
    with runtime.sip.state_operation():
        runtime.sip.remove_leg(session.call_id, "call-1")
        sip_calls.attach_sip_client(runtime.sip, session.call_id, "call-1", replacement, state="ringing")
    await asyncio.sleep(0)
    events.clear()
    committed = session.committed_state
    release.set()
    try:
        with pytest.raises(RuntimeError, match="ended or moved"):
            await task
        await hass.async_block_till_done(wait_background_tasks=False)
        assert not events
        assert session.committed_state is committed
        assert sip_calls.sip_client_for(runtime.sip, session.call_id) is replacement
        assert client.close_calls == 0
    finally:
        await client.close()


async def test_captured_retired_driver_cannot_start_a_watcher_for_successor_generation(hass, routing):
    runtime, events = routing
    previous_client = ControlledClient("reused", final="busy")
    previous = start(runtime, previous_client)
    driver = sip_calls.client_leg_for(runtime.sip, previous_client).driver
    await runtime.sip.request_termination(previous.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
    successor_client = ControlledClient("reused", final="busy")
    successor = start(runtime, successor_client)
    await hass.async_block_till_done()
    events.clear()
    committed = successor.committed_state
    with pytest.raises(RuntimeError, match="ended or moved"):
        driver.ensure_watcher()
    assert not await driver.report_termination(TerminationIntent(TerminalReason.BUSY))
    await hass.async_block_till_done()
    assert runtime.sip.get_session("reused") is successor and successor.live
    assert sip_calls.sip_client_for(runtime.sip, "reused") is successor_client
    assert successor.committed_state is committed
    assert not successor.named_tasks and not events
    assert successor_client.close_calls == 0


@pytest.mark.parametrize("terminal", ["remote_hangup", "error"])
async def test_detached_established_watcher_cannot_terminate_replacement(
    hass, routing, socket_enabled, terminal,
):
    runtime, events = routing
    client = ControlledClient("call-1", terminal=terminal)
    client.terminal_release.clear()
    session = start(runtime, client)
    await admit_driver(runtime, session, client)
    task = watcher(runtime.sip, session)
    await asyncio.wait_for(client.terminal_waiting.wait(), 1)
    assert session.state == "in_call"
    replacement = ControlledClient("call-1", final="busy")
    with runtime.sip.state_operation():
        previous_leg = runtime.sip.remove_leg(session.call_id, "call-1")
        sip_calls.attach_sip_client(runtime.sip, session.call_id, "call-1", replacement, state="in_call")
    await hass.async_block_till_done(wait_background_tasks=False)
    events.clear()
    sequence = session.event_context.sequence
    try:
        client.terminal_release.set()
        await task
        await hass.async_block_till_done(wait_background_tasks=False)
        assert session.live, "A retired dialog watcher terminated its replacement"
        assert runtime.sip.get_session(session.call_id) is session
        assert sip_calls.sip_client_for(runtime.sip, session.call_id) is replacement
        assert replacement.close_calls == 0
        assert session.event_context.sequence == sequence and not events
    finally:
        await previous_leg.close(TerminalReason.CANCELLED)


@pytest.mark.parametrize("reserved_uac_identity", [False, True])
async def test_retained_established_participant_ends_call_after_control_changes(
    hass, routing, socket_enabled, reserved_uac_identity,
):
    runtime, _events = routing
    client = ControlledClient("retained-dialog")
    client.terminal_release.clear()
    session = start(runtime, client, leg_id="uac:retained-dialog" if reserved_uac_identity else "")
    captured = session.control
    await admit_driver(runtime, session, client)
    task = watcher(runtime.sip, session)
    await asyncio.wait_for(client.terminal_waiting.wait(), 1)
    participant = sip_calls.client_leg_for(runtime.sip, client)
    runtime.sip.transition(session.call_id, owner="parking", state="in_call")
    session.control.bind_application(SimpleNamespace(session=session))
    assert session.control is not captured
    assert sip_calls.client_leg_for(runtime.sip, client) is participant
    client.terminal_release.set()
    await task
    await hass.async_block_till_done(wait_background_tasks=False)
    assert session.terminated.is_set()
    assert session.termination_intent.reason is TerminalReason.REMOTE_HANGUP
    assert runtime.sip.get_session(session.call_id) is None
    assert client.close_calls == 1


async def test_retired_immediate_failure_cannot_terminate_replacement(hass, routing):
    runtime, events = routing
    client = ControlledClient("immediate-failure", final="busy")
    session = start(runtime, client)
    driver = sip_calls.client_leg_for(runtime.sip, client).driver
    replacement = ControlledClient(session.call_id, final="busy")
    with runtime.sip.state_operation():
        previous_leg = runtime.sip.remove_leg(session.call_id, client.dialog_ids.call_id)
        sip_calls.attach_sip_client(runtime.sip, session.call_id, replacement.dialog_ids.call_id, replacement,
            role="callee", state="ringing")
    await hass.async_block_till_done(wait_background_tasks=False)
    events.clear()
    committed = session.committed_state
    intent = TerminationIntent(TerminalReason.BUSY)
    try:
        with pytest.raises(RuntimeError, match="ended or moved"):
            driver.prepare_failure(intent)
        assert not await driver.report_termination(intent)
        await hass.async_block_till_done(wait_background_tasks=False)
        assert session.live, "An old immediate outcome terminated its replacement"
        assert sip_calls.sip_client_for(runtime.sip, session.call_id) is replacement
        assert replacement.close_calls == 0
        assert session.committed_state is committed and not events
    finally:
        await previous_leg.close(TerminalReason.CANCELLED)


async def test_changed_control_repeated_answer_cannot_reassign_endpoint(browser_lab):
    lab = browser_lab
    runtime = lab.runtime
    session = await originate(lab)
    client = outgoing_client(lab, session)
    leg = sip_calls.client_leg_for(runtime.sip, client)
    driver = leg.driver
    identity = leg.endpoint_id, leg.role
    previous = session.control
    runtime.sip.transition(session.call_id, owner="parking", state="in_call")
    session.control.bind_application(SimpleNamespace(session=session))
    current, committed = session.control, session.committed_state
    assert current is not previous
    result = await driver.answer(connected_party="Old dialed peer", route_kind="direct")
    leg = sip_calls.client_leg_for(runtime.sip, client)
    assert result.committed and not result.response_sent
    assert (leg.endpoint_id, leg.role) == identity
    assert leg.state == "in_call" and session.control is current
    assert session.committed_state is committed
    lab.phones[0].remote_hangup()
    await driver.lifetime_task


async def test_prepare_rejects_active_state_without_touching_clients(hass, routing):
    runtime, _events = routing
    client = ControlledClient("call-active", final="busy")
    session = start(runtime, client)
    with pytest.raises(ServiceValidationError, match="already has"):
        await outbound_lifecycle.async_prepare_ha_outbound_call(hass, "default")
    assert sip_calls.sip_client_for(runtime.sip, session.call_id) is client
    assert client.close_calls == 0


async def test_ui_cache_cannot_allow_another_originate_or_block_current_connected_identity(browser_lab):
    from custom_components.voip_stack.pbx.call.session import MediaObservation

    lab = browser_lab
    hass, runtime = lab.hass, lab.runtime
    session = await originate(lab)
    client = outgoing_client(lab, session)
    control = session.control
    runtime.browser_phone_states["browser"].update(call_id="obsolete-cache", state="idle")
    with pytest.raises(ServiceValidationError, match="already has"):
        await outbound_lifecycle.async_prepare_ha_outbound_call(hass, "browser")
    participant = find_document_participant(session, "browser")
    participant.media_observation = MediaObservation("CAMERA", True, "retained-video-diagnosis", 7)
    client.connected_party = "Current Peer"
    client.on_connected_identity("Current Peer", "sip:current@127.0.0.1")
    assert session.metadata["connected_party"] == "Current Peer"
    assert session.metadata["connected_uri"] == "sip:current@127.0.0.1"
    assert session.control is control and session.live
    assert runtime.browser_phone_states["browser"]["call_id"] == session.call_id
    assert runtime.browser_phone_states["browser"]["state"] == "in_call"
    assert runtime.browser_phone_states["browser"]["last_sip_event"] == "UPDATE"
    assert participant.media_observation == MediaObservation("UPDATE", True, "retained-video-diagnosis", 7)
    runtime.sip.release_endpoint_claim(session.call_id, "browser")
    observed, committed = participant.media_observation, session.committed_state
    client.connected_party = "Late Peer"
    client.on_connected_identity("Late Peer", "sip:late@127.0.0.1")
    assert session.metadata["connected_party"] == "Current Peer"
    assert participant.media_observation is observed
    assert session.committed_state is committed


async def test_prepare_cleans_only_stale_clients_for_selected_phone(hass, routing):
    runtime, _events = routing
    runtime.endpoints.register(PhoneEndpoint(endpoint_id="office", name="office", kind="browser"))
    selected, other = ControlledClient("selected", final="busy"), ControlledClient("other", final="busy")
    start(runtime, selected)
    other_session = start(runtime, other, "office")
    runtime.sip.release_endpoint_claim("selected", "default")
    runtime.sip.get_session("selected").claim_termination(TerminationIntent(TerminalReason.LOCAL_HANGUP))
    await outbound_lifecycle.async_prepare_ha_outbound_call(hass, "default")
    assert selected.close_calls == 1
    assert runtime.sip.get_session("selected") is None
    assert sip_calls.sip_client_for(runtime.sip, other_session.call_id) is other and other_session.live
    assert other.close_calls == 0
