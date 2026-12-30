"""RFC 3891 keeps C1 while actual UDP offers replace only its participants.

The REFER grant is explicitly controlled here. Production listeners, digest
authentication, INVITE/Replaces, ACK/BYE and RTP sockets remain real. The
separate independent-phone suite exercises complete peer-driven REFER usages.
"""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from custom_components.voip_stack.drivers.sip import calls as sip_calls


from tests.terminal_test_inputs import legacy_intent_for


import asyncio
import socket
import struct
from dataclasses import replace
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import ServiceValidationError

from custom_components.voip_stack.ha.sip.replaces import prepare_replacement
from custom_components.voip_stack.ha.sip.replaces import prepare_replacement_grant
from custom_components.voip_stack.ha.configuration.const import CALL_EVENT, SIP_DTMF_EVENT
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.core.sip_transfer import SipReplaces, SipReferTarget
from custom_components.voip_stack.ha.sip.endpoint_termination import EndpointTerminationHandler
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient, SipDatagramQueueProtocol
from .test_automation_originate_ha import PHONE_PASSWORD, assert_call_resources_released, lab as lab
from .test_local_redirect_ha import _source

pytestmark = pytest.mark.ha


async def until(predicate):
    async with asyncio.timeout(4):
        while not predicate():
            await asyncio.sleep(.005)


async def client_for(lab, username, password):
    audio = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    audio.bind(("127.0.0.2", 0))
    audio.setblocking(False)
    client = SipCallClient(local_ip="127.0.0.2", local_name=username,
        local_uri_user=username, username=username, password=password,
        local_sip_port=0, local_rtp_port=audio.getsockname()[1],
        supported_formats=[AudioFormat(16000, frame_ms=20)])
    client.transport, client.protocol = await lab.hass.loop.create_datagram_endpoint(
        lambda: SipDatagramQueueProtocol(client.queue), local_addr=("127.0.0.2", 0))
    client.local_sip_port = client.transport.get_extra_info("sockname")[1]
    return client, audio


async def connect(lab, client, destination, replaces=None):
    if replaces is not None:
        compose = client._build_pending_invite
        def invite_with_replaces():
            message = sip.parse_message(compose())
            return sip.build_request(message.method, message.uri,
                [(key, value) for key, value in message.headers if key.casefold() != "content-length"]
                + [("Replaces", str(replaces))], message.body)
        client._build_pending_invite = invite_with_replaces
    result = await client.invite(target=destination, remote_host="127.0.0.1",
        remote_sip_port=lab.runtime.transport_config["sip_port"], timeout=3)
    if result == "ringing":
        result = await client.wait_for_final(timeout=3)
    assert result == "in_call"
    return asyncio.create_task(client.wait_for_dialog_termination())


def reference(lab, session):
    manager = _integration_services(lab.hass).get("udp_listener")
    dialog = next(endpoint.active_dialogs[session.call_id]
        for endpoint in manager._dialog_endpoints() if session.call_id in endpoint.active_dialogs)
    return SipReplaces(session.call_id, dialog.to_tag,
        sip.extract_tag(dialog.request.header("From"))), dialog.invite


async def pcm(lab, source, source_socket, target, *, ssrc):
    """Both directions must carry recognizable fresh samples after the cutover."""
    while not target.audio.empty():
        target.audio.get_nowait()
    dialog = source.dialog
    for sequence in range(3):
        packet = rtp.RtpPacket(dialog.send_format.payload_type, sequence, sequence * 320,
            ssrc, struct.pack("!320h", *([2100] * 320)))
        await lab.hass.loop.sock_sendto(source_socket, rtp.build_packet(packet),
            (dialog.remote_rtp_host, dialog.remote_rtp_port))
    raw, _time = await asyncio.wait_for(target.audio.get(), 3)
    assert set(struct.unpack("!320h", rtp.parse_packet(raw).payload)) == {2100}
    from custom_components.voip_stack.core import sdp
    port = sdp.parse_sdp(target.last_request.body)["media_port"]
    packet = rtp.RtpPacket(target.payload_type, 0, 0, ssrc + 1,
        struct.pack("!320h", *([3100] * 320)))
    await lab.hass.loop.sock_sendto(target.rtp_socket, rtp.build_packet(packet),
        ("127.0.0.1", port))
    raw = await asyncio.wait_for(lab.hass.loop.sock_recv(source_socket, 4096), 3)
    assert set(struct.unpack("!320h", rtp.parse_packet(raw).payload)) == {3100}


@pytest.fixture
async def conversations(lab):
    original_peer, original_audio = await _source(lab)
    consultation_peer, consultation_audio = await client_for(lab, "bedroom0", PHONE_PASSWORD)
    replacement_peer, replacement_audio = await client_for(lab, "local-origin", "fixture-source-password")
    peers = [original_peer, consultation_peer, replacement_peer]
    observers, gates, events = [], [], []
    remove = lab.hass.bus.async_listen(CALL_EVENT, lambda event: events.append(dict(event.data)))
    try:
        observers.append(await connect(lab, original_peer, "bedroom0"))
        original = lab.calls.get_session(original_peer.dialog_ids.call_id)
        assert original.live and original.answer_committed
        observers.append(await connect(lab, consultation_peer, "bedroom1"))
        consultation = lab.calls.get_session(consultation_peer.dialog_ids.call_id)
        assert consultation.live and consultation.answer_committed
        # A wire 200 may precede the core's accepted-offer publication. Capture
        # rollback baselines only after both established conversations settle.
        await until(lambda: original.policy.ringing_target is None
            and consultation.policy.ringing_target is None)
        assert set(lab.calls.sessions) == {original.call_id, consultation.call_id}
        yield SimpleNamespace(lab=lab, original=original, consultation=consultation,
            original_peer=original_peer, consultation_peer=consultation_peer,
            replacement_peer=replacement_peer, replacement_audio=replacement_audio,
            original_audio=original_audio, consultation_audio=consultation_audio,
            observers=observers, gates=gates, events=events)
    finally:
        remove()
        for gate in gates:
            gate.set()
        for session in tuple(lab.calls.sessions.values()):
            await lab.calls.terminate_call_wait(session.call_id, intent=legacy_intent_for(lab.calls.terminate_call_wait, "test_done"))
        for peer in peers:
            await peer.close()
        for observer in observers:
            if not observer.done():
                observer.cancel()
        await asyncio.gather(*observers, return_exceptions=True)
        for audio in (original_audio, consultation_audio, replacement_audio):
            audio.close()


def authorize(state):
    lab, original, consultation = state.lab, state.original, state.consultation
    reference_key, previous = reference(lab, consultation)
    referrer = sip_calls.sip_client_for(lab.calls, lab.calls.bridge_link_for(original.call_id))
    grant = prepare_replacement_grant(lab.runtime, original.call_id,
        SipReferTarget("sip:bedroom1@127.0.0.1", reference_key), referrer)
    return grant, reference_key, previous, referrer


async def test_replaces_retains_original_identity_media_and_stale_control_is_harmless(conversations):
    state, lab = conversations, conversations.lab
    original, consultation = state.original, state.consultation
    original_token, origin = original.token, original.routing_origin
    grant, key, _previous, referrer = authorize(state)
    finished_refer = asyncio.Event()
    state.gates.append(finished_refer)
    transaction = asyncio.create_task(finished_refer.wait())
    state.observers.append(transaction)
    referrer._incoming_refer_task = transaction
    destination_id = lab.calls.bridge_link_for(consultation.call_id)
    retained = consultation.legs[destination_id]
    audio = retained.media.audio
    identity = (audio, audio.sender, audio.receiver, audio.encoder, audio.stream.rtp_transport,
        audio.stream.rtcp_transport, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())
    old_legs = tuple(original.legs.values())
    historical_loser = lab.calls.add_leg(original.call_id, "failed-group-candidate",
        kind=LegKind.SIP, role="callee", state="cancelled")
    assert historical_loser.closed
    state.observers.append(await connect(lab, state.replacement_peer, "bedroom1", key))
    wire_id = state.replacement_peer.dialog_ids.call_id
    await until(lambda: consultation.absorbed_into_call_id == original.call_id)
    assert lab.calls.get_session(original.call_id) is original and original.token == original_token
    assert original.routing_origin == origin
    assert lab.calls.get_session(wire_id) is None and lab.calls.resolve_session_id(wire_id) == original.call_id
    assert original.absorbed_call_ids == (consultation.call_id,)
    assert all(not leg.closed for leg in old_legs), "The final REFER NOTIFY still owns retired dialogs"
    assert original.legs[destination_id] is retained
    assert original.legs[historical_loser.leg_id] is historical_loser and historical_loser.closed
    assert (retained.media.audio, audio.sender, audio.receiver, audio.encoder, audio.stream.rtp_transport,
        audio.stream.rtcp_transport, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno()) == identity
    assert set(original.endpoint_claims) == {"local-origin", "bedroom1"}
    await pcm(lab, state.replacement_peer, state.replacement_audio, lab.phones[1], ssrc=2000)
    assert consultation.live and all(not leg.closed for leg in old_legs)
    for retired in old_legs:
        await EndpointTerminationHandler(lab.hass).handle(retired.sip_call_id, "remote_hangup")
    assert original.live and grant.original is original
    with pytest.raises(ServiceValidationError):
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-bedroom0", "call_id": consultation.call_id,
        }, blocking=True)
    assert original.live
    finished_refer.set()
    await asyncio.wait_for(consultation.terminated.wait(), 4)
    await until(lambda: all(leg.closed for leg in old_legs))
    assert set(lab.calls.sessions) == {original.call_id}
    assert not lab.runtime.endpoints.require("bedroom0").active_call_id
    assert lab.calls.control_session(consultation.call_id) is None
    # Session termination does not join the HA event observer's Executor job.
    await until(lambda: any(event.get("call_id") == consultation.call_id and event.get("reason") == "forwarded"
                           and event.get("absorbed_into_call_id") == original.call_id for event in state.events))
    assert any(event.get("call_id") == consultation.call_id and event.get("reason") == "forwarded"
               and event.get("absorbed_into_call_id") == original.call_id for event in state.events)
    assert not any(event.get("call_id") == original.call_id
                   and event.get("type") in {"ended", "failed", "missed"} for event in state.events)
    await state.replacement_peer.terminate(timeout=1)
    await asyncio.wait_for(original.terminated.wait(), 4)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("failure", ["relationships", "flush", "publication", "cancel_cleanup", "candidate_reuse"])
async def test_failed_replaces_never_ends_or_changes_existing_calls(conversations, monkeypatch, failure):
    state, lab = conversations, conversations.lab
    original, consultation = state.original, state.consultation
    grant, key, previous, _referrer = authorize(state)
    incoming = replace(previous, call_id="unpublished-replacement", replaces=key,
        caller="local-origin", identified_source_endpoint_id="local-origin")
    before = tuple((session, session.token, dict(session.legs), dict(session.metadata),
        lab.calls.resource_for(session.call_id, "relay")) for session in (original, consultation))
    claims, ports = lab.calls.endpoint_claims_snapshot(), set(lab.runtime.rtp_port_pool.snapshot().used_ports)
    result = await prepare_replacement(lab.hass, incoming, "127.0.0.1")
    assert result.status == 200 and result.validate is not None
    assert set(lab.calls.sessions) == {original.call_id, consultation.call_id}
    candidate = original.legs[incoming.call_id]
    assert lab.calls.resolve_session_id(incoming.call_id) == incoming.call_id
    # A pending transaction's CANCEL cannot use the established call's identity.
    await EndpointTerminationHandler(lab.hass).handle(incoming.call_id, "cancelled")
    assert original.live and consultation.live
    if failure in {"relationships", "flush", "publication"}:
        def fail(*_args, **_kwargs):
            raise RuntimeError("injected replacement publication failure")
        with monkeypatch.context() as inject:
            if failure == "relationships":
                native = original.relate_calls
                def relate(**kwargs):
                    native(**kwargs)
                    fail()
                inject.setattr(original, "relate_calls", relate)
            elif failure == "flush":
                from custom_components.voip_stack.pbx.bridge.media_leg import MediaConnection
                inject.setattr(MediaConnection, "flush", fail)
            else:
                native = lab.calls._state_snapshot
                def snapshot(session):
                    if session is consultation and session.absorbed_into_call_id:
                        fail()
                    return native(session)
                inject.setattr(lab.calls, "_state_snapshot", snapshot)
            with pytest.raises(RuntimeError, match="injected replacement publication"):
                await result.commit()
        await result.rollback()
    elif failure == "cancel_cleanup":
        entered, release = asyncio.Event(), asyncio.Event()
        async def close(_reason):
            entered.set()
            await release.wait()
        candidate.closer = close
        task = asyncio.create_task(result.rollback())
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        assert not candidate._close_task.cancelling()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        lab.calls.remove_leg(original.call_id, incoming.call_id)
        await candidate.close("test_reuse")
        lab.calls.observe_leg(original.call_id, incoming.call_id, kind=LegKind.SIP, role="replacement", state="connecting",
            generation=original.generation)
        successor = original.legs[incoming.call_id]
        await result.rollback()
        assert original.legs[incoming.call_id] is successor and not successor.closed
        await lab.calls.close_leg(original.call_id, incoming.call_id, reason="test_done")
    await result.rollback()
    assert not grant.current() and candidate.closed
    assert lab.calls.endpoint_claims_snapshot() == claims and lab.runtime.rtp_port_pool.snapshot().used_ports == ports
    for session, token, legs, metadata, relay in before:
        assert lab.calls.get_session(session.call_id) is session and session.owns(token)
        assert session.legs == legs
        assert dict(session.metadata) == metadata
        assert not session.retired_signaling_ids and not session.absorbed_call_ids
        assert not session.absorbed_into_call_id and not relay._stop_requested
        assert lab.calls.resource_for(session.call_id, "relay") is relay and relay.connected
    await pcm(lab, state.original_peer, state.original_audio, lab.phones[0], ssrc=3000)
    await pcm(lab, state.consultation_peer, state.consultation_audio, lab.phones[1], ssrc=4000)


async def test_same_user_replaces_retains_one_call_without_self_absorption(conversations):
    state, lab, original = conversations, conversations.lab, conversations.original
    await state.consultation_peer.terminate(timeout=1)
    await asyncio.wait_for(state.consultation.terminated.wait(), 3)
    key, _previous = reference(lab, original)
    destination_id = lab.calls.bridge_link_for(original.call_id)
    destination = original.legs[destination_id]
    token = original.token
    state.observers.append(await connect(lab, state.replacement_peer, "bedroom0", key))
    wire = state.replacement_peer.dialog_ids.call_id
    await until(lambda: original.call_id in original.retired_signaling_ids)
    assert set(lab.calls.sessions) == {original.call_id} and original.owns(token)
    assert lab.calls.resolve_session_id(wire) == original.call_id
    assert original.legs[destination_id] is destination
    assert not original.absorbed_call_ids and not original.absorbed_into_call_id
    await pcm(lab, state.replacement_peer, state.replacement_audio, lab.phones[0], ssrc=5000)
    await state.replacement_peer.terminate(timeout=1)
    await asyncio.wait_for(original.terminated.wait(), 4)
    assert_call_resources_released(lab)


@pytest.mark.parametrize("telephone_events", [True, False])
async def test_public_controls_and_remote_hold_follow_current_uas_wire(
    conversations, monkeypatch, telephone_events,
):
    from homeassistant.core import callback
    from custom_components.voip_stack.ha.composition.native_services import register_native_services
    from custom_components.voip_stack.core.media.local_offer import LocalOfferStatus
    from custom_components.voip_stack.core.dtmf import RtpDtmfDecoder
    from custom_components.voip_stack.ha.sip.signaling import inbound_sip_dialog

    state, lab, original = conversations, conversations.lab, conversations.original
    peer = state.replacement_peer
    if not telephone_events:
        prepare_offer = peer._prepare_initial_offer

        def audio_only_offer(**options):
            prepare_offer(**options)
            excluded = {str(fmt.payload_type) for fmt in sdp.offered_dtmf_formats(peer._pending_invite_body)}
            lines = []
            for line in peer._local_sdp_body.splitlines():
                if line.startswith("m=audio "):
                    parts = line.split()
                    line = " ".join(parts[:3] + [part for part in parts[3:] if part not in excluded])
                if any(line.startswith((f"a=rtpmap:{pt} ", f"a=fmtp:{pt} ")) for pt in excluded):
                    continue
                lines.append(line)
            peer._local_sdp_body = "\r\n".join(lines) + "\r\n"
            peer._pending_invite_body = peer._local_sdp_body.encode()

        monkeypatch.setattr(peer, "_prepare_initial_offer", audio_only_offer)
    grant, key, _previous, referrer = authorize(state)
    finished_refer = asyncio.Event()
    state.gates.append(finished_refer)
    transaction = asyncio.create_task(finished_refer.wait())
    state.observers.append(transaction)
    referrer._incoming_refer_task = transaction
    original_key, previous_original = reference(lab, original)
    state.observers.append(await connect(lab, peer, "bedroom1", key))
    wire = peer.dialog_ids.call_id
    await until(lambda: state.consultation.absorbed_into_call_id == original.call_id)
    server, selected_wire, _uri = inbound_sip_dialog(lab.runtime, original.call_id)
    assert selected_wire == wire and wire != original.call_id
    assert server.invite_for_call(original.call_id) is not None, "Final REFER still owns the old UAS"
    stale = await prepare_replacement(lab.hass, replace(previous_original,
        call_id="attempt-on-retired-wire", replaces=original_key,
        identified_source_endpoint_id="local-origin"), "127.0.0.1")
    assert stale.status == 481 and original.live and not original.legs.get("attempt-on-retired-wire")
    assert grant.original is original

    old_digits, current_digits, events = [], [], []
    state.original_peer.on_info_dtmf = lambda digit, _duration: old_digits.append(digit)
    peer.on_info_dtmf = lambda digit, _duration: current_digits.append(digit)
    @callback
    def record_digit(event):
        events.append(dict(event.data))

    remove = lab.hass.bus.async_listen(SIP_DTMF_EVENT, record_digit)
    destination = lab.phones[1]
    receive = destination.datagram_received

    def receive_info(raw, address):
        message = sip.parse_message(raw)
        if message.method == "INFO":
            destination.requests.append(message)
            destination.respond(message, address, 200)
        else:
            receive(raw, address)

    monkeypatch.setattr(destination, "datagram_received", receive_info)
    try:
        await register_native_services(lab.hass)
        response = await lab.hass.services.async_call("voip_stack", "send_dtmf", {
            "device_id": "device-bedroom1", "call_id": original.call_id,
            "digits": "5", "duration_ms": 80,
        }, blocking=True, return_response=True)
        assert response == {"call_id": original.call_id, "generation": original.generation,
                            "digits": "5", "sent": 1}
        if telephone_events:
            decoder, digits, final = RtpDtmfDecoder(peer.dialog.recv_dtmf_formats), [], []
            async with asyncio.timeout(3):
                while len(final) < 3:
                    raw = await lab.hass.loop.sock_recv(state.replacement_audio, 4096)
                    packet = rtp.parse_packet(raw)
                    if packet.payload_type != peer.dialog.dtmf_payload_type:
                        continue
                    if digit := decoder.decode(raw):
                        digits.append(digit)
                    if packet.payload[1] & 128:
                        final.append(packet)
            assert digits == ["5"] and not current_digits
        else:
            assert not peer.dialog.recv_dtmf_formats
            assert current_digits == ["5"]
        assert not old_digits
        assert await peer.send_dtmf_info("7", duration_ms=80)
        await until(lambda: any(message.method == "INFO" and b"Signal=7" in message.body
                                for message in destination.requests))
        assert any(event.get("call_id") == original.call_id and event.get("digit") == "7"
                   and event.get("source_leg") == "caller" for event in events)
        event_count = len(events)
        assert await state.original_peer.send_dtmf_info("8", duration_ms=80)
        await asyncio.sleep(.02)
        assert len(events) == event_count and "8" not in current_digits

        audio = original.legs[wire].media.audio
        owner = (audio, audio.sender, audio.receiver, audio.stream.rtp_transport, audio.stream.rtp_socket.fileno())
        for direction, local_direction in (("sendonly", "recvonly"), ("sendrecv", "sendrecv")):
            previous = peer.dialog
            offer = previous.local_sdp_body.replace(f"a={previous.local_audio_direction}\r\n",
                                                    f"a={direction}\r\n")
            outcome = await peer.async_prepare_local_offer(local_video_rtp_port=0, video_formats=(),
                session_refresh=True, offer_template=offer, expected_dialog=previous, timeout=3)
            assert outcome.status is LocalOfferStatus.ACCEPTED, outcome
            assert peer.commit_prepared_reinvite(previous, outcome.candidate)
            await until(lambda: server.invite_for_call(wire).remote_audio_direction == direction)
            assert server.invite_for_call(wire).local_audio_direction == local_direction
            assert (audio, audio.sender, audio.receiver, audio.stream.rtp_transport,
                    audio.stream.rtp_socket.fileno()) == owner
            assert original.live and original.answer_committed
        await pcm(lab, peer, state.replacement_audio, destination, ssrc=6000)
        finished_refer.set()
        await asyncio.wait_for(state.consultation.terminated.wait(), 4)
        await lab.hass.services.async_call("voip_stack", "hangup", {
            "device_id": "device-bedroom1", "call_id": original.call_id,
        }, blocking=True)
        await asyncio.wait_for(original.terminated.wait(), 4)
        await until(lambda: peer.dialog is None)
        assert_call_resources_released(lab)
    finally:
        remove()
