"""Immediate peer RTP is retained by one existing bridge socket owner."""

from custom_components.voip_stack.pbx.call.phases import LegKind
from custom_components.voip_stack.core.media import sockets as media_sockets

from custom_components.voip_stack.ha.runtime.entry import integration_services as _integration_services


from tests.terminal_test_inputs import legacy_intent_from
import asyncio
from dataclasses import replace
from fractions import Fraction
import re
import socket
import struct

import pytest
from custom_components.voip_stack.core import rtp, sdp, sip
from custom_components.voip_stack.core.audio_format import AudioFormat
from custom_components.voip_stack.pbx.call.termination import TerminationIntent
from custom_components.voip_stack.drivers.sip.sip_client import SipCallClient
from custom_components.voip_stack.drivers.sip.sip_udp_io import SipDatagramQueueProtocol
from tests.test_trunk_calls_ha import lab as lab, sip_test_account, trunks as trunks
from tests.test_automation_call import application as application
from tests.support.rtp_samples import receive_l16_samples

pytestmark = pytest.mark.ha

@pytest.mark.timeout(45)
@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("finish", ["terminate", "ack-timeout"])
async def test_initial_delayed_offer_is_bound_before_sdp_without_decoders(trunks, monkeypatch, finish):
    """The UAS's first SDP is already public before an ACK chooses the route."""
    from custom_components.voip_stack.core.media.rtp_audio_receiver import RtpAudioReceiver

    lab = trunks
    signal = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    signal.bind(("127.0.0.2", 0))
    signal.setblocking(False)
    media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    media.bind(("127.0.0.2", 0))
    media.setblocking(False)
    media.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_RECVERR", 11), 1)
    call_id = f"reservation-delayed-{signal.getsockname()[1]}"
    decoders = []
    original_init = RtpAudioReceiver.__init__

    def initialize(decoder, *args, **kwargs):
        decoders.append(decoder)
        original_init(decoder, *args, **kwargs)

    monkeypatch.setattr(RtpAudioReceiver, "__init__", initialize)
    from custom_components.voip_stack.core.sip_auth import build_digest_authorization

    account = sip_test_account(lab, "bedroom1")
    target = ("127.0.0.1", lab.runtime.transport_config["sip_port"])
    uri = f"sip:bedroom0@127.0.0.1:{target[1]}"

    def request(method, sequence, *, to="", authorization=""):
        headers = [
            ("Via", f"SIP/2.0/UDP 127.0.0.2:{signal.getsockname()[1]};branch=z9hG4bKdelayed{sequence}"),
            ("From", f"<sip:{account.username}@127.0.0.2>;tag=caller"),
            ("To", to or "<sip:bedroom0@127.0.0.1>"), ("Call-ID", call_id),
            ("CSeq", f"{sequence} {method}"), ("Max-Forwards", "70"),
            ("Contact", f"<sip:{account.username}@127.0.0.2:{signal.getsockname()[1]}>"),
        ]
        if authorization:
            headers.append(("Authorization", authorization))
        return sip.build_request(method, uri, headers)

    try:
        await lab.hass.loop.sock_sendto(signal, request("INVITE", 1), target)
        async with asyncio.timeout(3):
            denied = sip.parse_message(await lab.hass.loop.sock_recv(signal, 16384))
        assert denied.status_code == 401 and not decoders and not lab.runtime.rtp_port_pool.snapshot().used_ports
        await lab.hass.loop.sock_sendto(signal, request("ACK", 1, to=denied.header("To")), target)
        digest = build_digest_authorization(challenge_header=denied.header("WWW-Authenticate"),
            username=account.username, password=account.password, method="INVITE", uri=uri)
        await lab.hass.loop.sock_sendto(signal, request("INVITE", 2, authorization=digest), target)
        async with asyncio.timeout(3):
            while True:
                response = sip.parse_message(await lab.hass.loop.sock_recv(signal, 16384))
                if response.status_code == 200:
                    break
        assert not decoders, "No media decoder may start before the delayed ACK answer"
        assert lab.calls.resource_for(call_id, "relay") is None
        participant = lab.calls.get_session(call_id).legs[call_id]
        assert participant.sip_call_id == call_id
        assert participant.driver.current() and participant.media is None
        port = int(re.search(rb"m=audio (\d+)", response.body)[1])
        # This authenticated INVITE has no SDP and a different source socket
        # from the other registered phone on the account. Its first offer is
        # the automatic baseline, regardless of the sibling's L16 capabilities.
        from custom_components.voip_stack.core.codec_policy import available_audio_codecs

        mappings = sdp.offered_pcm_formats(response.body)
        installed = set(available_audio_codecs())
        assert [fmt.encoding for fmt in mappings] == [
            name for name in ("OPUS", "G722", "PCMA", "PCMU") if name in installed
        ]
        payload_type = next(fmt.payload_type for fmt in mappings if fmt.encoding == "PCMA")
        raw = rtp.build_packet(rtp.RtpPacket(payload_type, 617, 1000, 0x10203040, b"\xd5" * 160))
        await lab.hass.loop.sock_sendto(media, raw, ("127.0.0.1", port))
        await asyncio.sleep(0)
        try:
            error = media.recvmsg(4096, 4096, socket.MSG_ERRQUEUE | socket.MSG_DONTWAIT)
        except BlockingIOError:
            error = None
        assert error is None, "Delayed SDP port generated ICMP before the ACK answer"
        reservation = lab.calls.artifacts_for(call_id).delayed_offer_ports
        assert reservation._audio_sockets is not None, "Delayed SDP published an unbound numeric reservation"
        first = reservation._audio_sockets[0]
        assert first.getsockname()[1] == port
        assert first.recv(4096, socket.MSG_PEEK) == raw
        if finish == "ack-timeout":
            async with asyncio.timeout(35):
                while lab.calls.get_session(call_id) is not None:
                    await asyncio.sleep(0.02)
            assert first.fileno() < 0 and not decoders
            assert not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        barrier = lab.calls.request_termination(call_id, legacy_intent_from(TerminationIntent, "test_done"))
        if barrier is not None:
            await barrier
        signal.close()
        media.close()
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_both_preanswer_leg_packets_survive_transport_adoption(trunks):
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer
    from .permanent_media_support import make_reserved_relay, close_relay

    lab = trunks
    reservation = reserve_rtp_ports(lab.hass)
    reservation.bind_audio_sockets()
    sockets = tuple(reservation.audio_socket(port) for port in reservation.ports)
    fds = tuple(sock.fileno() for sock in sockets)
    left, right = [socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)]
    for peer, host in [(left, "127.0.0.2"), (right, "127.0.0.3")]:
        peer.bind((host, 0))
        peer.setblocking(False)
    fmt = AudioFormat(16000, frame_ms=20)
    relay = make_reserved_relay(lab.hass, reservation,
        RtpPeer("127.0.0.2", left.getsockname()[1], 96, fmt),
        RtpPeer("127.0.0.3", right.getsockname()[1], 97, fmt))
    first_left = struct.pack("!320h", *([1234] * 320))
    first_right = struct.pack("!320h", *([-2345] * 320))
    try:
        for peer, port, pt, payload in [(left, relay.left_port, 96, first_left), (right, relay.right_port, 97, first_right)]:
            peer.sendto(rtp.build_packet(rtp.RtpPacket(pt, 617, 1000, pt, payload)), ("127.0.0.1", port))
        reservation.release()
        await relay.start()
        assert tuple(t.get_extra_info("socket").fileno() for t in (relay.left_transport, relay.right_transport)) == fds
        async with asyncio.timeout(1):
            returned_left, returned_right = await asyncio.gather(
                lab.hass.loop.sock_recv(left, 4096), lab.hass.loop.sock_recv(right, 4096))
        assert rtp.parse_packet(returned_left).payload == first_right
        assert rtp.parse_packet(returned_right).payload == first_left
        assert relay.forwarded == 2 and relay.dropped == 0
    finally:
        await close_relay(relay)
        reservation.release()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports
        left.close()
        right.close()


async def test_local_receiver_keeps_source_fd_and_new_destination_keeps_queued_first_packet(application, monkeypatch):
    from custom_components.voip_stack.drivers.sip import media_stream
    from custom_components.voip_stack.ha.media.media_connections import PreparedMediaConnection
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports

    app, registry, caller, released = application
    owner = reserve_rtp_ports(app.hass)
    owner.bind_audio_sockets()
    source, spare = (owner.audio_socket(port) for port in owner.ports)
    source_fd = source.fileno()
    first_payload = struct.pack("!320h", *([2345] * 320))
    first = rtp.build_packet(rtp.RtpPacket(96, 511, 640, 123, first_payload))
    seen, arrived = [], asyncio.Event()
    original = media_stream._MediaProtocol.datagram_received

    def receive(protocol, raw, address):
        original(protocol, raw, address)
        if raw == first:
            seen.append(raw)
            arrived.set()

    monkeypatch.setattr(media_stream._MediaProtocol, "datagram_received", receive)
    picker = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    picker.bind(("127.0.0.1", 0))
    picker.setblocking(False)
    handoff = None
    try:
        caller.sendto(first, ("127.0.0.1", owner.ports[0]))
        await app.answer()
        media = app.media
        await asyncio.wait_for(arrived.wait(), 2)
        assert seen == [first] and media.counters["rtp_rx"] == 1
        assert media.transport.get_extra_info("socket").fileno() == source_fd
        assert owner.released and owner._audio_sockets is None
        assert spare.fileno() == -1, "An application has no phantom second SIP peer"
        source_leg = media.audio_leg
        source_identity = (source_leg, source_leg.stream.lease, media.transport,
            source_leg.receiver, source_leg.encoder, source_leg.sender)
        second_payload = struct.pack("!320h", *([-3456] * 320))
        second = rtp.build_packet(rtp.RtpPacket(96, 512, 960, 456, second_payload))
        destination = replace(app.invite, call_id="automation-picker",
            remote_rtp_port=picker.getsockname()[1])
        handoff = await PreparedMediaConnection.prepare(media, destination)
        right = handoff.relay.right_media
        right_fd = right.stream.rtp_socket.fileno()
        assert right.stream.rtp_socket is not spare and right_fd != source_fd
        assert not handoff.relay.connected and source_leg.attachment.owner is media
        picker.sendto(second, ("127.0.0.1", right.local_port))
        async with asyncio.timeout(2):
            while right.counters["rtp_rx"] != 1:
                await asyncio.sleep(0)
        assert not handoff.relay.connected
        relay = handoff.commit()
        assert (source_leg, source_leg.stream.lease, media.transport,
            source_leg.receiver, source_leg.encoder, source_leg.sender) == source_identity
        assert relay.right_transport.get_extra_info("socket").fileno() == right_fd
        assert relay.left_transport.get_extra_info("socket").fileno() == source_fd
        async with asyncio.timeout(2):
            while True:
                returned = rtp.parse_packet(await asyncio.get_running_loop().sock_recv(caller, 4096))
                if returned.payload == second_payload:
                    break
        assert relay.right_rx_packets == 1
        await relay.stop()
        await media.stop()
        owner.release()
        assert source_leg.stream.rtp_socket.fileno() == source_fd
    finally:
        if handoff is not None:
            await handoff.relay.stop()
        await registry.shutdown()
        owner.release()
        picker.close()
    assert released == [owner.ports[0]]
    assert source.fileno() == -1 and right.stream.rtp_socket.fileno() == -1


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("finish", ["digit", "cancel"])
async def test_reserved_dtmf_input_keeps_the_permanent_socket_for_its_next_consumer(trunks, finish):
    from types import SimpleNamespace
    from custom_components.voip_stack.ha.media.media_ports import acquire_audio_leg
    from custom_components.voip_stack.pbx.call.dtmf import DigitPolicy, DtmfSource
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    from custom_components.voip_stack.drivers.sip.sip_rtp_bridge import RtpPeer, peer_audio_contract

    lab = trunks
    owner = reserve_rtp_ports(lab.hass)
    owner.bind_audio_sockets()
    port = owner.ports[0]
    borrowed = owner.audio_socket(port)
    fd = borrowed.fileno()
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.2", 0))
    contract = peer_audio_contract(RtpPeer("127.0.0.2", peer.getsockname()[1], 96,
        AudioFormat(16000, frame_ms=20), dtmf_payload_type=101), call_id="reserved-input")
    audio = acquire_audio_leg(lab.hass, contract, port, reservation=owner)
    session = lab.calls.upsert("reserved-input", state="ringing")
    application = SimpleNamespace(session=session)
    session.control.bind_application(application)
    acquisition = session.dtmf_input.acquire(application, source=DtmfSource.CALLER)
    def receive(report):
        if report.first:
            session.dtmf_input.feed(report.digit, source=DtmfSource.CALLER, application=application)
    attached = audio.prepare_consumer(application, on_dtmf=receive).commit()
    task = asyncio.create_task(acquisition.collect(DigitPolicy(maximum=1, total_timeout=1)))
    try:
        owner.release()
        await audio.start()
        assert audio.transport.get_extra_info("socket").fileno() == fd
        if finish == "digit":
            raw = rtp.build_packet(rtp.RtpPacket(101, 12, 160, 123, bytes([5, 0x8A, 0, 160])))
            peer.sendto(raw, ("127.0.0.1", port))
            assert (await asyncio.wait_for(task, 2)).digits == "5"
        else:
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        acquisition.close()
        attached.detach()
        assert borrowed.fileno() == fd
        assert audio.transport.get_extra_info("socket").fileno() == fd
        queue = asyncio.Queue()
        audio.prepare_consumer(object(), on_dtmf=lambda report: queue.put_nowait(report.digit)
            if report.first else None).commit()
        raw = rtp.build_packet(rtp.RtpPacket(101, 13, 320, 123, bytes([6, 0x8A, 0, 160])))
        peer.sendto(raw, ("127.0.0.1", port))
        assert await asyncio.wait_for(queue.get(), 1) == "6"
        assert queue.empty() and session.dtmf_input.active is None
        assert audio.transport.get_extra_info("socket").fileno() == fd
    finally:
        acquisition.close()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await audio.close()
        await lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        owner.release()
        peer.close()
        assert not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
async def test_browser_receiver_adopts_reserved_fd_and_first_packet(trunks, monkeypatch, hass_admin_user):
    from types import SimpleNamespace
    from custom_components.voip_stack.core.media import audio_ws
    from custom_components.voip_stack.ha.media.document import prepare_document_endpoint
    from custom_components.voip_stack.ha.media.media_ports import reserve_rtp_ports
    from custom_components.voip_stack.pbx.bridge.connection import prepare_participant_connection
    from custom_components.voip_stack.pbx.account.phone_endpoint import PhoneEndpoint
    from custom_components.voip_stack.drivers.sip.sip_listener import SipInvite
    from .native_document_test_inputs import register_documents
    from .test_retained_browser_video_handoff_ha import attach_recipient_audio

    lab = trunks
    owner = reserve_rtp_ports(lab.hass)
    owner.bind_audio_sockets()
    source = owner.audio_socket(owner.ports[0])
    fd = source.fileno()
    peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    peer.bind(("127.0.0.2", 0))
    fmt = sdp.RtpPcmFormat(96, "L16", 16000, 1, 20)
    invite = SipInvite(
        source_host="127.0.0.2",
        source_port=5060,
        request_uri=sip.SipUri("reservation-browser", "127.0.0.1", 5060),
        caller_uri=sip.SipUri("reserved-source", "127.0.0.2", 5060),
        target="reservation-browser",
        caller="Reserved source",
        call_id="browser-reserved",
        cseq="1 INVITE",
        remote_sdp=(f"v=0\r\nc=IN IP4 127.0.0.2\r\n"
            f"m=audio {peer.getsockname()[1]} RTP/AVP 96\r\n"
            "a=rtpmap:96 L16/16000/1\r\na=ptime:20\r\n").encode(),
        send_format=fmt,
        recv_format=fmt,
        remote_rtp_host="127.0.0.2",
        remote_rtp_port=peer.getsockname()[1],
        initial_response_sent=True,
    )
    endpoint = PhoneEndpoint(endpoint_id="reservation-browser", name="Reservation browser",
        username="reservation-browser", device_id="reservation-browser-device",
        kind="browser", availability="available", capabilities=frozenset({"audio", "dtmf"}))
    document_id = "reserved-browser-owner"
    await register_documents(lab, [endpoint], hass_admin_user, [document_id])
    with lab.calls.state_operation():
        call = lab.calls.upsert(invite.call_id, state="connecting", owner="router")
        lab.calls.observe_leg(call.call_id, call.call_id, kind=LegKind.SIP, role="caller", state="in_call",
            sip_call_id=invite.call_id, generation=call.generation)
        lab.calls.set_pending_invite(call.call_id, invite)
        lab.calls.attach_media(call.call_id, {
            "invite": invite,
            "final_response_sent": True,
            "local_rtp_port": owner.ports[0],
            "rtp_reservation": owner,
        }, provisional=True)
    source_leg = call.legs[call.call_id]
    source_driver = source_leg.driver
    prepared = prepare_document_endpoint(lab.hass, call, endpoint.endpoint_id, document_id)
    raw = rtp.build_packet(rtp.RtpPacket(96, 718, 640, 99, struct.pack("!320h", *([3456] * 320))))
    peer.sendto(raw, ("127.0.0.1", owner.ports[0]))
    assert source.recv(4096, socket.MSG_PEEK) == raw
    adopted = []
    original_create = lab.hass.loop.create_datagram_endpoint

    async def create(*args, **kwargs):
        if kwargs.get("sock") is source:
            adopted.append(source.fileno())
        return await original_create(*args, **kwargs)

    monkeypatch.setattr(lab.hass.loop, "create_datagram_endpoint", create)
    tasks = []
    connection = None

    async def connect():
        nonlocal connection
        await prepared.wait_ready()
        connection = await prepare_participant_connection(
            call, source_driver, prepared.leg.driver)
        connection.commit(publish=lambda _relay: prepared.adopt_connection(connection.receipt))
        await connection.complete()

    command = asyncio.create_task(connect())
    try:
        session, browser = await attach_recipient_audio(
            SimpleNamespace(lab=lab, call_id=invite.call_id, tasks=tasks), endpoint,
            client_id=document_id, ready=False, command=command)
        assert session.frame_audio is prepared.audio
        assert lab.runtime.rtp_port_pool.snapshot().used_ports == set(owner.ports)
        assert not command.done() and not adopted
        assert source.recv(4096, socket.MSG_PEEK) == raw
        browser.send_ready()
        await asyncio.wait_for(command, 2)
        assert prepared.committed and connection.receipt.current
        owner.release()
        assert call.legs[source_leg.leg_id] is source_leg and source_leg.driver is source_driver
        assert source_leg.media.audio.stream.rtp_socket is source
        # Playback retains the SIP quantum at the card's native 48 kHz clock.
        frame = audio_ws.decode_audio_frame(await asyncio.wait_for(browser.audio.get(), 2))
        assert len(frame) == 960 * 2
        samples = struct.unpack("<960h", frame)
        assert all(abs(value - 3456) <= 3 for value in samples[64:])
        assert adopted == [fd] and owner.audio_socket(owner.ports[0]) is None
        assert source_leg.media.audio.counters["rtp_rx"] == 1
        assert browser.audio.empty()
        barrier = lab.calls.request_termination(
            invite.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        await barrier
        assert await asyncio.wait_for(asyncio.gather(*tasks), 2) == [None]
        assert browser.closed and prepared.audio.closed
        assert source.fileno() < 0 and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        if not command.done():
            command.cancel()
        await asyncio.gather(command, return_exceptions=True)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        owner.release()
        peer.close()
        barrier = lab.calls.request_termination(invite.call_id, legacy_intent_from(TerminationIntent, "test_done"))
        if barrier is not None:
            await barrier
        await asyncio.sleep(0)
        assert source.fileno() < 0 and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("route_kind", ["direct", "group"])
async def test_delayed_call_keeps_published_source_and_first_rtp_both_directions(trunks, monkeypatch, route_kind):
    from custom_components.voip_stack.pbx.plan.roster import RosterEntry
    from custom_components.voip_stack.drivers.sip import media_stream
    from custom_components.voip_stack.core.codec_policy import CodecPolicy
    from custom_components.voip_stack.core.media.capability import AnswerOrder, MediaCompatibility

    lab = trunks
    phone = lab.phones[0]
    from .test_automation_originate_ha import refresh_shared_phone
    await refresh_shared_phone(lab, 0)
    lab.runtime.endpoints.update("bedroom0", availability="available")
    target = "bedroom0"
    if route_kind == "group":
        lab.roster.append(RosterEntry("ReservedGroup", metadata={"group_type": "ring", "members": ["bedroom0"], "step_timeout": 15}))
        target = "ReservedGroup"
    lab.runtime.directory.replace(lab.roster)
    media = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    media.bind(("127.0.0.2", 0))
    media.setblocking(False)
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Delayed reservation caller",
        local_uri_user=account.username, username=account.username, password=account.password,
        local_sip_port=0, local_rtp_port=media.getsockname()[1],
        supported_send_formats=[AudioFormat(48000, frame_ms=10), AudioFormat(16000, frame_ms=20)],
        supported_recv_formats=[AudioFormat(16000, frame_ms=20)],
        audio_compatibility=MediaCompatibility(answer_order=AnswerOrder.LOCAL),
        codec_policy=CodecPolicy(audio=("L16",)))
    protocol = SipDatagramQueueProtocol(caller.queue)
    source_pcm = struct.pack("!320h", *([2345] * 320))
    destination_pcm = struct.pack("!320h", *([-3456] * 320))
    observed, consumed = {}, []
    original_signal = protocol.datagram_received

    def signal(raw, address):
        message = sip.parse_message(raw)
        if message.status_code == 200 and "INVITE" in message.header("CSeq") and message.body and "source_raw" not in observed:
            observed["source_offer"] = message.body
            port = int(re.search(rb"m=audio (\d+)", message.body)[1])
            pt = int(re.search(rb"a=rtpmap:(\d+) L16/16000", message.body)[1])
            observed["source_offer_ptime"] = float(re.search(rb"a=ptime:([\d.]+)", message.body)[1])
            observed["source_offer_maxptime"] = sdp.parse_sdp(message.body)["maxptime"]
            reservation = lab.calls.artifacts_for(caller.dialog_ids.call_id).delayed_offer_ports
            source_call = lab.calls.get_session(caller.dialog_ids.call_id)
            observed["source_participant"] = source_call.legs[caller.dialog_ids.call_id]
            observed["source_driver"] = observed["source_participant"].driver
            observed["source_port"], observed["source_fd"] = port, reservation.audio_socket(port).fileno()
            observed["source_raw"] = rtp.build_packet(rtp.RtpPacket(pt, 718, 1600, 901, source_pcm))
            media.sendto(observed["source_raw"], ("127.0.0.1", port))
        original_signal(raw, address)

    protocol.datagram_received = signal
    original_phone = phone.datagram_received

    def receive_phone(raw, address):
        message = sip.parse_message(raw)
        original_phone(raw, address)
        if message.method == "ACK" and "destination_raw" not in observed:
            port = int(re.search(rb"m=audio (\d+)", phone.last_request.body)[1])
            observed["destination_raw"] = rtp.build_packet(rtp.RtpPacket(phone.payload_type, 719, 1600, 902, destination_pcm))
            phone.rtp_socket.sendto(observed["destination_raw"], ("127.0.0.1", port))

    monkeypatch.setattr(phone, "datagram_received", receive_phone)
    original_packet = media_stream._MediaProtocol.datagram_received

    def received_packet(protocol, raw, address):
        if raw in (observed.get("source_raw"), observed.get("destination_raw")):
            consumed.append(raw)
        original_packet(protocol, raw, address)

    monkeypatch.setattr(media_stream._MediaProtocol, "datagram_received", received_packet)
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(lambda: protocol, local_addr=("127.0.0.2", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    from .test_automation_originate_ha import register_client_capabilities
    await register_client_capabilities(lab, 1, caller, (
        b"v=0\r\no=- 1 1 IN IP4 127.0.0.2\r\ns=Dynamic PCM caller\r\n"
        b"c=IN IP4 127.0.0.2\r\nt=0 0\r\nm=audio 0 RTP/AVP 96 97\r\n"
        b"a=rtpmap:96 L16/48000/1\r\na=rtpmap:97 L16/16000/1\r\n"
        b"a=ptime:20\r\na=maxptime:20\r\na=sendrecv\r\n"
    ))
    native_send = caller.transport.sendto

    def capture_answer(raw, address=None):
        native_send(raw, address)
        if raw.startswith(b"ACK "):
            answer = sip.parse_message(raw)
            if answer.body:
                observed["caller_answer"] = answer.body

    monkeypatch.setattr(caller.transport, "sendto", capture_answer)
    try:
        result = await caller.invite(target=target, remote_host="127.0.0.1", remote_sip_port=lab.runtime.transport_config["sip_port"], delayed_offer=True, timeout=3)
        assert result == "in_call"
        assert caller.dialog.send_format.encoding == caller.dialog.recv_format.encoding == "L16"
        # The late offer includes48k beside the PBX receiver native16k. Its
        #20ms preference at48k would exceed the
        # sender's 1200 byte budget, so TX uses 10 ms/960 bytes. Our 16 kHz receiver
        # still asks for 20 ms; the two directions have independent contracts.
        preferred = next(fmt for fmt in sdp.offered_pcm_formats(observed["source_offer"])
            if fmt.encoding == "L16" and fmt.sample_rate == 48000)
        assert (preferred.encoding, preferred.sample_rate, preferred.channels,
            preferred.frame_ms) == ("L16", 48000, 1, 20)
        assert observed["source_offer_ptime"] == 20
        assert (caller.dialog.send_format.payload_type, caller.dialog.send_format.encoding,
            caller.dialog.send_format.sample_rate, caller.dialog.send_format.channels,
            caller.dialog.send_format.frame_ms) == (preferred.payload_type, "L16", 48000, 1, 10)
        assert (caller.dialog.recv_format.sample_rate, caller.dialog.recv_format.frame_ms) == (16000, 20)
        assert observed["source_offer_maxptime"] >= 20
        await asyncio.wait_for(phone.invited.wait(), 3)

        async def receive_destination():
            return (await phone.audio.get())[0]

        # The actual ACK advertises receive alternatives. SIP permits the peer
        # to send any accepted mapping, not only our preferred primary codec.
        section = next(block for block in re.split(rb"(?m)^m=", observed["caller_answer"])
                       if block.startswith(b"audio "))
        accepted_payloads = set(map(int, section.splitlines()[0].split()[3:]))
        receive_mappings = {int(match[1]): (int(match[2]), int(match[3] or 1))
            for match in re.finditer(rb"a=rtpmap:(\d+) L16/(\d+)(?:/(\d+))?\r?\n", section)
            if int(match[1]) in accepted_payloads}

        async def receive_source_frame():
            elapsed, payloads, previous, geometry = Fraction(0), [], None, None
            expected_duration = Fraction(len(destination_pcm) // 2, 16000)
            while elapsed < expected_duration:
                packet = rtp.parse_packet(await lab.hass.loop.sock_recv(media, 4096))
                assert packet.payload_type in receive_mappings
                rate, channels = receive_mappings[packet.payload_type]
                assert packet.payload and len(packet.payload) % (2 * channels) == 0
                if previous is not None:
                    assert geometry == (rate, channels)
                    assert packet.ssrc == previous.ssrc
                    assert packet.sequence == (previous.sequence + 1) & 0xFFFF
                    assert packet.timestamp == (previous.timestamp + len(previous.payload) // (2 * channels)) & 0xFFFFFFFF
                geometry = rate, channels
                elapsed += Fraction(len(packet.payload) // (2 * channels), rate)
                payloads.append(packet.payload)
                previous = packet
            assert elapsed == expected_duration
            data = b"".join(payloads)
            samples = struct.unpack(f"!{len(data) // 2}h", data)
            if geometry == (16000, 1):
                assert data == destination_pcm
            else:
                assert all(abs(value + 3456) <= 3 for value in samples[64 * geometry[1]:])
            return data

        destination_pt = int(re.search(rb"a=rtpmap:(\d+) L16/16000", phone.last_request.body)[1])
        async with asyncio.timeout(3):
            to_destination = await receive_l16_samples(receive_destination, len(source_pcm), destination_pt)
            to_source = await receive_source_frame()
        assert to_destination == source_pcm and to_source
        # Also transmit the declared native48k microphone mapping on wire.
        # Keep the original queued16k alternative above as its own witness.
        native_payload = struct.pack("!480h", *([2345] * 480))
        native_packets = [rtp.build_packet(rtp.RtpPacket(
            caller.dialog.send_format.payload_type, 719 + index, 5760 + index * 480,
            901, native_payload)) for index in range(2)]
        for packet in native_packets:
            await lab.hass.loop.sock_sendto(media, packet,
                (caller.dialog.remote_rtp_host, caller.dialog.remote_rtp_port))
        native_received = await asyncio.wait_for(receive_l16_samples(
            receive_destination, len(source_pcm), destination_pt), 3)
        assert all(abs(value - 2345) <= 3 for value in struct.unpack("!320h", native_received)[64:])
        relay = lab.calls.resource_for(caller.dialog_ids.call_id, "relay")
        session = lab.calls.get_session(caller.dialog_ids.call_id)
        source_leg = session.legs[caller.dialog_ids.call_id]
        assert source_leg is observed["source_participant"]
        assert source_leg.driver is observed["source_driver"] and source_leg.driver.current()
        assert sum(leg.sip_call_id == caller.dialog_ids.call_id
            for leg in session.legs.values()) == 1
        assert relay.left_port == observed["source_port"]
        assert relay.left_transport.get_extra_info("socket").fileno() == observed["source_fd"]
        assert consumed.count(observed["source_raw"]) == consumed.count(observed["destination_raw"]) == 1
        assert relay.dropped == 0
    finally:
        await caller.close()
        for session in tuple(lab.calls.sessions.values()):
            barrier = lab.calls.request_termination(session.call_id, legacy_intent_from(TerminationIntent, "test_done"))
            if barrier is not None:
                await barrier
        media.close()
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports


@pytest.mark.parametrize("trunks", [True], indirect=True)
@pytest.mark.parametrize("failed_bind", [1, 2])
async def test_delayed_bind_failure_rejects_before_sdp_and_releases_all(trunks, monkeypatch, failed_bind, tmp_path):
    import json
    from custom_components.voip_stack.pbx.call.causes import TerminalReason
    from custom_components.voip_stack.pbx.call.termination import TerminationInitiator
    from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager

    lab = trunks
    opened, attempts, final_responses = [], [], []
    datagrams, records = [], []
    unsubscribe = lab.calls.subscribe_committed(records.append)
    endpoint = sip_endpoint_manager(lab.hass).udp_server.endpoint
    binder = media_sockets.bind_sip_audio_socket

    def bind(port):
        attempts.append(port)
        if len(attempts) == failed_bind:
            raise OSError("controlled delayed reservation bind failure")
        sock = binder(port)
        opened.append(sock)
        return sock

    monkeypatch.setattr(media_sockets, "bind_sip_audio_socket", bind)
    account = sip_test_account(lab, "bedroom1")
    caller = SipCallClient(local_ip="127.0.0.2", local_name="Bind failure caller",
        local_uri_user=account.username, username=account.username, password=account.password,
        local_sip_port=0, local_rtp_port=40000)
    protocol = SipDatagramQueueProtocol(caller.queue)
    original = protocol.datagram_received

    def receive(raw, address):
        datagrams.append(("received", address, bytes(raw)))
        response = sip.parse_message(raw)
        if response.status_code is not None and response.status_code >= 200 and "INVITE" in response.header("CSeq"):
            final_responses.append(response)
        original(raw, address)

    protocol.datagram_received = receive
    caller.transport, caller.protocol = await lab.hass.loop.create_datagram_endpoint(lambda: protocol, local_addr=("127.0.0.2", 0))
    caller.local_sip_port = caller.transport.get_extra_info("sockname")[1]
    sendto = caller.transport.sendto

    def send(raw, address=None):
        datagrams.append(("sent", address, bytes(raw)))
        sendto(raw, address)

    monkeypatch.setattr(caller.transport, "sendto", send)
    try:
        await caller.invite(target="bedroom0", remote_host="127.0.0.1",
            remote_sip_port=lab.runtime.transport_config["sip_port"], delayed_offer=True, timeout=3)
        assert len(attempts) == failed_bind
        assert final_responses[0].status_code == 401 and len(final_responses) >= 2
        assert all(response.status_code == 480 and not response.body
            and not response.header("X-Voip-Stack-Decline-Reason")
            for response in final_responses[1:])
        assert len(final_responses) == 2, "One challenge and one admitted terminal response"
        response = final_responses[-1]
        call_id = response.header("Call-ID")
        acknowledgements = [sip.parse_message(raw) for direction, _address, raw in datagrams
            if direction == "sent" and raw.startswith(b"ACK ")]
        assert len(acknowledgements) == 2
        acknowledgement = acknowledgements[-1]
        assert acknowledgement.header("Call-ID") == call_id
        assert acknowledgement.header("CSeq").split()[0] == response.header("CSeq").split()[0]
        ack_via = sip.parse_via(acknowledgement.header("Via"))
        response_via = sip.parse_via(response.header("Via"))
        assert ack_via.branch == response_via.branch
        assert (ack_via.host, ack_via.port) == (response_via.host, response_via.port)
        async with asyncio.timeout(2):
            while call_id in endpoint.completed_invites:
                await asyncio.sleep(0)
        assert endpoint.snapshot()["pending_invite_error_acks"] == 0
        assert endpoint.snapshot()["pending_transactions"] == 0
        assert endpoint.snapshot()["active_dialogs"] == 0
        assert records[-1].call_id == call_id
        assert records[-1].cause is TerminalReason.TRANSPORT_UNREACHABLE
        assert records[-1].snapshot.termination_intent.initiator is TerminationInitiator.MEDIA
        assert len(records[-1].snapshot.legs) == 1
        assert records[-1].snapshot.legs[0].sip_call_id == call_id
        assert all(sock.fileno() < 0 for sock in opened)
        assert not lab.phones[0].invites
        assert not lab.calls.sessions and not lab.runtime.rtp_port_pool.snapshot().used_ports
    finally:
        await caller.close()
        unsubscribe()
        index = []
        for number, (direction, address, raw) in enumerate(datagrams):
            filename = f"sip-{number:03d}.datagram"
            (tmp_path / filename).write_bytes(raw)
            message = sip.parse_message(raw)
            index.append({
                "direction": direction,
                "endpoint": address,
                "file": filename,
                "call_id": message.header("Call-ID"),
                "cseq": message.header("CSeq"),
                "via": message.header("Via"),
                "branch": sip.parse_via(message.header("Via")).branch,
            })
        (tmp_path / "sip-datagrams.json").write_text(json.dumps(index, indent=2) + "\n")


@pytest.mark.parametrize("outcome", ["tcp-bind-fails", "cancel-after-udp-bind"])
async def test_endpoint_startup_publishes_one_owner_and_releases_partial_listeners(lab, monkeypatch, outcome):
    from custom_components.voip_stack.ha.composition import endpoint_runtime
    from custom_components.voip_stack.pbx.runtime.state import RuntimePhase
    from custom_components.voip_stack.ha.runtime.entry import sip_endpoint_manager
    from custom_components.voip_stack.drivers.sip.sip_tcp_server import SipTcpServer

    # The media lab starts with a synthetic active call registry. This
    # endpoint startup starts with the same unloaded state as config setup.
    lab.runtime.sip = None
    observed = asyncio.Event()
    original = SipTcpServer.start
    owners = []

    async def inspect_tcp_start(server):
        observed.set()
        # UDP has bound. The first inbound record can already see the registry.
        owner = lab.runtime.sip
        manager = sip_endpoint_manager(lab.hass)
        assert owner.phase is RuntimePhase.ACTIVE
        assert _integration_services(lab.hass).get("udp_listener") is _integration_services(lab.hass).get("tcp_listener") is manager
        assert _integration_services(lab.hass).get("registrar") is not None
        assert _integration_services(lab.hass).get("sip_application") is manager.request_router
        assert callable(owner.refer_call)
        assert lab.runtime.plan is not None
        owners.append(owner)
        if outcome == "cancel-after-udp-bind":
            await asyncio.Future()
        return await original(server)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen()
        port = blocker.getsockname()[1]
        lab.runtime.transport_config["sip_port"] = port
        with monkeypatch.context() as patch:
            patch.setattr(SipTcpServer, "start", inspect_tcp_start)
            startup = asyncio.create_task(endpoint_runtime.async_start_sip_endpoint(lab.hass))
            try:
                async with asyncio.timeout(3):
                    await observed.wait()
                if outcome == "cancel-after-udp-bind":
                    startup.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await startup
                else:
                    assert not await startup
            finally:
                if not startup.done():
                    startup.cancel()
                await asyncio.gather(startup, return_exceptions=True)
    assert lab.runtime.sip is None and owners[0].phase is RuntimePhase.STOPPED
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("127.0.0.1", port))

    try:
        assert await endpoint_runtime.async_start_sip_endpoint(lab.hass)
        replacement = lab.runtime.sip
        manager = sip_endpoint_manager(lab.hass)
        assert replacement is not owners[0] and replacement.phase is RuntimePhase.ACTIVE
        assert manager.udp_server is not None and manager.tcp_server is not None
        assert lab.runtime.forwarding.registry is replacement and callable(lab.runtime.forwarding.forward)
    finally:
        await endpoint_runtime.async_stop_sip_endpoint(lab.hass)
    assert lab.runtime.sip is None
