"""An outgoing SIP receiver retires only after local browser publication."""

import asyncio

import pytest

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
    actual_start = lab.bridge.start_call
    observed = []

    def fail_local_start(*args, **kwargs):
        if kwargs.get("call_id") != session.call_id:
            return actual_start(*args, **kwargs)
        # The synchronous stage withdrew inventory, but no CANCEL, queue or
        # socket lifetime can become irreversible before local publication.
        assert lab.calls.sip_client_for(wire_id) is None
        assert not original_leg.closed
        assert tuple(sock.fileno() for sock in sockets) == descriptors
        assert not any(request.method in {"CANCEL", "BYE"} for request in original_peer.requests)
        observed.append(failure)
        if failure == "after_publication":
            actual_start(*args, **kwargs)
            assert lab.bridge.require_call(session.call_id).callee_endpoint_id == "kitchen"
        raise RuntimeError("injected local browser publication failure")

    async def forward():
        task = await lab.calls.forward_call(call_id=session.call_id,
            destination="kitchen", on_failure="resume")
        return await task

    try:
        with monkeypatch.context() as fault:
            fault.setattr(lab.bridge, "start_call", fail_local_start)
            result = await forward()
        assert result.status == "failed_resumed", result
        assert result.reason == "injected local browser publication failure"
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
        await lab.calls.terminate_call_wait(session.call_id, reason="test_done")
    assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.get("used")


@pytest.mark.parametrize("failure", ["before_answer", "after_answer"])
async def test_local_browser_winner_failure_preserves_ringing_call_and_caller_lease(
    local_source_lab, monkeypatch, failure,
):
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
    original = lab.bridge._calls[session.call_id]
    original_media = lab.calls.resource_for(session.call_id, "softphone_media")
    original_claims = {endpoint.endpoint_id: endpoint.active_call_id
        for endpoint in lab.runtime.endpoints.endpoints}
    original_policy = (session.owner, session.state, dict(session.metadata), dict(session.endpoint_claims))
    actual_answer = lab.bridge.answer
    candidate_lease_events = []

    def fail_answer(*args, **kwargs):
        if failure == "after_answer":
            actual_answer(*args, **kwargs)
            candidate_lease_events.append(lab.bridge._calls[session.call_id].callee_media.lease.released)
            assert session.state == "in_call" and session.metadata["dest_endpoint_id"] == "winner"
        raise RuntimeError("injected local winner answer failure")

    with monkeypatch.context() as fault:
        fault.setattr(lab.bridge, "answer", fail_answer)
        with pytest.raises(RuntimeError, match="injected local winner answer failure"):
            source.connect_browser("winner", "winner-owner", send_video=True)
    assert lab.bridge._calls[session.call_id] is original
    assert lab.bridge.get_call(session.call_id) == snapshot
    assert not original.closed.is_set() and not original.caller_media.lease.released.is_set()
    assert all(event.is_set() for event in candidate_lease_events)
    assert not source.committed
    assert lab.calls.resource_for(session.call_id, "softphone_media") is original_media
    assert (session.owner, session.state, dict(session.metadata), dict(session.endpoint_claims)) == original_policy
    assert {endpoint.endpoint_id: endpoint.active_call_id
        for endpoint in lab.runtime.endpoints.endpoints} == original_claims
    assert lab.bridge.validate_media_lease(session.call_id, "caller", caller.token)

    source.connect_browser("winner", "winner-owner", send_video=True)
    assert source.committed and session.state == "in_call"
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
