"""An outgoing SIP receiver retires only after local browser publication."""

from tests.terminal_test_inputs import legacy_intent_for


import asyncio

import pytest

from custom_components.voip_stack.fsm import TerminalReason

from .test_browser_phone_policy_ha import browser_lab as browser_lab, originate
from .test_automation_originate_ha import lab as lab
from .test_local_source_runtime import local_source_lab as local_source_lab

pytestmark = pytest.mark.ha


@pytest.mark.parametrize("failure", ["before_publication", "after_publication"])
async def test_outgoing_browser_redirect_fault_preserves_exact_sip_receiver_and_retry(
    browser_lab, monkeypatch, failure,
):
    lab = browser_lab
    original_peer = lab.phones[0]
    original_peer.auto_answer = False
    session = await originate(lab)
    original_client = lab.calls.sip_client_for(session.call_id)
    wire_id = original_client.dialog_ids.call_id
    original_leg = session.legs[wire_id]
    original_media = lab.calls.resource_for(session.call_id, "softphone_media")
    sockets = original_client.audio_rtp_socket, original_client.audio_rtcp_socket
    descriptors = tuple(sock.fileno() for sock in sockets)
    ports = set(lab.runtime.rtp_port_pool.get("used", ()))
    policy = (session.owner, session.state, session.route_kind, session.caller,
        session.callee, dict(session.endpoint_claims))
    claims = {endpoint.endpoint_id: endpoint.active_call_id
        for endpoint in lab.runtime.endpoints.endpoints}
    actual_participants = lab.bridge._commit_participants
    actual_snapshot = lab.calls._state_snapshot
    observed = []

    def assert_predecessor_not_retired():
        # start_call now owns the whole transaction. These assertions belong
        # inside its cutover, after logical withdrawal but before publication
        # can release any CANCEL, queue, watcher or socket lifetime.
        assert lab.calls.sip_client_for(wire_id) is None
        assert not original_leg.closed
        assert tuple(sock.fileno() for sock in sockets) == descriptors
        assert not any(request.method in {"CANCEL", "BYE"} for request in original_peer.requests)

    def fail_participants(connection, **kwargs):
        if connection.call_id != session.call_id or connection.callee_endpoint_id != "kitchen":
            return actual_participants(connection, **kwargs)
        assert_predecessor_not_retired()
        observed.append(failure)
        raise RuntimeError("injected local browser publication failure")

    def fail_snapshot(current):
        if current is not session or session.owner != "local_bridge":
            return actual_snapshot(current)
        assert lab.bridge.require_call(session.call_id).callee_endpoint_id == "kitchen"
        assert_predecessor_not_retired()
        observed.append(failure)
        # All in-memory publication is complete, but the final state snapshot
        # still belongs to start_call's one reversible commit boundary.
        raise RuntimeError("injected local browser publication failure")

    async def forward():
        task = await lab.calls.forward_call(call_id=session.call_id,
            destination="kitchen", on_failure="resume")
        return await task

    try:
        with monkeypatch.context() as fault:
            if failure == "before_publication":
                fault.setattr(lab.bridge, "_commit_participants", fail_participants)
            else:
                fault.setattr(lab.calls, "_state_snapshot", fail_snapshot)
            result = await forward()
        assert result.status == "failed_resumed", result
        assert result.reason is TerminalReason.PROTOCOL_ERROR
        assert result.detail == "injected local browser publication failure"
        assert observed == [failure]
        assert lab.calls.get_session(session.call_id) is session and session.live
        assert (session.owner, session.state, session.route_kind, session.caller,
            session.callee, dict(session.endpoint_claims)) == policy
        assert lab.calls.sip_client_for(wire_id) is original_client
        assert session.legs[wire_id] is original_leg and not original_leg.closed
        assert original_client.dialog is None
        assert lab.calls.resource_for(session.call_id, "softphone_media") is original_media
        assert lab.bridge.get_call(session.call_id) is None
        assert tuple(sock.fileno() for sock in sockets) == descriptors
        assert set(lab.runtime.rtp_port_pool.get("used", ())) == ports
        assert len(original_peer.invites) == 1
        assert not any(request.method in {"CANCEL", "BYE"} for request in original_peer.requests)
        assert {endpoint.endpoint_id: endpoint.active_call_id
            for endpoint in lab.runtime.endpoints.endpoints} == claims

        result = await forward()
        assert result.status == "ringing", result
        assert session.live and session.owner == "local_bridge"
        assert lab.bridge.require_call(session.call_id).callee_endpoint_id == "kitchen"
        async with asyncio.timeout(3):
            while not original_leg.closed:
                await asyncio.sleep(.01)
        assert any(request.method == "CANCEL" for request in original_peer.requests)
        assert len(original_peer.invites) == 1
        assert lab.calls.sip_client_for(wire_id) is None
        assert all(sock.fileno() == -1 for sock in sockets)
        assert lab.runtime.endpoints.require("bedroom0").active_call_id == ""
        caller = lab.bridge.acquire_media(session.call_id, "browser", "browser-owner")
        callee = lab.bridge.answer(session.call_id, "kitchen", "kitchen-owner").media_lease
        for endpoint, lease, peer, peer_lease, payload in (
            ("browser", caller, "kitchen", callee, b"\x3c\x00" * 480),
            ("kitchen", callee, "browser", caller, b"\x65\x00" * 480),
        ):
            lab.bridge.send_audio(session.call_id, endpoint, lease.token, payload)
            assert lab.bridge.receive_audio_nowait(session.call_id, peer, peer_lease.token) == payload
    finally:
        await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.get("used")


@pytest.mark.parametrize("failure", ["before_answer", "after_answer", "snapshot_flush"])
@pytest.mark.parametrize("winner_frames", ["absent", "unleased", "leased"])
async def test_local_browser_winner_failure_preserves_ringing_call_and_caller_lease(
    local_source_lab, monkeypatch, failure, winner_frames,
):
    from custom_components.voip_stack.endpoint_session import LegPhase
    from custom_components.voip_stack.local_softphone_bridge import LocalBridgeEventType, LocalMediaLease, _MediaLeaseState
    from custom_components.voip_stack.local_softphone_runtime import PendingLocalSource, start_local_softphone_call
    from custom_components.voip_stack.phone_endpoint import EndpointKind, PhoneEndpoint

    lab = local_source_lab
    lab.runtime.endpoints.register(PhoneEndpoint(endpoint_id="winner", name="Winner",
        kind=EndpointKind.BROWSER, device_id="winner-device", availability="available",
        capabilities=frozenset({"audio", "video", "dtmf"})))
    snapshot = start_local_softphone_call(lab.hass, "caller", "callee",
        caller_owner_id="caller-owner", request_video=True, enable_caller_video_send=True)
    session = lab.calls.get_session(snapshot.call_id)
    source = PendingLocalSource(lab.hass, snapshot, "127.0.0.1", 15060)
    caller = lab.bridge.acquire_media(session.call_id, "caller", "caller-owner")
    original = lab.bridge.connection_for(session.call_id)
    # A forwarded group publishes this participant before selecting its
    # answering document. It must remain that same participant at cutover.
    lab.calls.observe_leg(session.call_id, "browser:winner", role="ha_softphone",
        state="ringing", endpoint_id="winner", generation=session.generation)
    winner_leg = session.legs["browser:winner"]
    winner_leg.media_client_id = "winner-owner"
    lab.calls.claim_endpoint(session.call_id, "winner", role="ring_candidate")
    lab.calls.upsert(session.call_id, state="ringing", owner="router", route_kind="group")
    lab.calls.set_pending_invite(session.call_id, source.invite)
    winner_claim = next(resource for resource in session.resources
        if resource.name == "endpoint_claim:winner")
    frames = previous_lease = previous_attachment = None
    if winner_frames != "absent":
        frames = winner_leg.frame_transport = lab.bridge._new_endpoint_media("winner")
        if winner_frames == "leased":
            previous_lease = frames.lease = _MediaLeaseState(LocalMediaLease(
                session.call_id, "winner", "winner-owner", "published-winner-lease"))
        previous_attachment = frames.prepare_consumer(object(), lambda *_args: None).commit()
        frames.audio.put_nowait(b"winner-queued-audio")
        frames.video.put_nowait(b"winner-queued-video")
        frames.video_control.put_nowait("winner-queued-control")
    caller_frames, caller_lease = original.caller_media, original.caller_media.lease
    original_attachments = original.caller_media.attachment, original.callee_media.attachment
    original_media = lab.calls.resource_for(session.call_id, "softphone_media")
    original_claims = {endpoint.endpoint_id: endpoint.active_call_id
        for endpoint in lab.runtime.endpoints.endpoints}
    original_policy = (session.owner, session.state, dict(session.metadata), dict(session.endpoint_claims))
    actual_answer = lab.bridge.answer
    actual_snapshot = lab.calls._state_snapshot
    candidate_leases = []
    observed_faults = []
    bridge_events = []
    publication_order = []

    def observe_bridge(event):
        committed = session.committed_state
        bridge_events.append((event.event_type, source.committed, committed.state,
            any(leg.leg_id == winner_leg.leg_id and leg.state == "in_call"
                for leg in committed.legs)))
        publication_order.append(("bridge", event.event_type))

    lab.bridge.subscribe(observe_bridge)
    lab.calls.subscribe_state(lambda committed: publication_order.append(("state", committed.state)))

    def fail_answer(*args, **kwargs):
        connection = lab.bridge.connection_for(session.call_id)
        assert connection.callee_leg is winner_leg
        assert winner_leg.phase is LegPhase.RINGING
        if failure == "before_answer":
            observed_faults.append(failure)
            raise RuntimeError("injected local winner publication failure")
        result = actual_answer(*args, **kwargs)
        candidate_leases.append(connection.callee_media.lease)
        assert session.state == "in_call" and session.metadata["dest_endpoint_id"] == "winner"
        if failure == "after_answer":
            observed_faults.append(failure)
            raise RuntimeError("injected local winner publication failure")
        return result

    def fail_snapshot(current):
        if current is session and session.state == "in_call":
            assert source.committed
            observed_faults.append(failure)
            raise RuntimeError("injected local winner publication failure")
        return actual_snapshot(current)

    with monkeypatch.context() as fault:
        fault.setattr(lab.bridge, "answer", fail_answer)
        if failure == "snapshot_flush":
            fault.setattr(lab.calls, "_state_snapshot", fail_snapshot)
        with pytest.raises(RuntimeError, match="injected local winner publication failure"):
            source.connect_browser("winner", "winner-owner", send_video=True)
    assert observed_faults == [failure]
    assert bridge_events == [], "A rolled-back answer must never be published to bridge listeners"
    assert lab.bridge.connection_for(session.call_id) is original
    assert lab.bridge.get_call(session.call_id) == snapshot
    assert not original.closed.is_set() and not original.caller_media.lease.released.is_set()
    assert original.caller_media is caller_frames and caller_frames.lease is caller_lease
    assert (original.caller_media.attachment, original.callee_media.attachment) == original_attachments
    assert all(lease.released.is_set() for lease in candidate_leases if lease is not previous_lease)
    assert session.legs[winner_leg.leg_id] is winner_leg
    assert winner_leg.state == "ringing" and winner_leg.phase is LegPhase.RINGING
    assert winner_leg.media_client_id == "winner-owner"
    assert winner_leg.frame_transport is frames
    assert next(resource for resource in session.resources
        if resource.name == "endpoint_claim:winner") is winner_claim
    assert session.artifacts.pending_invite is source.invite
    if frames is not None:
        assert not frames.closed and not frames.quiesced
        assert frames.lease is previous_lease and frames.attachment is previous_attachment
        assert tuple(frames.audio._queue) == (b"winner-queued-audio",)
        assert tuple(frames.video._queue) == (b"winner-queued-video",)
        assert tuple(frames.video_control._queue) == ("winner-queued-control",)
    if previous_lease is not None:
        assert not previous_lease.released.is_set()
    assert not source.committed
    assert lab.calls.resource_for(session.call_id, "softphone_media") is original_media
    assert (session.owner, session.state, dict(session.metadata), dict(session.endpoint_claims)) == original_policy
    assert {endpoint.endpoint_id: endpoint.active_call_id
        for endpoint in lab.runtime.endpoints.endpoints} == original_claims
    assert lab.bridge.validate_media_lease(session.call_id, "caller", caller.token)

    publication_order.clear()
    source.connect_browser("winner", "winner-owner", send_video=True)
    assert source.committed and session.state == "in_call"
    expected_events = [LocalBridgeEventType.ANSWERED]
    if previous_lease is None:
        expected_events.append(LocalBridgeEventType.MEDIA_LEASE_ACQUIRED)
    expected_events.append(LocalBridgeEventType.REDIRECTED)
    assert [event[0] for event in bridge_events] == expected_events
    assert all(committed and state == "in_call" and winner_committed
        for _event, committed, state, winner_committed in bridge_events)
    assert publication_order.index(("state", "in_call")) < publication_order.index(
        ("bridge", LocalBridgeEventType.ANSWERED))
    connection = lab.bridge.connection_for(session.call_id)
    assert connection.caller_leg is original.caller_leg
    assert connection.callee_leg is winner_leg and session.legs[winner_leg.leg_id] is winner_leg
    assert [leg for leg in session.legs.values() if leg.endpoint_id == "winner"] == [winner_leg]
    assert winner_leg.media_client_id == "winner-owner" and not winner_leg.closed
    assert next(resource for resource in session.resources
        if resource.name == "endpoint_claim:winner") is winner_claim
    if frames is not None:
        assert connection.callee_media is frames
    if previous_lease is not None:
        assert frames.lease is previous_lease and not previous_lease.released.is_set()
        assert frames.audio.get_nowait() == b"winner-queued-audio"
        assert frames.video.get_nowait() == b"winner-queued-video"
        assert frames.video_control.get_nowait() == "winner-queued-control"
    assert session.metadata["dest_endpoint_id"] == "winner"
    assert lab.bridge.acquire_media(session.call_id, "caller", "caller-owner") == caller
    winner = lab.bridge.acquire_media(session.call_id, "winner", "winner-owner")
    for endpoint, lease, peer, peer_lease, payload in (
        ("caller", caller, "winner", winner, b"\x3c\x00" * 480),
        ("winner", winner, "caller", caller, b"\x65\x00" * 480),
    ):
        lab.bridge.send_audio(session.call_id, endpoint, lease.token, payload)
        assert lab.bridge.receive_audio_nowait(session.call_id, peer, peer_lease.token) == payload
    lab.bridge.send_video(session.call_id, "caller", caller.token, b"caller-video")
    assert lab.bridge.receive_video_nowait(session.call_id, "winner", winner.token) == b"caller-video"
    assert lab.runtime.endpoints.require("callee").active_call_id == ""
