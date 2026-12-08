"""Initial caller ranking reaches the common connector and the SIP answer."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat, HA_TRUNK_AUDIO_FORMATS
from custom_components.voip_stack.ha.composition.driver_composition import compose_leg_drivers
from custom_components.voip_stack.drivers.sip import calls as sip_calls
from custom_components.voip_stack.drivers.sip.audio_contract import audio_contract_from_negotiated
from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
from custom_components.voip_stack.pbx.runtime.registry import CallRegistry
from custom_components.voip_stack.pbx.call.session import SessionHandoff
from custom_components.voip_stack.drivers.sip.bridge_contract import dialog_rtp_peer
from custom_components.voip_stack.drivers.sip.sip_endpoint import SipEndpointManager
from custom_components.voip_stack.drivers.sip.sip_listener import SipInviteResult, SipUdpEndpoint, SipUdpServer

from .permanent_media_support import attach_runtime, make_audio_leg
from .sip_peer_sockets import bind_media_pair
from custom_components.voip_stack.core.media.capability import AnswerOrder, MediaCompatibility
from . import test_sip_protocol as protocol


pytestmark = [pytest.mark.ha, pytest.mark.usefixtures("socket_enabled")]


@asynccontextmanager
async def caller_offer(*, pcm=True, reliable=False):
    # Fault witnesses use a real native PCM contract that can change from8k
    # to48k before its description is sent. No codec preference is inferred.
    async with _caller_offer(pcm=pcm, reliable=reliable, local_order=True) as call:
        yield call


@asynccontextmanager
async def _caller_offer(*, pcm=False, reliable=False, local_order=False, pcma_only=False):
    calls = CallRegistry(allow_dark_sessions=True)
    hass = SimpleNamespace(data={}, loop=asyncio.get_running_loop(),
        bus=SimpleNamespace(async_fire=lambda *_args, **_kwargs: None),
        config=SimpleNamespace(location_name="HA"),
        async_create_task=lambda coro, **_: asyncio.create_task(coro))
    runtime = attach_runtime(hass, calls)
    runtime.transport_config["advertise_host"] = "127.0.0.1"
    runtime.transport_config["rtp_port"] = 40000
    sent = []
    caller_pair, target_pair = bind_media_pair(), bind_media_pair()
    for sock in (*caller_pair, *target_pair):
        sock.setblocking(False)

    async def incoming(invite):
        session = calls.upsert(invite.call_id, owner="router", state="ringing", callee="Destination")
        calls.set_pending_invite(session.call_id, invite)
        calls.observe_leg(session.call_id, invite.call_id, kind=LegKind.SIP, role="caller", state="ringing")
        session.legs[invite.call_id].driver.bind_incoming_contract(invite)
        return SipInviteResult(180, "Ringing", defer_final=True, media_contract=invite)

    settings = dict(local_ip="127.0.0.1", local_rtp_port=41000,
        supported_formats=list(HA_TRUNK_AUDIO_FORMATS), on_invite=incoming)
    if local_order:
        settings["invite_authorizer"] = lambda _request, initial, _address, _transport: replace(
            initial, audio_compatibility=MediaCompatibility(answer_order=AnswerOrder.LOCAL))
    if pcm:
        settings.update(supported_send_formats=[AudioFormat(8000, frame_ms=20),
            AudioFormat(8000, frame_ms=10), AudioFormat(48000, frame_ms=10)],
            supported_recv_formats=[AudioFormat(8000, frame_ms=20)])
    manager = SipEndpointManager(host="127.0.0.1", port=5060, **settings)
    server = SipUdpServer(host="127.0.0.1", port=5060, **settings)
    endpoint = SipUdpEndpoint(local_sip_port=5060, **settings,
        send_override=lambda raw, _address: not sent.append(sip.parse_message(raw)))
    server.endpoint = endpoint
    manager.udp_server = server
    runtime.services.adopt("udp_listener", manager)
    compose_leg_drivers(hass, runtime)
    body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Caller\r\n"
        "c=IN IP4 127.0.0.2\r\nt=0 0\r\nm=audio 45000 RTP/AVP 9 8 0\r\n"
        "a=rtpmap:9 G722/8000\r\na=rtpmap:8 PCMA/8000\r\na=rtpmap:0 PCMU/8000\r\n"
        "a=ptime:20\r\na=sendrecv\r\n")
    if pcm:
        body = ("v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Caller\r\n"
            "c=IN IP4 127.0.0.2\r\nt=0 0\r\nm=audio 45000 RTP/AVP 96 97 98\r\n"
            "a=rtpmap:96 L16/48000/1\r\na=rtpmap:97 L16/16000/1\r\na=rtpmap:98 L16/8000/1\r\n"
            "a=ptime:10\r\na=maxptime:10\r\na=sendrecv\r\n")
    if pcma_only:
        body = body.replace("RTP/AVP 9 8 0", "RTP/AVP 8")
        body = body.replace("a=rtpmap:9 G722/8000\r\n", "").replace("a=rtpmap:0 PCMU/8000\r\n", "")
    body = body.replace("127.0.0.2", "127.0.0.1").replace("45000", str(caller_pair[0].getsockname()[1]))
    request = sip.build_request("INVITE", "sip:destination@127.0.0.1", [
        ("Via", "SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bK-ranking"),
        ("From", "<sip:caller@127.0.0.2>;tag=caller"),
        ("To", "<sip:destination@127.0.0.1>"), ("Call-ID", "ranked-caller"),
        ("CSeq", "1 INVITE"), ("Contact", "<sip:caller@127.0.0.2:5060>"),
        ("Content-Type", "application/sdp"), *([("Supported", "100rel")] if reliable else [])], body.encode())
    await endpoint._handle_datagram(request, ("127.0.0.2", 5060))
    session = calls.get_session("ranked-caller")
    assert session is not None and endpoint.pending_invites[session.call_id].status == 180
    source_driver = session.legs[session.call_id].driver
    source = await source_driver.acquire_source()
    if local_order:
        assert source.invite.audio_compatibility.answer_order is AnswerOrder.LOCAL
    assert source.invite.send_format.encoding == source.invite.recv_format.encoding == ("L16" if pcm else "PCMA" if pcma_only else "G722")
    client, dialog, _packets, _format = protocol.SipProtocolBugFixAsyncTest._confirmed_audio_client()
    target_format = (sdp.RtpPcmFormat(110, "L16", 48000, 1, 10) if pcm
        else sdp.RtpPcmFormat(8, "PCMA", 8000, 1, 20))
    dialog = replace(dialog, send_format=target_format, recv_format=target_format,
        send_formats=(target_format,), recv_formats=(target_format,),
        remote_rtp_host="127.0.0.1", remote_rtp_port=target_pair[0].getsockname()[1])
    audio = make_audio_leg(dialog_rtp_peer(dialog), contract=audio_contract_from_negotiated(dialog))
    client.dialog = replace(dialog, local_rtp_port=audio.local_port)
    client.local_rtp_port, client.audio_media = audio.local_port, audio
    sip_calls.attach_sip_client(calls, session.call_id, dialog.call_id, client, role="callee", state="in_call")
    calls.attach_leg_media(session.call_id, dialog.call_id, "audio", audio)
    target_driver = session.legs[dialog.call_id].driver
    try:
        yield SimpleNamespace(hass=hass, calls=calls, session=session, endpoint=endpoint,
            source=source, source_driver=source_driver, target_driver=target_driver, sent=sent,
            client=client, target_audio=audio, caller_socket=caller_pair[0], target_socket=target_pair[0])
    finally:
        endpoint.cancel_request_tasks()
        await endpoint.wait_closed()
        client.dialog = None
        client.transport = None
        await calls.shutdown()
        await client.close()
        for sock in (*caller_pair, *target_pair):
            sock.close()


@pytest.mark.parametrize("pcm", [False, True])
async def test_common_connector_preserves_peer_transmit_preference_and_independent_receiver(pcm):
    # Exercise the production default directly, without the LOCAL fixture adapter.
    async with _caller_offer(pcm=pcm) as call:
        previous = call.source.audio_leg.contract
        prepared = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)
        try:
            selected = prepared.backend.invite
            expected_send = ("L16", 48000, 10) if pcm else ("G722", 8000, 20)
            expected_receive = ("L16", 8000, 20) if pcm else ("G722", 8000, 20)
            assert (selected.send_format.encoding, selected.send_format.sample_rate,
                selected.send_format.frame_ms) == expected_send
            assert (selected.recv_format.encoding, selected.recv_format.sample_rate,
                selected.recv_format.frame_ms) == expected_receive
            assert call.source.audio_leg.contract is previous
            prepared.commit(connected_party="Destination")
            await prepared.complete()
            assert call.source.audio_leg.contract.send_format == selected.send_format
            assert call.source.audio_leg.contract.recv_format == selected.recv_format
            final = next(item for item in reversed(call.sent) if item.status_code == 200)
            first = sdp.offered_pcm_formats(final.body)[0]
            assert (first.encoding, first.sample_rate, first.frame_ms) == expected_receive
            assert prepared.receipt.current
        finally:
            await prepared.rollback()


@pytest.mark.parametrize("described", [False, True])
async def test_common_connector_ranks_only_a_caller_without_transmitted_sdp(described):
    async with caller_offer() as call:
        source, audio = call.source, call.source.audio_leg
        previous = audio.contract
        if described:
            answer = call.source_driver.source_answer_sdp()
            assert call.endpoint.send_final_response(call.session.call_id, 183, "Session Progress",
                answer_sdp=answer, media_contract=source.invite)
            assert next(item for item in reversed(call.sent) if item.status_code == 183).body
        prepared = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)
        try:
            expected = "L16"
            expected_rate = 8000 if described else 48000
            assert prepared.backend.invite.send_format.encoding == expected
            assert prepared.backend.invite.send_format.sample_rate == expected_rate
            assert prepared.backend.invite.recv_format.encoding == expected
            assert audio.contract is previous, "Preparation cannot publish its proposed codecs"
            prepared.commit(connected_party="Destination")
            await prepared.complete()
            assert audio.contract.send_format.encoding == audio.contract.recv_format.encoding == expected
            final = next(item for item in reversed(call.sent) if item.status_code == 200)
            assert sdp.parse_sdp(final.body)["media_port"] == audio.local_port
            assert call.endpoint.active_dialogs[call.session.call_id].invite.send_format.encoding == expected
            assert prepared.receipt.current
        finally:
            await prepared.rollback()



@pytest.mark.parametrize("failure", ["owner", "flush", "outer"])
@pytest.mark.parametrize("reliable", [False, True])
async def test_untransmitted_ranking_restores_exact_permanent_media_after_failed_publication(monkeypatch, failure, reliable):
    async with caller_offer(reliable=reliable) as call:
        audio = call.source.audio_leg
        await audio.start()
        prior_consumer = audio.prepare_consumer("initial consumer", on_pcm=lambda *_: None,
            pcm_format=audio.input_format, native_pcm=True).commit()
        native_pending = call.endpoint.pending_invites[call.session.call_id]
        if reliable:
            assert call.endpoint.send_final_response(call.session.call_id, 183, "Session Progress",
                answer_sdp=call.source_driver.source_answer_sdp(), media_contract=call.source.invite)
        queued = call.endpoint._reliable_provisionals.get(call.session.call_id)
        previous_response = native_pending.media_contract, native_pending.answer_sdp, queued.deferred_progress if queued else None
        audio.queue_pcm(bytes(audio.input_format.nominal_frame_bytes), audio.input_format)
        previous = (audio.contract, audio.receiver, audio.encoder, audio.dtmf_decoder,
            audio.media_generation, audio.stream.media_generation,
            audio.tx_converter, audio.tx_frames, audio.tx_inputs, audio.tx_native_duration,
            audio._initial_packets, audio._initial_packet_bytes, audio._initial_packet_ms)
        transport = (audio.stream.rtp_transport, audio.stream.rtcp_transport,
            audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())
        sender = audio.sender, audio.sender.sequence, audio.sender.timestamp, audio.sender.ssrc, audio.sender.clock_rate
        original_invite = call.calls.artifact_for(call.session.call_id, "pending_invite")
        original_control = call.session.control
        observed = []
        audio.observe_revision(lambda: observed.append(audio.contract))
        prepared = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)

        def fail(*_args):
            raise RuntimeError("initial audio publication failed")

        flush = prepared.backend.connection.flush
        if failure == "flush":
            def failing_flush():
                flush()
                fail()
            monkeypatch.setattr(prepared.backend.connection, "flush", failing_flush)
        try:
            assert prepared.backend.invite.send_format.encoding == "L16"
            assert prepared.backend.invite.send_format.sample_rate == 48000
            with pytest.raises(RuntimeError, match="initial audio publication failed"):
                with SessionHandoff(call.calls, call.session):
                    prepared.commit(connected_party="Destination", publish=fail if failure == "owner" else None)
                    if failure == "outer":
                        fail()
            assert not prepared.committed and prepared.receipt is None
            assert previous == (audio.contract, audio.receiver, audio.encoder, audio.dtmf_decoder,
                audio.media_generation, audio.stream.media_generation,
                audio.tx_converter, audio.tx_frames, audio.tx_inputs, audio.tx_native_duration,
                audio._initial_packets, audio._initial_packet_bytes, audio._initial_packet_ms)
            assert transport == (audio.stream.rtp_transport, audio.stream.rtcp_transport,
                audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno())
            assert sender == (audio.sender, audio.sender.sequence, audio.sender.timestamp,
                audio.sender.ssrc, audio.sender.clock_rate)
            assert audio.attachment is prior_consumer and prior_consumer.current and not observed
            assert call.session.control is original_control
            assert call.calls.artifact_for(call.session.call_id, "pending_invite") is original_invite
            assert call.source_driver.media_source().invite is original_invite
            assert call.source_driver._incoming_contract is original_invite
            assert not call.calls.resource_for(call.session.call_id, "relay")
            assert previous_response == (native_pending.media_contract, native_pending.answer_sdp,
                queued.deferred_progress if queued else None)
            assert not any(item.body for item in call.sent)
        finally:
            await prepared.rollback()
        retry = await prepare_participant_connection(call.session, call.source_driver, call.target_driver)
        retry.commit(connected_party="Destination")
        await retry.complete()
        if reliable:
            await prack(call, next(item for item in call.sent if item.status_code == 180), 2)
            progress = next(item for item in call.sent if item.status_code == 183)
            assert sdp.offered_pcm_formats(progress.body)[0].encoding == "L16"
            await prack(call, progress, 3)
        assert retry.receipt.current and audio.contract.send_format.encoding == "L16"
        assert len(observed) == 1



async def test_transmitted_description_revokes_a_prepared_ranking():
    async with caller_offer() as call:
        audio = call.source.audio_leg
        previous = audio.contract
        prepared = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)
        assert prepared.backend.invite.send_format.encoding == "L16"
        assert prepared.backend.invite.send_format.sample_rate == 48000
        try:
            assert call.endpoint.send_final_response(call.session.call_id, 183, "Session Progress",
                answer_sdp=call.source_driver.source_answer_sdp(), media_contract=call.source.invite)
            with pytest.raises(RuntimeError, match="description was transmitted"):
                prepared.commit()
            assert audio.contract is previous and not call.session.answer_committed
        finally:
            await prepared.rollback()
        retained = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)
        try:
            assert retained.backend.invite.send_format.encoding == "L16"
            assert retained.backend.invite.send_format.sample_rate == 8000
        finally:
            await retained.rollback()



async def test_common_connector_ranks_the_free_caller_rate_without_retiming_its_receiver():
    async with caller_offer(pcm=True) as call:
        audio = call.source.audio_leg
        initial = call.source.invite
        assert (initial.send_format.sample_rate, initial.send_format.frame_ms) == (8000, 10)
        assert (initial.recv_format.sample_rate, initial.recv_format.frame_ms) == (8000, 20)
        prepared = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)
        try:
            selected = prepared.backend.invite
            assert (selected.send_format.sample_rate, selected.send_format.frame_ms) == (48000, 10)
            assert selected.recv_format is initial.recv_format
            assert selected.local_send_capabilities is initial.local_send_capabilities
            assert selected.local_recv_capabilities is initial.local_recv_capabilities
            prepared.commit(connected_party="Destination")
            await prepared.complete()
            assert audio.contract.send_format == selected.send_format
            assert audio.contract.recv_format is initial.recv_format
            final = next(item for item in reversed(call.sent) if item.status_code == 200)
            described = sdp.offered_pcm_formats(final.body)
            assert (described[0].payload_type, described[0].sample_rate) == (98, 8000)
            assert next(fmt for fmt in described if fmt.payload_type == 96).sample_rate == 48000
            assert sdp.parse_sdp(final.body)["ptime"] == 20
        finally:
            await prepared.rollback()


async def test_ranked_permanent_source_forwards_actual_pcma_in_both_directions():
    async with _caller_offer(pcma_only=True) as call:
        audio = call.source.audio_leg
        await audio.start()
        identity = audio, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(), audio.sender
        prepared = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)
        prepared.commit(connected_party="Destination")
        await prepared.complete()
        loop = asyncio.get_running_loop()
        for index, (peer, source, receiver, expected_port) in enumerate((
                (call.caller_socket, audio, call.target_socket, call.target_audio.local_port),
                (call.target_socket, call.target_audio, call.caller_socket, audio.local_port)), 1):
            payload = bytes((0xD5, 0x55) if index == 1 else (0xDA, 0x5A)) * 80
            packet = rtp.RtpPacket(8, 1, 0, index, payload)
            await loop.sock_sendto(peer, rtp.build_packet(packet), ("127.0.0.1", source.local_port))
            async with asyncio.timeout(1):
                while True:
                    raw, address = await loop.sock_recvfrom(receiver, 4096)
                    if raw[0] >> 6 == 2:
                        break
            received = rtp.parse_packet(raw)
            assert received.payload_type == 8 and received.payload == payload
            assert address[1] == expected_port
        assert identity == (audio, audio.stream.rtp_socket.fileno(), audio.stream.rtcp_socket.fileno(), audio.sender)
        assert prepared.receipt.current


async def test_failed_sdp_transmission_does_not_freeze_the_caller(monkeypatch):
    async with caller_offer() as call:
        with monkeypatch.context() as failed_transport:
            failed_transport.setattr(call.endpoint, "_send_response_bytes", lambda *_: False)
            assert not call.endpoint.send_final_response(call.session.call_id, 183, "Session Progress",
                answer_sdp=call.source_driver.source_answer_sdp(), media_contract=call.source.invite)
        assert not call.endpoint.pending_invites[call.session.call_id].sent_sdp
        prepared = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)
        try:
            assert prepared.backend.invite.send_format.encoding == "L16"
            assert prepared.backend.invite.send_format.sample_rate == 48000
            prepared.commit(connected_party="Destination")
            await prepared.complete()
            final = next(item for item in reversed(call.sent) if item.status_code == 200)
            assert sdp.offered_pcm_formats(final.body)[0].encoding == "L16"
        finally:
            await prepared.rollback()



async def prack(call, provisional, sequence):
    raw = sip.build_request("PRACK", sip.contact_target_uri(provisional), [
        ("Via", f"SIP/2.0/UDP 127.0.0.2:5060;branch=z9hG4bK-prack-{sequence}"),
        ("From", provisional.header("From")), ("To", provisional.header("To")),
        ("Call-ID", call.session.call_id), ("CSeq", f"{sequence} PRACK"),
        ("RAck", provisional.header("RSeq") + " 1 INVITE")])
    await call.endpoint._handle_datagram(raw, ("127.0.0.2", 5060))
    assert any(item.status_code == 200 and item.header("CSeq") == f"{sequence} PRACK" for item in call.sent)


async def test_queued_reliable_sdp_follows_committed_ranking_before_it_reaches_the_wire():
    async with caller_offer(reliable=True) as call:
        ringing = next(item for item in call.sent if item.status_code == 180)
        assert ringing.header("RSeq") and not ringing.body
        assert call.endpoint.send_final_response(call.session.call_id, 183, "Session Progress",
            answer_sdp=call.source_driver.source_answer_sdp(), media_contract=call.source.invite)
        assert not any(item.body for item in call.sent)
        prepared = await prepare_participant_connection(call.session,
            call.source_driver, call.target_driver)
        try:
            assert prepared.backend.invite.send_format.encoding == "L16"
            assert prepared.backend.invite.send_format.sample_rate == 48000
            prepared.commit(connected_party="Destination")
            await prack(call, ringing, 2)
            progress = next(item for item in reversed(call.sent) if item.status_code == 183)
            assert sdp.offered_pcm_formats(progress.body)[0].encoding == "L16"
            await prepared.complete()
            await prack(call, progress, 3)
            final = next(item for item in reversed(call.sent) if item.status_code == 200 and item.header("CSeq") == "1 INVITE")
            assert sdp.offered_pcm_formats(final.body) == sdp.offered_pcm_formats(progress.body)
            assert call.endpoint.active_dialogs[call.session.call_id].invite.send_format.encoding == "L16"
        finally:
            await prepared.rollback()
