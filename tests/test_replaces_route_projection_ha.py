"""Real Replaces handoff retains one route observer for its retained SIP leg."""

from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_for, legacy_intent_from


import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.test_automation_originate_ha import lab as lab
from tests.test_local_redirect_ha import _source
from tests.test_replaces_identity_ha import connect, reference, until

pytestmark = pytest.mark.ha


@pytest.fixture
async def replacement_route(lab, monkeypatch):
    from custom_components.voip_stack.ha.diagnostics import media_route
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection
    from custom_components.voip_stack.ha.directory import device_resolver
    from custom_components.voip_stack.ha.device import esphome_actions
    from custom_components.voip_stack.core import sdp

    hass, calls = lab.hass, lab.calls
    fmt = sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20)
    alternate = sdp.RtpPcmFormat(0, "PCMU", 8000, 1, 20)
    source_peer, source_audio = await _source(lab)
    source_peer.supported_send_rtp_formats = (fmt, alternate)
    source_peer.supported_recv_rtp_formats = (fmt, alternate)
    from .test_automation_originate_ha import refresh_shared_phone
    await refresh_shared_phone(lab, 1, capabilities=(
        b"v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\ns=PCMA phone\r\n"
        b"c=IN IP4 127.0.0.1\r\nt=0 0\r\nm=audio 0 RTP/AVP 8\r\n"
        b"a=rtpmap:8 PCMA/8000\r\na=ptime:20\r\na=sendrecv\r\n"
    ))
    destination = lab.phones[1]
    observer = None
    retained_identity = None

    def answer_g711():
        # The peer emits an actual SIP answer. Production admission and all
        # relay/decoder decisions remain active, with two source payloads.
        destination.payload_type = fmt.payload_type
        body = sdp.build_answer_directional("127.0.0.1", "127.0.0.1",
            destination.rtp_socket.getsockname()[1], fmt, fmt,
            recv_formats=(fmt,), send_formats=(fmt,)).encode()
        destination.respond(destination.last_request, destination.remote, 200, body)
        destination.answered.set()

    monkeypatch.setattr(destination, "answer", answer_g711)
    try:
        observer = await connect(lab, source_peer, "bedroom1")
        old = calls.get_session(source_peer.dialog_ids.call_id)
        assert old is not None and old.live and old.answer_committed
        replaces, previous = reference(lab, old)
        from custom_components.voip_stack.ha.sip.signaling import inbound_server
        server, _uri = inbound_server(lab.runtime, old.call_id)
        assert server.invite_for_call(old.call_id) is previous
        inbound_key = server.dialog_key(old.call_id)
        assert inbound_key is not None
        destination_id = calls.bridge_link_for(old.call_id)
        client = sip_calls.sip_client_for(calls, destination_id)
        relay = calls.resource_for(old.call_id, "relay")
        source_leg, destination_leg = old.legs[old.call_id], old.legs[destination_id]
        right_audio = relay.right_media
        assert client.dialog.send_format.wire_token() == fmt.wire_token()
        assert client.dialog.recv_format.wire_token() == fmt.wire_token()
        assert {fmt.wire_token(), alternate.wire_token()} <= {
            accepted.wire_token() for accepted in relay.left_media.contract.recv_formats}
        assert source_leg.media.audio is relay.left_media
        assert destination_leg.media.audio is right_audio
        watcher = destination_leg.driver.lifetime_task
        assert calls.task_for(old.call_id, destination_leg.driver.lifetime_name) is watcher
        assert watcher is not None and not watcher.done()
        retained_identity = (destination_leg.media, right_audio, right_audio.receiver,
            right_audio.encoder, right_audio.sender, right_audio.stream.rtp_socket,
            right_audio.stream.rtcp_socket, right_audio.stream.lease)
        releases = []
        acquire = server.acquire_replacement_dialog

        async def observe_acquisition(key):
            acquired = await acquire(key)
            assert acquired is not None
            actual_invite, release = acquired

            def observe_release():
                releases.append(True)
                release()

            return actual_invite, observe_release

        monkeypatch.setattr(server, "acquire_replacement_dialog", observe_acquisition)
        devices = [{"device_id": endpoint.device_id}
            for endpoint in lab.runtime.endpoints.endpoints if endpoint.device_id]
        sink = AsyncMock()
        monkeypatch.setattr(device_resolver, "get_resolver", lambda _hass: SimpleNamespace(
            list_devices=AsyncMock(return_value=devices)))
        monkeypatch.setattr(esphome_actions, "async_call_action", sink)
        monkeypatch.setattr(esphome_actions, "has_action", lambda *_args: True)
        media_route.publish_media_route(hass, old.call_id, relay.media_route)
        await queued_route_callbacks(hass)
        old_callback = relay.on_media_route_changed
        assert callable(old_callback)
        # Invoke the admitted replacement boundary directly to inject a
        # deterministic commit fault; its previous UAS owner and tags are real.
        invite = replace(previous, call_id="replacement-office-wire", replaces=replaces)
        yield SimpleNamespace(calls=calls, old=old, client=client, relay=relay, invite=invite,
            sink=sink, old_callback=old_callback, releases=releases, fmt=fmt, alternate=alternate,
            watcher=watcher, source_audio=source_audio, retained_identity=retained_identity,
            source_leg=source_leg, destination_leg=destination_leg, source_token=old.token,
            retained_wire_id=destination_id, server=server, inbound_key=inbound_key,
            sequence=0, hass=hass, destination_audio=destination.rtp_socket,
            destination_phone=destination)
    finally:
        for session in tuple(calls.sessions.values()):
            await calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(calls.terminate_call_wait, "test_done"))
        await source_peer.close()
        if observer is not None:
            if not observer.done():
                observer.cancel()
            await asyncio.gather(observer, return_exceptions=True)
        source_audio.close()
        if retained_identity is not None:
            assert all(sock.fileno() == -1 for sock in retained_identity[-3:-1])
            assert retained_identity[-1].released


async def queued_route_callbacks(hass):
    """Drain prior callbacks without joining the live SIP dialog watcher."""
    ready = asyncio.Event()
    hass.loop.call_soon(ready.set)
    await ready.wait()


async def assert_route_from_rtp(lab, relay, fmt):
    """Select the real forwarding/conversion path through a received packet."""
    from custom_components.voip_stack.core import rtp

    sequence = lab.sequence
    lab.sequence += 1
    payload = bytes([0xD5 if fmt.encoding == "PCMA" else 0xFF]) * 160
    packet = rtp.build_packet(rtp.RtpPacket(payload_type=fmt.payload_type,
        sequence=sequence, timestamp=160 * sequence, ssrc=1234, payload=payload))
    before = relay.left_rx_packets
    await lab.hass.loop.sock_sendto(lab.source_audio, packet, ("127.0.0.1", relay.left_port))
    async with asyncio.timeout(2):
        while relay.left_rx_packets == before:
            await asyncio.sleep(0)
    # The route describes both directions. Observe a real reverse packet
    # before claiming that both independently negotiated legs relay bytes.
    reverse_payload = bytes(range(160))
    reverse = rtp.build_packet(rtp.RtpPacket(payload_type=lab.fmt.payload_type,
        sequence=sequence, timestamp=160 * sequence, ssrc=4321, payload=reverse_payload))
    reverse_before = relay.right_rx_packets
    await lab.hass.loop.sock_sendto(lab.destination_audio, reverse, ("127.0.0.1", relay.right_port))
    async with asyncio.timeout(2):
        while relay.right_rx_packets == reverse_before:
            await asyncio.sleep(0)
    if fmt is lab.fmt:
        async with asyncio.timeout(2):
            while rtp.parse_packet(await lab.hass.loop.sock_recv(lab.source_audio, 4096)).payload != reverse_payload:
                await asyncio.sleep(0)
            while rtp.parse_packet((await lab.destination_phone.audio.get())[0]).payload != payload:
                await asyncio.sleep(0)
        assert relay.left_to_right_passthrough and relay.right_to_left_passthrough
    await queued_route_callbacks(lab.hass)
    assert relay.media_route == ("ha_transcoding" if fmt is lab.alternate else "direct")
    assert lab.old.metadata["committed_media_route"] == relay.media_route


def retained_identity(lab, relay):
    media = relay.right_media
    return (lab.calls.get_leg_media(lab.old.call_id, lab.retained_wire_id), media,
        media.receiver, media.encoder, media.sender, media.stream.rtp_socket,
        media.stream.rtcp_socket, media.stream.lease)


async def test_replaces_rebinds_exact_successor_and_retained_wire_call_id(hass, replacement_route):
    from custom_components.voip_stack.ha.sip.replaces import prepare_replacement
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent

    lab = replacement_route
    result = await prepare_replacement(hass, lab.invite, "127.0.0.1")
    assert result.status == 200
    await result.commit()
    await queued_route_callbacks(hass)
    successor = lab.calls.get_session(lab.old.call_id)
    assert successor is lab.old and successor.owns(lab.source_token) and successor.answer_committed
    assert lab.calls.get_session(lab.invite.call_id) is None
    assert lab.calls.resolve_session_id(lab.invite.call_id) == successor.call_id
    assert successor.legs[lab.invite.call_id].sip_call_id == lab.invite.call_id
    assert successor.legs[lab.retained_wire_id] is lab.destination_leg
    relay = lab.calls.resource_for(successor.call_id, "relay")
    assert relay is not lab.relay and lab.relay._stop_requested
    retained = relay.right_media
    assert retained_identity(lab, relay) == lab.retained_identity
    assert not retained.closed and not retained.stream.lease.released
    assert relay.on_media_route_changed is not lab.old_callback
    callback = relay.on_media_route_changed
    assert callable(callback)
    await until(lambda: lab.source_leg.closed)
    assert lab.old.call_id in successor.retired_signaling_ids
    assert lab.source_leg.media.audio.closed
    assert successor.termination_intent is None and not successor.terminated.is_set()
    assert lab.releases == [True]
    assert successor.metadata["committed_media_route"] == relay.media_route
    assert "esp_media_routes" not in successor.metadata
    lab.sink.reset_mock()
    await assert_route_from_rtp(lab, relay, lab.fmt)
    lab.old_callback("ha_transcoding")
    await queued_route_callbacks(hass)
    lab.sink.assert_not_awaited()
    assert successor.metadata["committed_media_route"] == "direct"

    # Actual RTP inputs switch the production relay's payload relay/converter
    # decision; no test replaces the route callback or media state machine.
    for fmt in (lab.fmt, lab.alternate, lab.fmt):
        await assert_route_from_rtp(lab, relay, fmt)
        assert relay.on_media_route_changed is callback
    lab.sink.assert_not_awaited()
    assert lab.client.dialog_ids.call_id == lab.retained_wire_id
    await successor.terminate(legacy_intent_from(TerminationIntent, "test_done"))
    assert successor.terminated.is_set()
    assert relay.on_media_route_changed is None
    callback("ha_transcoding")
    assert not successor.tasks
    assert not lab.calls.sessions and not lab.calls.endpoint_claims_snapshot()


async def test_replaces_route_binding_rolls_back_with_handoff(hass, replacement_route, monkeypatch):
    from custom_components.voip_stack.pbx.call.activity import CallActivityKind
    from custom_components.voip_stack.ha.sip.replaces import prepare_replacement

    lab = replacement_route
    legs = dict(lab.old.legs)
    resources = tuple(lab.old.resources)
    claims = lab.calls.endpoint_claims_snapshot()
    metadata = dict(lab.old.metadata)
    retirements = lab.old.retired_signaling_ids
    left, right = lab.relay.left_media, lab.relay.right_media
    attachments = (left.attachment, right.attachment,
        left.stream.attachment, right.stream.attachment)
    sockets = tuple((stream.rtp_socket.fileno(), stream.rtcp_socket.fileno())
        for stream in (left.stream, right.stream))
    record = lab.old.record_activity
    candidates = []
    def fail_after_install(kind, **facts):
        record(kind, **facts)
        if kind is CallActivityKind.TRANSFERRED:
            candidate = lab.calls.resource_for(lab.old.call_id, "relay")
            assert candidate is not lab.relay
            candidates.append(candidate)
            raise RuntimeError("injected projection handoff failure")
    # The publisher reads committed state. Fail the transfer's final activity
    # after installing the replacement but before its batch can notify observers.
    monkeypatch.setattr(lab.old, "record_activity", fail_after_install)
    result = await prepare_replacement(hass, lab.invite, "127.0.0.1")
    assert result.status == 200
    with pytest.raises(RuntimeError, match="injected projection"):
        await result.commit()
    await result.rollback()
    assert lab.calls.get_session(lab.old.call_id) is lab.old
    assert lab.old.owns(lab.source_token) and not lab.watcher.done()
    assert lab.old.termination_intent is None and not lab.source_leg.closed
    assert lab.old.legs == legs
    assert len(lab.old.resources) == len(resources)
    assert all(current is previous for current, previous in zip(lab.old.resources, resources, strict=True))
    assert lab.old.metadata == metadata
    assert lab.old.retired_signaling_ids == retirements
    assert lab.calls.resource_for(lab.old.call_id, "relay") is lab.relay
    assert sip_calls.sip_client_for(lab.calls, lab.client.dialog_ids.call_id) is lab.client
    assert lab.relay.on_media_route_changed is lab.old_callback
    assert lab.calls.get_session(lab.invite.call_id) is None
    assert lab.calls.resolve_session_id(lab.invite.call_id) == lab.invite.call_id
    assert lab.server.dialog_key(lab.old.call_id) == lab.inbound_key
    assert retained_identity(lab, lab.relay) == lab.retained_identity
    assert (left.attachment, right.attachment, left.stream.attachment, right.stream.attachment) == attachments
    assert tuple((stream.rtp_socket.fileno(), stream.rtcp_socket.fileno())
        for stream in (left.stream, right.stream)) == sockets
    assert not left.closed and not right.closed and not lab.relay._stop_requested
    assert not right.stream.lease.released
    assert len(candidates) == 1 and candidates[0].on_media_route_changed is None
    monkeypatch.setattr(lab.old, "record_activity", record)
    before = lab.sink.await_count
    for fmt in (lab.fmt, lab.alternate, lab.fmt):
        await assert_route_from_rtp(lab, lab.relay, fmt)
        assert lab.relay.on_media_route_changed is lab.old_callback
    assert lab.sink.await_count == before == 0
    assert lab.old.metadata["committed_media_route"] == "direct"
    assert lab.calls.endpoint_claims_snapshot() == claims


async def test_replaces_suppresses_queued_old_route_and_stale_generation(hass, replacement_route):
    from custom_components.voip_stack.ha.diagnostics import media_route
    from custom_components.voip_stack.ha.presentation import call_projection as call_projection
    from custom_components.voip_stack.ha.sip.replaces import prepare_replacement
    from custom_components.voip_stack.pbx.call.termination import TerminationIntent
    from .permanent_media_support import make_memory_relay, close_relay

    lab = replacement_route
    lab.sink.reset_mock()
    await assert_route_from_rtp(lab, lab.relay, lab.fmt)
    result = await prepare_replacement(hass, lab.invite, "127.0.0.1")
    try:
        assert result.status == 200
        await result.commit()
        successor = lab.calls.get_session(lab.old.call_id)
        assert successor is lab.old and successor.owns(lab.source_token)
        assert lab.calls.get_session(lab.invite.call_id) is None
        assert lab.calls.resolve_session_id(lab.invite.call_id) == successor.call_id
        successor_relay = lab.calls.resource_for(successor.call_id, "relay")
        await assert_route_from_rtp(lab, successor_relay, lab.fmt)
        hass.loop.call_soon(lab.old_callback, "ha_transcoding")
        await queued_route_callbacks(hass)
        assert successor.live and successor.termination_intent is None
        lab.sink.assert_not_awaited()
        assert retained_identity(lab, successor_relay) == lab.retained_identity
        assert successor.metadata["committed_media_route"] == successor_relay.media_route == "direct"
        assert lab.client.dialog_ids.call_id == lab.retained_wire_id
        stale_callback = successor_relay.on_media_route_changed
        old_generation = successor.generation
        await successor.terminate(legacy_intent_from(TerminationIntent, "test_done"))
        assert successor.terminated.is_set() and lab.calls.get_session(successor.call_id) is None
        reused = lab.calls.upsert(successor.call_id, state="in_call", owner="bridge",
            source_endpoint_id="local-origin", dest_endpoint_id="bedroom1")
        fresh = make_memory_relay(left=lab.relay.left, right=lab.relay.right, left_port=43000, right_port=43002)
        lab.calls.attach_relay(reused.call_id, fresh)
        assert reused is not successor and reused.generation > old_generation
        assert not reused.owns(lab.source_token)
        media_route.publish_media_route(hass, reused.call_id, fresh.media_route)
        await queued_route_callbacks(hass)
        current_callback = fresh.on_media_route_changed
        before = lab.sink.await_count
        stale_callback("ha_transcoding")
        lab.old_callback("ha_transcoding")
        await queued_route_callbacks(hass)
        assert fresh.on_media_route_changed is current_callback
        assert lab.sink.await_count == before
        assert reused.metadata["committed_media_route"] == fresh.media_route
        await reused.terminate(legacy_intent_from(TerminationIntent, "test_done"))
        assert fresh.on_media_route_changed is None
        await close_relay(fresh)
        assert not lab.calls.sessions and not lab.calls.endpoint_claims_snapshot()
    finally:
        lab.sink.assert_not_awaited()
