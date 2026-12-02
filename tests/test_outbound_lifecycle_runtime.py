"""Outbound lifecycle ownership observed with the real registry and HA projector."""

import asyncio
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack import outbound_lifecycle
from custom_components.voip_stack.core.sdp import RtpPcmFormat
from custom_components.voip_stack.endpoint_session import TerminationIntent
from custom_components.voip_stack.fsm import TerminalReason
from custom_components.voip_stack.outbound_dial import OutboundDial
from custom_components.voip_stack.phone_endpoint import PhoneEndpoint
from custom_components.voip_stack.sip_bridge import dialog_rtp_peer
from custom_components.voip_stack.sip_client import SipCallClient, SipDialog

from .permanent_media_support import make_audio_leg
from .test_inbound_softphone_routing import routing as routing

pytestmark = pytest.mark.ha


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
            self.audio_media = make_audio_leg(dialog_rtp_peer(self.dialog))
            self.local_rtp_port = self.dialog.local_rtp_port = self.audio_media.local_port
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
        session = registry.upsert(client.dialog_ids.call_id, owner="ha_softphone", state="calling",
            endpoint_id=endpoint, source_endpoint_id=endpoint, caller="Card", callee="Kitchen")
        registry.claim_endpoint(session.call_id, endpoint, role="source")
        registry.observe_leg(session.call_id, f"browser:{endpoint}", role="ha_softphone",
            endpoint_id=endpoint, state="calling")
        registry.attach_sip_client(session.call_id, leg_id or client.dialog_ids.call_id, client,
            role="callee", state="calling", endpoint_id="native-peer")
    return session


def watcher(registry, session):
    return session.named_tasks[f"client_watcher:{session.call_id}"]


@pytest.mark.parametrize("failure", ["cancel", "timeout", "publication", "successor"])
async def test_retained_browser_offer_releases_only_its_committed_preparation(
    hass, routing, socket_enabled, failure,
):
    from custom_components.voip_stack.browser_source_control import RetainedBrowserSource
    from custom_components.voip_stack.inbound_routing.softphone import publish_pending_ringing
    from custom_components.voip_stack.routing_selection import DestinationSelection

    runtime, events = routing
    registry = runtime.sip
    client = ControlledClient("retained-browser-offer")
    client.terminal_release.clear()
    session = start(runtime, client)
    await outbound_lifecycle.async_track_outbound_sip_client(hass, dial=OutboundDial(client, "ringing"),
        target="Kitchen", endpoint_id="default", control=session.control)
    await asyncio.wait_for(client.terminal_waiting.wait(), 1)
    source = RetainedBrowserSource(hass, session, client, "127.0.0.1", 5060)
    target = PhoneEndpoint("new-browser", "New browser", kind="browser", device_id="new-browser-device")
    runtime.endpoints.register(target)
    selected = DestinationSelection.collected("111")
    original_control = session.control
    media = registry.resource_for(session.call_id, "softphone_media")
    relay = registry.resource_for(session.call_id, "relay")
    owners = tuple(leg.media for leg in session.legs.values() if leg.media is not None)
    transports = tuple((owner.audio, owner.audio.stream, owner.audio.stream.rtp_socket,
        owner.audio.stream.rtcp_socket, owner.audio.stream.lease) for owner in owners)
    ready = asyncio.Event()

    def publish(invite, **values):
        publish_pending_ringing(hass, invite, **values)
        ready.set()
        if failure == "publication":
            raise RuntimeError("rejected browser offer publication")

    await asyncio.sleep(0)
    events.clear()
    task = asyncio.create_task(source.forward_to_browser(SimpleNamespace(publish_pending_ringing=publish),
        target, timeout=.03 if failure == "timeout" else 1, selection=selected))
    successor = None
    try:
        await asyncio.wait_for(ready.wait(), 1)
        if failure != "publication":
            leg = session.browser_participant(target.endpoint_id)
            assert leg.selection is selected and leg.state == "ringing"
        if failure == "successor":
            registry.transition(session.call_id, owner="bridge", state="in_call")
            successor = {"future": asyncio.get_running_loop().create_future(), "invite": source.invite}
            registry.set_pending_route(session.call_id, successor)
        if failure in {"cancel", "successor"}:
            task.cancel()
        error = (TimeoutError if failure == "timeout" else RuntimeError if failure == "publication"
            else asyncio.CancelledError)
        with pytest.raises(error):
            await task
        await asyncio.sleep(0)
        actual = [event for event in events if event.get("endpoint_id") == target.endpoint_id]
        if failure == "publication":
            assert actual == []
            assert session.browser_participant(target.endpoint_id) is None
            assert target.endpoint_id not in session.endpoint_claims
            assert registry.artifact_for(session.call_id, "pending_route") is None
        elif failure == "successor":
            assert session.control is not original_control
            assert session.browser_participant(target.endpoint_id) is leg and leg.state == "ringing"
            assert target.endpoint_id in session.endpoint_claims
            assert registry.artifact_for(session.call_id, "pending_route") is successor
            assert not successor["future"].done()
            assert not any(event.get("terminal_reason") for event in actual)
        else:
            assert [event["state"] for event in actual] == ["ringing", "cancelled"]
            expected = "no_answer" if failure == "timeout" else "cancelled"
            assert actual[-1]["reason"] == actual[-1]["terminal_reason"] == expected
            assert target.endpoint_id not in session.endpoint_claims
            assert registry.artifact_for(session.call_id, "pending_route") is None
        assert session.live and session.state == "in_call"
        assert session.control is original_control or failure == "successor"
        assert not source.committed and not source.retirement.committed
        assert registry.sip_client_for(session.call_id) is client and client.dialog is not None
        assert registry.resource_for(session.call_id, "softphone_media") is media
        assert registry.resource_for(session.call_id, "relay") is relay
        assert tuple((owner.audio, owner.audio.stream, owner.audio.stream.rtp_socket,
            owner.audio.stream.rtcp_socket, owner.audio.stream.lease) for owner in owners) == transports
        assert all(rtp.fileno() >= 0 and rtcp.fileno() >= 0 and (lease is None or not lease.released)
            for _, _, rtp, rtcp, lease in transports)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        client.terminal_release.set()
        await watcher(registry, session)
    await asyncio.sleep(0)
    if failure in {"cancel", "timeout"}:
        departed = [event for event in events if event.get("endpoint_id") == target.endpoint_id
            and event.get("terminal_reason")]
        assert len(departed) == 1, departed
        assert departed[0]["terminal_reason"] == ("no_answer" if failure == "timeout" else "cancelled")


async def test_terminal_invite_result_closes_and_finishes_immediately(hass, routing):
    runtime, _events = routing
    client = ControlledClient("call-busy", final="busy")
    session = start(runtime, client)
    await outbound_lifecycle.async_track_outbound_sip_client(hass, dial=OutboundDial(client, "busy"),
        target="Kitchen", endpoint_id="default", control=session.control)
    assert client.close_calls == 1
    assert session.termination_intent.reason is TerminalReason.BUSY
    assert session.terminated.is_set()
    assert runtime.sip.get_session(session.call_id) is None


async def test_ringing_call_reaches_media_then_remote_bye_cleanup(hass, routing, socket_enabled):
    runtime, events = routing
    client = ControlledClient("call-1")
    session = start(runtime, client)
    await outbound_lifecycle.async_track_outbound_sip_client(hass, dial=OutboundDial(client, "ringing"),
        target="Kitchen", endpoint_id="default", sip_uri="sip:kitchen@192.0.2.10", control=session.control)
    assert session.live and session.token.call_id == "call-1" and session.token.generation > 0
    await watcher(runtime.sip, session)
    await hass.async_block_till_done()
    assert client.close_calls == 1
    assert runtime.sip.get_session(session.call_id) is None
    phone_events = [event for event in events if event.get("endpoint_id") == "default"]
    in_call = [event for event in phone_events if event["state"] == "in_call"][-1]
    # Browser capture and playback remain separate from the peer's 16 kHz RTP.
    assert in_call["selected_tx_format"] == "48000:s16le:1:10"
    assert in_call["selected_rx_format"] == "48000:s16le:1:20"
    assert in_call["selected_tx_rtp_format"] == "pt=96:L16/16000/1/20ms"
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
    hass, routing, socket_enabled, monkeypatch, immediate_answer,
):
    """Neither immediate nor delayed 200 exposes an unowned browser stream."""
    from custom_components.voip_stack import media_leg_updates
    from custom_components.voip_stack.browser_phone_projection import _ha_softphone_state

    runtime, _events = routing
    client = ControlledClient("media-before-answer")
    client.terminal_release.clear()
    session = start(runtime, client)
    if immediate_answer:
        assert await client.wait_for_final() == "in_call"
    preparing, release = asyncio.Event(), asyncio.Event()
    native_prepare = media_leg_updates.prepare_initial_client_media

    async def hold_admission(*args, **kwargs):
        preparing.set()
        await release.wait()
        return await native_prepare(*args, **kwargs)

    monkeypatch.setattr(media_leg_updates, "prepare_initial_client_media", hold_admission)
    observations = []

    def observe(_snapshot):
        participant = session.browser_participant("default")
        if participant is not None and participant.state == "in_call":
            leg = runtime.sip.client_leg_for(client)
            owner = leg.media if leg is not None else None
            audio = owner.audio if owner is not None else None
            observations.append((audio, getattr(audio, "transport", None)))

    unsubscribe = runtime.sip.subscribe_state(observe)
    tracking = asyncio.create_task(outbound_lifecycle.async_track_outbound_sip_client(
        hass, dial=OutboundDial(client, "in_call" if immediate_answer else "ringing"),
        target="Kitchen", endpoint_id="default", control=session.control))
    try:
        await asyncio.wait_for(preparing.wait(), 1)
        assert session.browser_participant("default").state != "in_call"
        assert _ha_softphone_state(hass, "default")["state"] != "in_call"
        assert not observations
        if not immediate_answer:
            assert tracking.done(), "A provisional result blocked on its final media admission"
        release.set()
        await asyncio.wait_for(tracking, 1)
        await asyncio.wait_for(client.terminal_waiting.wait(), 1)
        assert observations and all(audio is client.audio_media and transport is not None
            and not transport.is_closing() for audio, transport in observations)
        assert _ha_softphone_state(hass, "default")["state"] == "in_call"
        assert runtime.sip.client_leg_for(client).media.audio is client.audio_media
    finally:
        release.set()
        client.terminal_release.set()
        await asyncio.gather(tracking, return_exceptions=True)
        task = session.named_tasks.get(f"client_watcher:{session.call_id}")
        if task is not None:
            await task
        unsubscribe()


async def test_detached_final_watcher_cannot_resurrect_replaced_call(hass, routing, socket_enabled):
    runtime, events = routing
    client = ControlledClient("call-1")
    client.final_release.clear()
    session = start(runtime, client)
    await outbound_lifecycle.async_track_outbound_sip_client(hass, dial=OutboundDial(client, "ringing"),
        target="Kitchen", endpoint_id="default", control=session.control)
    task = watcher(runtime.sip, session)
    replacement = ControlledClient("call-1", final="busy")
    with runtime.sip.state_operation():
        runtime.sip.remove_leg(session.call_id, "call-1")
        runtime.sip.attach_sip_client(session.call_id, "call-1", replacement, state="ringing")
    # Drain already queued projection events without awaiting this deliberately
    # blocked HA watcher; the peer final is released below.
    await asyncio.sleep(0)
    events.clear()
    sequence = session.event_context.sequence
    client.final_release.set()
    await task
    await hass.async_block_till_done(wait_background_tasks=False)
    try:
        assert not events
        assert session.event_context.sequence == sequence
        assert runtime.sip.sip_client_for(session.call_id) is replacement
        assert client.close_calls == 0
    finally:
        await client.close()


async def test_captured_retired_control_cannot_start_a_watcher_for_successor_generation(hass, routing):
    runtime, events = routing
    previous_client = ControlledClient("reused", final="busy")
    previous = start(runtime, previous_client)
    captured = previous.control
    await runtime.sip.request_termination(previous.call_id, TerminationIntent(TerminalReason.LOCAL_HANGUP))
    successor_client = ControlledClient("reused", final="busy")
    successor = start(runtime, successor_client)
    await hass.async_block_till_done()
    events.clear()
    assert outbound_lifecycle.observe_outbound_call_result(runtime.sip, "reused",
        state="in_call", control=captured, endpoint_id="default") is None
    await outbound_lifecycle.async_track_outbound_sip_client(hass,
        dial=OutboundDial(previous_client, "busy"), target="Kitchen", endpoint_id="default", control=captured)
    await hass.async_block_till_done()
    assert runtime.sip.get_session("reused") is successor and successor.live
    assert runtime.sip.sip_client_for("reused") is successor_client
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
    await outbound_lifecycle.async_track_outbound_sip_client(hass, dial=OutboundDial(client, "ringing"),
        target="Kitchen", endpoint_id="default", control=session.control)
    task = watcher(runtime.sip, session)
    await asyncio.wait_for(client.terminal_waiting.wait(), 1)
    assert session.state == "in_call"
    replacement = ControlledClient("call-1", final="busy")
    with runtime.sip.state_operation():
        previous_leg = runtime.sip.remove_leg(session.call_id, "call-1")
        runtime.sip.attach_sip_client(session.call_id, "call-1", replacement, state="in_call")
    await asyncio.sleep(0)
    events.clear()
    sequence = session.event_context.sequence
    try:
        client.terminal_release.set()
        await task
        await hass.async_block_till_done(wait_background_tasks=False)
        assert session.live, "A retired dialog watcher terminated its replacement"
        assert runtime.sip.get_session(session.call_id) is session
        assert runtime.sip.sip_client_for(session.call_id) is replacement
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
    await outbound_lifecycle.async_track_outbound_sip_client(hass, dial=OutboundDial(client, "ringing"),
        target="Kitchen", endpoint_id="default", control=captured)
    task = watcher(runtime.sip, session)
    await asyncio.wait_for(client.terminal_waiting.wait(), 1)
    participant = runtime.sip.client_leg_for(client)
    runtime.sip.transition(session.call_id, owner="parking", state="in_call")
    assert session.control is not captured
    assert runtime.sip.client_leg_for(client) is participant
    client.terminal_release.set()
    await task
    await hass.async_block_till_done(wait_background_tasks=False)
    assert session.terminated.is_set()
    assert session.termination_intent.reason is TerminalReason.REMOTE_HANGUP
    assert runtime.sip.get_session(session.call_id) is None
    assert client.close_calls == 1


async def test_detached_immediate_failure_cannot_terminate_replacement(hass, routing):
    runtime, _events = routing
    client = ControlledClient("immediate-failure", final="busy")
    session = start(runtime, client)
    task = asyncio.create_task(outbound_lifecycle.async_track_outbound_sip_client(hass,
        dial=OutboundDial(client, "busy"), target="Kitchen", endpoint_id="default", control=session.control))
    await asyncio.sleep(0)
    replacement = ControlledClient(session.call_id, final="busy")
    with runtime.sip.state_operation():
        previous_leg = runtime.sip.remove_leg(session.call_id, client.dialog_ids.call_id)
        runtime.sip.attach_sip_client(session.call_id, replacement.dialog_ids.call_id, replacement,
            role="callee", state="ringing")
    try:
        await task
        await hass.async_block_till_done(wait_background_tasks=False)
        assert session.live, "An old immediate outcome terminated its replacement"
        assert runtime.sip.sip_client_for(session.call_id) is replacement
        assert replacement.close_calls == 0
    finally:
        await previous_leg.close(TerminalReason.CANCELLED)


async def test_changed_control_observes_physical_leg_without_reassigning_endpoint(hass, routing):
    runtime, _events = routing
    client = ControlledClient("retained", final="busy")
    session = start(runtime, client)
    previous = session.control
    runtime.sip.transition(session.call_id, owner="parking", state="in_call")
    current = session.control
    assert current is not previous
    outbound_lifecycle.observe_outbound_call_result(runtime.sip, session.call_id,
        state="in_call", control=previous, endpoint_id="default")
    leg = runtime.sip.client_leg_for(client)
    assert leg.endpoint_id == "native-peer" and leg.role == "callee"
    assert leg.state == "in_call" and session.control is current


async def test_prepare_rejects_active_state_without_touching_clients(hass, routing):
    runtime, _events = routing
    client = ControlledClient("call-active", final="busy")
    session = start(runtime, client)
    with pytest.raises(ServiceValidationError, match="already has"):
        await outbound_lifecycle.async_prepare_ha_outbound_call(hass, "default")
    assert runtime.sip.sip_client_for(session.call_id) is client
    assert client.close_calls == 0


async def test_ui_cache_cannot_allow_another_originate_or_block_current_connected_identity(hass, routing):
    from custom_components.voip_stack.endpoint_session import MediaObservation

    runtime, _events = routing
    client = ControlledClient("active-owner", final="busy")
    session = start(runtime, client)
    runtime.sip.transition(session.call_id, state="in_call")
    control = session.control
    runtime.softphones["default"].update(call_id="obsolete-cache", state="idle")
    with pytest.raises(ServiceValidationError, match="already has"):
        await outbound_lifecycle.async_prepare_ha_outbound_call(hass, "default")
    outbound_lifecycle.attach_outbound_connected_identity_state(hass, client, endpoint_id="default")
    participant = session.browser_participant("default")
    participant.media_observation = MediaObservation("CAMERA", True, "retained-video-diagnosis", 7)
    client.connected_party = "Current Peer"
    client.on_connected_identity("Current Peer", "sip:current@127.0.0.1")
    assert session.metadata["connected_party"] == "Current Peer"
    assert session.metadata["connected_uri"] == "sip:current@127.0.0.1"
    assert session.control is control and session.live
    assert runtime.softphones["default"]["call_id"] == session.call_id
    assert runtime.softphones["default"]["state"] == "in_call"
    assert runtime.softphones["default"]["last_sip_event"] == "UPDATE"
    assert participant.media_observation == MediaObservation("UPDATE", True, "retained-video-diagnosis", 7)
    observed = participant.media_observation
    runtime.sip.release_endpoint_claim(session.call_id, "default")
    client.connected_party = "Late Peer"
    client.on_connected_identity("Late Peer", "sip:late@127.0.0.1")
    assert session.metadata["connected_party"] == "Current Peer"
    assert participant.media_observation is observed


async def test_prepare_cleans_only_stale_clients_for_selected_phone(hass, routing):
    runtime, _events = routing
    runtime.endpoints.register(PhoneEndpoint(endpoint_id="office", name="office", kind="browser"))
    selected, other = ControlledClient("selected", final="busy"), ControlledClient("other", final="busy")
    start(runtime, selected)
    other_session = start(runtime, other, "office")
    runtime.sip.release_endpoint_claim("selected", "default")
    runtime.sip.transition("selected", state="idle")
    await outbound_lifecycle.async_prepare_ha_outbound_call(hass, "default")
    assert selected.close_calls == 1
    assert runtime.sip.get_session("selected") is None
    assert runtime.sip.sip_client_for(other_session.call_id) is other and other_session.live
    assert other.close_calls == 0
